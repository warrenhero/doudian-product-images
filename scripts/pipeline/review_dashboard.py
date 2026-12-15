"""逐图审核看板：生成每轮一次性 token、提供 HTML/JSON/图片接口。

飞书送审卡里的链接形如 http://<局域网IP>:8765/r/<token>，token 只落库不入图。
所有接口只读 staging 与本款原始资料目录；提交动作复用 Orchestrator 的卡片决策通道。
"""

import hashlib
import json
import mimetypes
import secrets
import sys
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from PIL import Image

from pipeline import state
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
    """按品类汇总最近打回原因，供控制台反哺提示词。

    `category` 为空时统计全部品类；否则只统计该品类的事件。
    返回 [{"reason": 原因, "count": 次数}]，按次数倒序。
    """
    wanted = (category or "").strip()
    counts: Counter[str] = Counter()
    for event in store.recent_events(("reject_items", "rejected"), limit=events):
        try:
            payload = json.loads(event.payload or "{}")
        except ValueError:
            continue
        if wanted and str(payload.get("category") or "").strip() != wanted:
            continue
        for item in payload.get("issues") or []:
            reason = str(item.get("reason") or "").strip()
            if reason and reason != UNLABELED_REASON:
                counts[reason] += 1
    return [{"reason": reason, "count": count} for reason, count in counts.most_common(top)]

SELECTION_EVENT = "review_selection"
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
    return Path(cfg.staging_root) / "review_public_url.txt"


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


def _events(store: Store, task_id: str, kind: str) -> list[dict]:
    return [json.loads(e.payload) for e in store.list_events(task_id) if e.kind == kind]


def _selection(store: Store, task: Task) -> Selection:
    for payload in reversed(_events(store, task.task_id, "selected")):
        if payload.get("version") == task.version:
            return Selection.from_dict(payload["selection"])
    raise RuntimeError(f"找不到 v{task.version} 的选图记录")


def _chosen(store: Store, task: Task) -> dict[str, str]:
    for payload in reversed(_events(store, task.task_id, SELECTION_EVENT)):
        if payload.get("version") == task.version:
            return {str(k): str(v) for k, v in (payload.get("selections") or {}).items()}
    return {}


def version_dir(cfg: Config, task: Task) -> Path:
    product_dir = Path(task.dir)
    return Path(cfg.staging_root) / product_dir.parent.name / product_dir.name / f"v{task.version}"


def _media(token: str, kind: str, name: str, width: int = 0) -> str:
    url = f"/media/{token}/{kind}/{quote(name)}"
    return f"{url}?w={width}" if width else url


def _image(token: str, kind: str, path: Path | None) -> dict | None:
    if path is None or not Path(path).is_file():
        return None
    return {"thumb": _media(token, kind, path.name, THUMB_WIDTH),
            "full": _media(token, kind, path.name, VIEW_WIDTH)}


def _main_3x4_path(vdir: Path, stem: str) -> Path | None:
    """返回 1:1 主图对应的 3:4 裁切件；源不存在时为 None，源更新则重裁。"""
    src = vdir / "refined" / f"{stem}.png"
    if not src.is_file():
        return None
    dst = vdir / "refined" / staging_mod.MAIN_3X4_DIR / f"{stem}.png"
    if not dst.exists() or dst.stat().st_mtime < src.stat().st_mtime:
        staging_mod.crop_main_3x4(src, dst)
    return dst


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
            })
        cards.append({
            "key": key,
            "kind": "main",
            "title": "主图" if not group.name else f"主图 · {group.name}",
            "subtitle": "" if not group.name else group.name,
            "original": _image(token, "original", original),
            "items": items,
            "selected": chosen.get(key, cfg.variants[0]),
        })

    for index, name in enumerate(selection.details, start=1):
        key = f"detail:{index}"
        original = source / Path(name).name
        items = []
        for variant in cfg.variants:
            label = variant_label(variant)
            items.append({
                "variant": variant,
                "label": label,
                "refined": _image(token, "refined",
                                  vdir / "refined" / f"细节图-{index}-{label}.jpg"),
                "layout": _image(token, "layout",
                                 vdir / "layout" / f"细节图-{index}-{label}.jpg"),
            })
        cards.append({
            "key": key,
            "kind": "detail",
            "title": f"细节图 {index}",
            "subtitle": Path(name).name,
            "original": _image(token, "original", original),
            "items": items,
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
            })
        cards.append({
            "key": f"wash:{index}",
            "kind": "wash",
            "title": f"水洗标 {index}",
            "subtitle": Path(name).name,
            "original": _image(token, "original", source / name),
            "items": items,
            "selectable": False,
        })

    derived: list[dict] = []
    for variant in cfg.variants:
        label = variant_label(variant)
        ref = _image(token, "refined", vdir / "refined" / f"白底图-{label}.jpg")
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
    """把媒体请求解析为文件；只允许约定的三类目录且不许带子目录。"""
    base_name = Path(unquote(name)).name
    if base_name != unquote(name) or Path(base_name).suffix.lower() not in IMAGE_SUFFIXES:
        return None
    if kind == "original":
        base = input_root(Path(task.dir), cfg.input_dir)
    elif kind == "refined":
        base = version_dir(cfg, task) / "refined"
    elif kind == "main3x4":
        base = version_dir(cfg, task) / "refined" / "main3x4"
    elif kind == "layout":
        base = version_dir(cfg, task) / "layout"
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


class ReviewServer:
    """看板 HTTP 服务；每个请求自建 Store/Orchestrator，避免跨线程使用 sqlite 连接。"""

    def __init__(self, cfg: Config, db_path: Path, deps, *,
                 host: str | None = None, port: int | None = None):
        self.cfg = cfg
        self.db_path = Path(db_path)
        self.deps = deps
        self.host = host if host is not None else cfg.review.host
        self.port = port if port is not None else cfg.review.port
        self.httpd: ThreadingHTTPServer | None = None

    def serve_forever(self) -> None:
        handler = _handler(self)
        self.httpd = ThreadingHTTPServer((self.host, self.port), handler)
        self.httpd.daemon_threads = True
        sys.stderr.write(f"审核看板已启动：{review_base_url(self.cfg)}\n")
        try:
            self.httpd.serve_forever()
        finally:
            self.httpd.server_close()

    def shutdown(self) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()


def _handler(server: ReviewServer):
    class Handler(BaseHTTPRequestHandler):
        server_version = "ange-review/1.0"
        protocol_version = "HTTP/1.1"  # 保持长连接：隧道下每张图不再新建一条 TLS 连接

        def log_message(self, fmt: str, *args) -> None:
            sys.stderr.write(f"[review] {fmt % args}\n")

        def _send(self, code: int, body: bytes, content_type: str,
                  extra: dict | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "private, max-age=300")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, data: dict) -> None:
            self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _store(self) -> Store:
            store = Store(server.db_path)
            store.init()
            return store

        def do_GET(self) -> None:
            parts = urlsplit(self.path)
            path = parts.path
            query = parse_qs(parts.query)
            try:
                if path == "/healthz":
                    self._send(200, b"ok", "text/plain; charset=utf-8")
                    return
                if path.startswith("/r/"):
                    self._serve_page(path[len("/r/"):])
                    return
                if path.startswith("/api/r/"):
                    self._serve_manifest(path[len("/api/r/"):])
                    return
                if path.startswith("/media/"):
                    self._serve_media(path[len("/media/"):].split("/", 2),
                                      int((query.get("w") or ["0"])[0]))
                    return
                self._send(404, b"not found", "text/plain; charset=utf-8")
            except Exception as exc:
                self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

        def do_POST(self) -> None:
            parts = urlsplit(self.path)
            if not parts.path.startswith("/api/r/"):
                self._json(404, {"error": "not found"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0 or length > MAX_BODY:
                    self._json(413, {"error": "请求体为空或过大"})
                    return
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(body, dict):
                    self._json(400, {"error": "请求体必须是 JSON 对象"})
                    return
                self._serve_submit(parts.path[len("/api/r/"):], body)
            except (ValueError, UnicodeDecodeError) as exc:
                self._json(400, {"error": f"请求格式错误：{exc}"})
            except Exception as exc:
                self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

        # ---------------------------------------------------------- 路由实现

        def _serve_page(self, token: str) -> None:
            store = self._store()
            try:
                task, payload, error = resolve_token(store, token)
            finally:
                store.close()
            if task is None:
                message = "链接已过期" if error == "expired" else "链接无效"
                self._send(410 if error == "expired" else 404,
                           message.encode("utf-8"), "text/plain; charset=utf-8")
                return
            html = Path(__file__).with_name("review_ui.html").read_bytes()
            self._send(200, html, "text/html; charset=utf-8")

        def _serve_manifest(self, token: str) -> None:
            store = self._store()
            try:
                task, payload, error = resolve_token(store, token)
                if task is None:
                    self._json(410 if error == "expired" else 404,
                               {"error": "链接已过期" if error == "expired" else "链接无效"})
                    return
                data = build_manifest(server.cfg, store, task, payload)
                self._json(200, data)
            finally:
                store.close()

        def _serve_media(self, bits: list[str], width: int) -> None:
            if len(bits) != 3:
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            token, kind, name = bits
            store = self._store()
            try:
                task, _payload, _error = resolve_token(store, token)
            finally:
                store.close()
            if task is None:
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            path = media_path(server.cfg, task, kind, name)
            if path is None or not path.is_file():
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            if 0 < width <= 1600:
                path = _thumbnail(path, width)
            content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            # 文件名含中文，HTTP 头只能 latin-1；按 RFC 5987 用 filename* 百分号编码。
            self._send(200, path.read_bytes(), content_type,
                       {"Content-Disposition": f"inline; filename*=UTF-8''{quote(path.name)}"})

        def _serve_submit(self, token: str, body: dict) -> None:
            from pipeline.callbacks import CardAction
            from pipeline.orchestrator import Orchestrator

            store = self._store()
            try:
                task, payload, error = resolve_token(store, token)
                if task is None:
                    self._json(410 if error == "expired" else 404,
                               {"error": "链接已过期" if error == "expired" else "链接无效"})
                    return
                if (task.status not in (state.AWAITING_REVIEW, state.REMINDED, state.ARCHIVED)
                        or task.review_round != payload.get("round")
                        or store.get_decision(task.task_id, task.version,
                                              review_round=int(payload.get("round") or 0))
                        is not None):
                    self._json(409, {"error": "本轮已处理或已过期，请使用最新卡片"})
                    return
                action_name = str(body.get("action") or "")
                if action_name == "approve":
                    action = CardAction(task.task_id, task.version, "approve_selected",
                                        "dashboard", time.time(),
                                        {"selections": body.get("selections") or {}},
                                        int(payload["round"]))
                elif action_name == "reject":
                    action = CardAction(task.task_id, task.version, "reject_items",
                                        "dashboard", time.time(),
                                        {"rejections": body.get("rejections") or {}},
                                        int(payload["round"]))
                else:
                    self._json(400, {"error": "未知动作"})
                    return
                orch = Orchestrator(server.cfg, store, server.deps)
                result = orch.handle_card_action(action)
                if result in ("accepted", "form_opened"):
                    self._json(200, {"ok": True, "result": result})
                elif result == "already_decided":
                    self._json(409, {"error": "本轮已经提交过，请勿重复操作"})
                else:
                    self._json(409, {"error": "操作未生效（页面可能已过期）"})
            finally:
                store.close()

    return Handler
