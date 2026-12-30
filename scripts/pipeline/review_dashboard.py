"""逐图审核看板：提供 HTML/JSON/图片接口。

飞书送审卡里的链接形如 http://<局域网IP>:8765/r/<款名>，地址固定、不带 token（完全免口令）；
旧版 /r/<一次性token> 链接保留兼容。所有接口只读 staging 与本款原始资料目录；
提交动作复用 Orchestrator 的卡片决策通道。
"""

import hashlib
import json
import mimetypes
import secrets
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from urllib.parse import quote, unquote

from PIL import Image

from pipeline import single_pass, size_chart, state
from pipeline import staging as staging_mod
from pipeline.config import Config, UNIFIED_PORT
from pipeline.proc import no_window
from pipeline.refine import variant_label
from pipeline.select import Selection
from pipeline.settle import input_root
from pipeline.store import Store, Task
from pipeline.versioning import version_label

REVIEW_EVENT = "review_link"
# 飞书一键打回没有逐图原因，统一记这个；统计时不计入
UNLABELED_REASON = "未标注"
REASON_EVENTS = 50      # 统计最近多少轮打回
REASON_TOP = 5          # 每个品类取前几条


def reason_stats(store: Store, category: str = "", *, events: int = REASON_EVENTS,
                 top: int = REASON_TOP) -> list[dict]:
    """按品类汇总最近打回原因与自动验收失败原因，供控制台反哺提示词。

    `category` 为空时统计全部品类；否则只统计该品类的事件。
    返回 [{"reason": 原因, "count": 次数}]，按次数倒序。
    """
    wanted = (category or "").strip()
    counts: Counter[str] = Counter()
    for event in store.recent_events(
            ("reject_items", "rejected", "verify_failed"), limit=events):
        try:
            payload = json.loads(event.payload or "{}")
        except ValueError:
            continue
        if wanted and str(payload.get("category") or "").strip() != wanted:
            continue
        for item in payload.get("issues") or []:
            reason = str(item.get("reason") or "").strip()
            if (reason and reason != UNLABELED_REASON
                    and not single_pass.is_legacy_detail_failure(reason)):
                counts[reason] += 1
    return [{"reason": reason, "count": count} for reason, count in counts.most_common(top)]

SELECTION_EVENT = "review_selection"
# 尺码图两种画幅：暂存文件名与看板标签
SIZE_PREVIEWS = (
    ("尺码图_方图.jpg", "尺码图 1:1"),
    ("尺码图.jpg", "尺码图 3:4"),
)
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png")
THUMB_WIDTH = 600
VIEW_WIDTH = 1600
MAX_BODY = 1 << 20
_CACHE_LOCK = threading.Lock()


_IP_CACHE: tuple[float, str] = (0.0, "")


def _windows_lan_ip() -> str:
    """取有默认网关的物理网卡 IPv4；排除 Clash 的 198.18/15 虚拟网段。结果缓存 10 分钟。"""
    global _IP_CACHE
    stamp, cached = _IP_CACHE
    if cached and time.time() - stamp < 600:
        return cached
    import subprocess
    script = (
        "Get-CimInstance Win32_NetworkAdapterConfiguration -Filter 'IPEnabled=TRUE' | "
        "Where-Object { $_.DefaultIPGateway -and $_.IPAddress } | "
        "ForEach-Object { $_.IPAddress | Where-Object { "
        "$_ -match '\\.' -and $_ -notlike '198.18.*' } } | "
        "Select-Object -First 1"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
            creationflags=no_window(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    found = lines[0] if lines else ""
    if found:
        _IP_CACHE = (time.time(), found)
    return found


def lan_ip() -> str:
    """取本机可被手机/飞书访问的局域网 IP；失败回退 127.0.0.1。"""
    import socket
    if sys.platform == "win32":
        found = _windows_lan_ip()
        if found:
            return found
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
    except OSError:
        pass
    try:
        return socket.gethostbyname(socket.gethostname())
    except OSError:
        return "127.0.0.1"


def public_url_file(cfg: Config) -> Path:
    """隧道脚本把公网地址写到这里；服务发卡时优先使用。"""
    from .state_paths import PUBLIC_URL_FILE, state_file
    return state_file(cfg, PUBLIC_URL_FILE)


def review_base_url(cfg: Config) -> str:
    """看板根地址：配置的 base_url > 隧道公网地址（仅在启用隧道时）> 本机局域网 IP。"""
    if cfg.review.base_url:
        return cfg.review.base_url.rstrip("/")
    if getattr(cfg.review, "tunnel_enabled", False):
        url_file = public_url_file(cfg)
        try:
            if url_file.is_file():
                saved = url_file.read_text(encoding="utf-8").strip()
                if saved:
                    return saved.rstrip("/")
        except OSError:
            pass
    host = cfg.review.host
    if host in ("0.0.0.0", "::", ""):
        host = lan_ip()
    return f"http://{host}:{UNIFIED_PORT}"


def create_review_token(store: Store, task: Task, review_round: int,
                        token_hours: int) -> str:
    """同一版本同一轮次复用仍在有效期内的 token；过期后生成新 token。"""
    now = time.time()
    for event in reversed(store.list_events(task.task_id)):
        if event.kind != REVIEW_EVENT:
            continue
        payload = json.loads(event.payload)
        if (payload.get("version") == task.version
                and payload.get("round") == review_round):
            expires = float(payload.get("expires_at") or 0)
            if expires > now:
                return payload["token"]
            break  # 最新一条已过期：落新 token，旧链接保持过期状态
    token = secrets.token_urlsafe(18)
    store.append_event(task.task_id, REVIEW_EVENT, json.dumps({
        "version": task.version,
        "round": review_round,
        "token": token,
        "expires_at": now + token_hours * 3600,
    }), now)
    return token


def resolve_token(store: Store, token: str) -> tuple[Task | None, dict, str]:
    """token → (任务, link 载荷, 失败原因)；按 kind + token 直接命中索引。"""
    event = store.find_event_by_token(REVIEW_EVENT, token)
    if event is None:
        return None, {}, "not_found"
    payload = json.loads(event.payload)
    if float(payload.get("expires_at") or 0) < time.time():
        return None, payload, "expired"
    return store.get_task(event.task_id), payload, ""


def review_ident(task: Task) -> str:
    """审核页固定地址里的款标识：用款名，不带 token，同一款以后地址不再变化。"""
    return str(task.product or task.task_id)


def resolve_review_target(store: Store, ident: str, round_no: int | None = None
                          ) -> tuple[Task | None, dict, str]:
    """按固定款标识或旧版一次性 token 解析审核目标。

    新地址 /r/<款名> 不带 token：默认展示该款当前审核轮次，round_no 可查看历史轮次；
    兼容旧版已发出的 /r/<token> 链接，过期后仍按原规则返回 expired。
    """
    task = store.get_task(ident)
    if task is None:
        matches = [t for t in store.list_tasks() if t.product == ident]
        if matches:
            task = max(matches, key=lambda t: t.updated_at)
    if task is not None:
        round_value = task.review_round if round_no is None else round_no
        return task, {"token": ident, "round": round_value,
                      "task_id": task.task_id}, ""
    task, payload, error = resolve_token(store, ident)
    if task is None:
        return None, {}, error
    if round_no is not None:
        payload = {**payload, "round": round_no}
    return task, payload, error


def _events(store: Store, task_id: str, kind: str) -> list[dict]:
    return [json.loads(e.payload) for e in store.list_events(task_id) if e.kind == kind]


def _selection(store: Store, task: Task) -> Selection:
    data = store.get_selection("selected", task.task_id, task.version)
    if data is not None:
        return Selection.from_dict(data)
    for payload in reversed(_events(store, task.task_id, "selected")):
        if payload.get("version") == task.version:
            return Selection.from_dict(payload["selection"])
    raise RuntimeError(f"找不到 v{task.version} 的选图记录")


def _chosen(store: Store, task: Task) -> dict[str, str]:
    data = store.get_selection(SELECTION_EVENT, task.task_id, task.version)
    if data is not None:
        return {str(k): str(v) for k, v in data.items()}
    for payload in reversed(_events(store, task.task_id, SELECTION_EVENT)):
        if payload.get("version") == task.version:
            return {str(k): str(v) for k, v in (payload.get("selections") or {}).items()}
    return {}


def version_dir(cfg: Config, task: Task) -> Path:
    product_dir = Path(task.dir)
    return Path(cfg.staging_root) / product_dir.parent.name / product_dir.name / f"v{task.version}"


def _media(token: str, kind: str, name: str, width: int = 0) -> str:
    url = f"/media/{quote(token, safe='')}/{kind}/{quote(name)}"
    return f"{url}?w={width}" if width else url


def _image(token: str, kind: str, path: Path | None) -> dict | None:
    if path is None or not Path(path).is_file():
        return None
    return {"thumb": _media(token, kind, path.name, THUMB_WIDTH),
            "full": _media(token, kind, path.name, VIEW_WIDTH)}


def _main_3x4_path(vdir: Path, stem: str) -> Path | None:
    """返回单链路直接落盘的 3:4 主图成品；不存在时为 None（不重裁）。"""
    path = vdir / "refined" / staging_mod.MAIN_3X4_DIR / f"{stem}.png"
    return path if path.is_file() else None


def _failure_map(vdir: Path) -> dict[tuple[str, str], str]:
    """读取 failures.json 的 (key, variant) -> 失败原因；缺失/损坏返回空。"""
    try:
        data = json.loads((Path(vdir) / "failures.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, list):
        return {}
    found: dict[tuple[str, str], str] = {}
    for item in data:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        variant = str(item.get("variant") or "").strip()
        reason = single_pass.failure_text(item).strip()
        if not key or not reason:
            continue
        pair = (key, variant)
        found[pair] = f"{found[pair]}；{reason}" if pair in found else reason
    return found


def _card_failure(failures: dict[tuple[str, str], str], key: str,
                  variants) -> str:
    reasons: list[str] = []
    for variant in variants:
        reason = failures.get((key, variant), "")
        if reason and reason not in reasons:
            reasons.append(reason)
    return "；".join(reasons)


def _detail_3x4_path(vdir: Path, stem: str) -> Path | None:
    """返回 Seedream 同次生成的细节图 3:4 成品；不存在时为 None（不做裁切派生）。"""
    path = vdir / "detail3x4" / f"{stem}.jpg"
    return path if path.is_file() else None


def build_manifest(cfg: Config, store: Store, task: Task, payload: dict) -> dict:
    """看板数据：原图、成品图精修、细节图排版，以及已有选择。"""
    token = payload["token"]
    selection = _selection(store, task)
    vdir = version_dir(cfg, task)
    source = input_root(Path(task.dir), cfg.input_dir)
    chosen = _chosen(store, task)
    groups = selection.colors if selection.multi_color and selection.colors \
        else [type("G", (), {"name": "", "main": selection.main})()]
    primary = selection.primary_color or (groups[0].name if groups else "")
    failures = _failure_map(vdir)

    cards: list[dict] = []
    for group in groups:
        key = f"main:{group.name}" if group.name else "main"
        original = source / Path(group.main).name
        items = []
        for variant in cfg.variants:
            label = variant_label(variant)
            stem = f"主图-{label}" if not group.name else f"主图-{group.name}-{label}"
            items.append({
                "variant": variant,
                "label": label,
                "refined": _image(token, "refined", vdir / "refined" / f"{stem}.png"),
                "main3x4": _image(token, "main3x4", _main_3x4_path(vdir, stem)),
                "layout": None,
                "failure": failures.get((key, variant), ""),
            })
        uncropped = vdir / "uncropped" / staging_mod.main_uncropped_name(
            Path(group.main).name)
        cards.append({
            "key": key,
            "kind": "main",
            "title": "主图" if not group.name else f"主图 · {group.name}",
            "subtitle": "" if not group.name else group.name,
            "original": _image(token, "original", original),
            "uncropped": _image(token, "uncropped", uncropped),
            "items": items,
            "failure": _card_failure(failures, key, cfg.variants),
            "selected": chosen.get(key, cfg.variants[0]),
        })

    for index, name in enumerate(selection.details, start=1):
        key = f"detail:{index}"
        original = source / Path(name).name
        items = []
        for variant in cfg.variants:
            label = variant_label(variant)
            stem = f"细节图-{index}-{label}"
            items.append({
                "variant": variant,
                "label": label,
                "refined": _image(token, "refined",
                                  vdir / "refined" / f"{stem}.jpg"),
                "layout": _image(token, "layout",
                                 vdir / "layout" / f"{stem}.jpg"),
                "layout3x4": _image(token, "detail3x4",
                                    _detail_3x4_path(vdir, stem)),
                "failure": failures.get((key, variant), ""),
            })
        cards.append({
            "key": key,
            "kind": "detail",
            "title": f"细节图 {index}",
            "subtitle": Path(name).name,
            "original": _image(token, "original", original),
            "uncropped": _image(token, "uncropped",
                                vdir / "uncropped" / Path(name).name),
            "items": items,
            "failure": _card_failure(failures, key, cfg.variants),
            "selected": chosen.get(key, cfg.variants[0]),
        })

    # 水洗标：只展示美化成品，不参与版本选择
    for index, name in enumerate(sorted(
            Path(n).name for n, purpose in selection.purposes.items()
            if purpose == "wash_label"), start=1):
        items = []
        for variant in cfg.variants:
            label = variant_label(variant)
            items.append({
                "variant": variant,
                "label": label,
                "refined": _image(token, "refined",
                                  vdir / "refined" / f"水洗标-{index}-{label}.jpg"),
                "layout": None,
                "failure": failures.get((f"wash:{index}", variant), ""),
            })
        cards.append({
            "key": f"wash:{index}",
            "kind": "wash",
            "title": f"水洗标 {index}",
            "subtitle": Path(name).name,
            "original": _image(token, "original", source / name),
            "uncropped": _image(token, "uncropped",
                                vdir / "uncropped" / Path(name).name),
            "items": items,
            "failure": _card_failure(failures, f"wash:{index}", cfg.variants),
            "selectable": False,
        })

    # 尺码图：手写尺码表原图 + 本地渲染的 1:1 / 3:4 成品，不参与版本选择
    size_names = sorted(Path(n).name for n in size_chart.size_sources(selection))
    if size_names:
        originals = [_image(token, "original", source / name) for name in size_names]
        originals = [ref for ref in originals if ref]
        size_items = [{
            "variant": "size",
            "label": label,
            "refined": _image(token, "size", vdir / "size" / filename),
            "layout": None,
        } for filename, label in SIZE_PREVIEWS]
        cards.append({
            "key": "size",
            "kind": "size",
            "title": "尺码图",
            "subtitle": "、".join(size_names),
            "original": originals[0] if originals else None,
            "originals": originals,
            "items": size_items,
            "selectable": False,
        })

    derived: list[dict] = []
    for variant in cfg.variants:
        label = variant_label(variant)
        ref = _image(token, "refined", vdir / "refined" / f"白底图-{label}.png")
        if ref:
            derived.append({"title": "白底图", "variant": variant, "label": label,
                            "image": ref, "follows": primary or "main"})
    for group in groups:
        for variant in cfg.variants:
            label = variant_label(variant)
            stem = f"规格图-{label}" if not group.name else f"规格图-{group.name}-{label}"
            ref = _image(token, "refined", vdir / "refined" / f"{stem}.jpg")
            if ref:
                derived.append({"title": "规格图" if not group.name else f"规格图 · {group.name}",
                                "variant": variant, "label": label, "image": ref,
                                "follows": group.name or "main"})
    if selection.multi_color and len(groups) > 1:
        for variant in cfg.variants:
            label = variant_label(variant)
            ref = _image(token, "refined", vdir / "refined" / f"主图-组合-{label}.png")
            if ref:
                derived.append({"title": "主图组合", "variant": variant, "label": label,
                                "image": ref, "follows": primary or "main"})

    can_submit = (task.status in (state.AWAITING_REVIEW, state.REMINDED, state.ARCHIVED)
                  and task.review_round == payload.get("round")
                  and store.get_decision(task.task_id, task.version,
                                         review_round=int(payload.get("round") or 0)) is None)
    return {
        "task_id": task.task_id,
        "product": task.product,
        "version": task.version,
        "version_label": version_label(task.version),
        "round": payload.get("round"),
        "status": task.status,
        "auto_archived": task.status == state.ARCHIVED,
        "can_submit": can_submit,
        "variants": [{"id": v, "label": variant_label(v)} for v in cfg.variants],
        "groups": cards,
        "derived": derived,
        "category": selection.category,
        "material": selection.material,
    }


def media_path(cfg: Config, task: Task, kind: str, name: str) -> Path | None:
    """把媒体请求解析为约定目录里的文件，且不允许带子目录。"""
    base_name = Path(unquote(name)).name
    if base_name != unquote(name) or Path(base_name).suffix.lower() not in IMAGE_SUFFIXES:
        return None
    if kind == "original":
        base = input_root(Path(task.dir), cfg.input_dir)
    elif kind == "uncropped":
        base = version_dir(cfg, task) / "uncropped"
    elif kind == "refined":
        base = version_dir(cfg, task) / "refined"
    elif kind == "main3x4":
        base = version_dir(cfg, task) / "refined" / "main3x4"
    elif kind == "layout":
        base = version_dir(cfg, task) / "layout"
    elif kind == "detail3x4":
        base = version_dir(cfg, task) / "detail3x4"
    elif kind == "size":
        base = version_dir(cfg, task) / "size"
    else:
        return None
    return base / base_name


def _thumbnail(src: Path, width: int) -> Path:
    """按源文件 mtime+尺寸缓存长边 width 的 JPEG 缩略图。"""
    stat = src.stat()
    key = hashlib.md5(f"{src.resolve()}|{stat.st_mtime_ns}|{width}".encode()).hexdigest()
    cache = src.parent / "review_cache"
    out = cache / f"{key}.jpg"
    if out.exists():
        return out
    with _CACHE_LOCK:
        if out.exists():
            return out
        cache.mkdir(parents=True, exist_ok=True)
        with Image.open(src) as img:
            rgba = img.convert("RGBA")
            if rgba.getchannel("A").getextrema()[0] < 255:
                base = Image.new("RGB", rgba.size, (255, 255, 255))
                base.paste(rgba, (0, 0), rgba)
                img = base
            else:
                img = rgba.convert("RGB")
            img.thumbnail((width, width), Image.Resampling.LANCZOS)
            tmp = out.with_name(f"{out.name}.{threading.get_ident()}.tmp")
            img.save(tmp, "JPEG", quality=84)
            tmp.replace(out)
    return out
