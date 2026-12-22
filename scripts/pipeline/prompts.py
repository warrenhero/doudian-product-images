"""提示词管理：工作区定位、默认模板落盘、品类补丁合并、热加载与版本快照。

工作区目录结构：

    <prompts_root>/
      classify.md  retouch.md  seedream.md  select.md  size.md
      categories/outerwear.md  pants.md  top.md  dress.md  accessory.md
      .versions/20261212-153001/  ← 每次保存在控制台保存前自动留档

基础模板里可被品类覆盖的段落用 ``<!-- block: name -->…<!-- /block -->`` 包住；
品类文件只写需要改的 block，没写的沿用基础版，写了空 block 表示删掉该段。
文件改动按 mtime+size 自动失效缓存，保存后下一次生图即生效，无需重启。
"""

import difflib
import hashlib
import json
import os
import re
import shutil
import time
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parents[2] / "assets" / "prompts"
CATEGORY_DIR = "categories"
VERSIONS_DIR = ".versions"
KEEP_VERSIONS = 6

# 可编辑的品类：键用于规则与提示词目录，值用于控制台下拉框
CATEGORY_LABELS = {
    "outerwear": "外套",
    "pants": "裤子",
    "top": "上衣",
    "dress": "连衣裙",
    "accessory": "配饰",
}
# 旧品类与细分品类统一到同一套提示词
CATEGORY_ALIASES = {
    "bag": "accessory",
    "tie": "accessory",
    "knit": "top",
    "woven": "top",
}

# 控制台表单字段：block 名与显示名一一对应
FIELDS = (
    ("texture", "材质与纹理要点"),
    ("parts", "不可改动的部件"),
    ("shape", "版型要求"),
    ("forbid", "禁止出现的内容"),
    ("extra", "补充说明"),
)

_BLOCK_RE = re.compile(
    r"<!--\s*block:\s*(?P<name>[\w-]+)\s*-->(?P<body>.*?)<!--\s*/block\s*-->", re.S)
_cache: dict[tuple[str, int, int], str] = {}


def root_of(cfg) -> Path:
    """配置里的提示词目录；未配置时退回技能自带的默认模板。"""
    configured = getattr(cfg, "prompts_root", None)
    return Path(configured) if configured else DEFAULT_ROOT


def canonical(category: str) -> str:
    """把旧品类/细分品类归一到统一键；未知品类原样返回。"""
    key = (category or "").strip().lower()
    return CATEGORY_ALIASES.get(key, key)


def categories(root: Path) -> list[dict]:
    """控制台下拉框的品类列表：固定 5 类，外加手工新增的目录文件。"""
    keys = list(CATEGORY_LABELS)
    for path in sorted((Path(root) / CATEGORY_DIR).glob("*.md")):
        if path.stem not in keys and path.stem not in CATEGORY_ALIASES:
            keys.append(path.stem)
    return [{"key": key, "label": CATEGORY_LABELS.get(key, key),
             "file": f"{CATEGORY_DIR}/{key}.md"} for key in keys]


def ensure_prompts(root: Path, source: Path | None = None) -> list[str]:
    """把默认模板里缺失的提示词补进工作区，并同步未改动过的官方模板。

    已存在且本地改过的文件不覆盖；本地内容仍等于官方基线的模板自动升级到当前官方版，
    避免旧提示词里的过期要求继续进入豆包。返回新增或自动更新的相对路径。
    """
    root = Path(root)
    source = Path(source or DEFAULT_ROOT)
    if not source.is_dir():
        return []
    copied: list[str] = []
    for path in sorted(source.rglob("*.md")):
        rel = path.relative_to(source)
        target = root / rel
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        copied.append(rel.as_posix())
    _record_baselines(root, source)
    meta = _read_meta(root)
    entries = meta.get("files") or {}
    for name in _official_files(source):
        entry = entries.get(name)
        if not isinstance(entry, dict) or not entry.get("baseline_hash"):
            continue
        local = root / name
        if not local.is_file():
            continue
        official_text = (source / name).read_text(encoding="utf-8")
        official_hash = _sha(official_text)
        if (entry["baseline_hash"] == _sha(local.read_text(encoding="utf-8"))
                and entry["baseline_hash"] != official_hash):
            snapshot(root, label=f"自动更新官方模板 {name}")
            tmp = local.with_name("." + local.name + ".tmp")
            tmp.write_text(official_text, encoding="utf-8", newline="\n")
            tmp.replace(local)
            os.utime(local, None)
            _set_baseline(root, name, official_text)
            copied.append(name)
    return copied


# ---------------------------------------------------------------------------
# 官方模板版本、差异与三方合并

META_FILE = ".official.json"
TEMPLATE_MAX_CHARS = 50000
STATE_LABELS = {
    "same": "已是最新",
    "update": "官方有更新",
    "both": "双方都有修改",
    "local": "本地已修改",
    "diverged": "与官方不同（无基线）",
}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _meta_path(root: Path) -> Path:
    return Path(root) / META_FILE


def _read_meta(root: Path) -> dict:
    try:
        data = json.loads(_meta_path(root).read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("files"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"files": {}}


def _write_meta(root: Path, meta: dict) -> None:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    tmp = _meta_path(root).with_name(META_FILE + ".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(_meta_path(root))


def _official_files(source: Path | None = None) -> list[str]:
    source = Path(source or DEFAULT_ROOT)
    if not source.is_dir():
        return []
    return sorted(p.name for p in source.glob("*.md") if p.is_file())


def _record_baselines(root: Path, source: Path | None = None) -> None:
    """给没有基线的官方模板建档；已有基线不随程序升级自动变化。"""
    root = Path(root)
    source = Path(source or DEFAULT_ROOT)
    if root.resolve() == source.resolve():
        return  # 技能自带的只读默认目录：不写 .official.json 基线
    meta = _read_meta(root)
    entries = meta.setdefault("files", {})
    changed = False
    for name in _official_files(source):
        if name in entries:
            continue
        local = root / name
        if not local.is_file():
            continue
        local_text = local.read_text(encoding="utf-8")
        official_text = (source / name).read_text(encoding="utf-8")
        if local_text == official_text:
            entries[name] = {"baseline_hash": _sha(official_text),
                             "baseline_text": official_text}
        else:
            # 旧工作区升级：无法判断差异来自客户修改还是官方更新，留空基线
            entries[name] = {"baseline_hash": "", "baseline_text": ""}
        changed = True
    if changed:
        _write_meta(root, meta)


def _set_baseline(root: Path, name: str, text: str) -> None:
    meta = _read_meta(root)
    meta.setdefault("files", {})[name] = {
        "baseline_hash": _sha(text), "baseline_text": text}
    _write_meta(root, meta)


def _template_item(root: Path, name: str, official_text: str, entry: dict) -> dict:
    local_path = Path(root) / name
    local_text = local_path.read_text(encoding="utf-8") if local_path.is_file() else ""
    local_hash = _sha(local_text)
    official_hash = _sha(official_text)
    baseline_hash = str(entry.get("baseline_hash") or "")
    baseline_known = bool(baseline_hash)
    local_changed = baseline_known and local_hash != baseline_hash
    official_changed = baseline_known and official_hash != baseline_hash
    if local_hash == official_hash:
        state = "same"
    elif not baseline_known:
        state = "diverged"
    elif not local_changed and official_changed:
        state = "update"
    elif local_changed and not official_changed:
        state = "local"
    else:
        state = "both"
    diff = "".join(difflib.unified_diff(
        local_text.splitlines(keepends=True), official_text.splitlines(keepends=True),
        fromfile=f"本地/{name}", tofile=f"官方/{name}"))
    return {
        "name": name,
        "state": state,
        "state_label": STATE_LABELS[state],
        "local_changed": local_changed,
        "official_changed": official_changed,
        "baseline_known": baseline_known,
        "local_hash": local_hash,
        "official_hash": official_hash,
        "baseline_hash": baseline_hash,
        "diff": diff,
    }


def template_status(root: Path, source: Path | None = None) -> list[dict]:
    """每个官方模板文件的状态：是否最新、官方有更新、本地已修改或双方都改。"""
    root = Path(root)
    source = Path(source or DEFAULT_ROOT)
    _record_baselines(root, source)
    meta = _read_meta(root).get("files", {})
    items: list[dict] = []
    for name in _official_files(source):
        official_text = (source / name).read_text(encoding="utf-8")
        items.append(_template_item(root, name, official_text, meta.get(name) or {}))
    return items


def _require_template(name: str, source: Path | None = None) -> str:
    name = Path(str(name or "")).name
    if name not in _official_files(source):
        raise ValueError(f"模板文件不存在：{name}")
    return name


def template_detail(root: Path, name: str, source: Path | None = None) -> dict:
    """单个模板的本地/官方全文与差异，供控制台对比、编辑、合并。"""
    root = Path(root)
    source = Path(source or DEFAULT_ROOT)
    name = _require_template(name, source)
    _record_baselines(root, source)
    official_text = (source / name).read_text(encoding="utf-8")
    entry = (_read_meta(root).get("files") or {}).get(name) or {}
    item = _template_item(root, name, official_text, entry)
    local_path = root / name
    item.update({
        "local": local_path.read_text(encoding="utf-8") if local_path.is_file() else "",
        "official": official_text,
        "merge_available": bool(entry.get("baseline_hash")),
        "baseline": str(entry.get("baseline_text") or ""),
    })
    return item


def save_template(root: Path, name: str, content: str, source: Path | None = None) -> dict:
    """直接编辑某个模板文件（含 classify/size 等），保存前自动留档。"""
    root = Path(root)
    source = Path(source or DEFAULT_ROOT)
    name = _require_template(name, source)
    text = str(content or "")
    if not text.strip():
        raise ValueError("模板内容不能为空")
    if len(text) > TEMPLATE_MAX_CHARS:
        raise ValueError(f"模板内容最多 {TEMPLATE_MAX_CHARS} 字")
    if not text.endswith("\n"):
        text += "\n"
    snapshot(root, label=f"保存模板 {name}")
    target = root / name
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name("." + target.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    tmp.replace(target)
    os.utime(target, None)
    return template_detail(root, name, source)


def apply_official(root: Path, name: str, source: Path | None = None) -> dict:
    """恢复某个模板为当前官方默认（覆盖本地内容），并把基线更新到当前官方。"""
    root = Path(root)
    source = Path(source or DEFAULT_ROOT)
    name = _require_template(name, source)
    official_text = (source / name).read_text(encoding="utf-8")
    snapshot(root, label=f"恢复官方默认 {name}")
    target = root / name
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name("." + target.name + ".tmp")
    tmp.write_text(official_text, encoding="utf-8", newline="\n")
    tmp.replace(target)
    os.utime(target, None)
    _set_baseline(root, name, official_text)
    return template_detail(root, name, source)


def _hunks(base: list[str], other: list[str]) -> list[tuple[int, int, list[str]]]:
    sm = difflib.SequenceMatcher(None, base, other, autojunk=False)
    out: list[tuple[int, int, list[str]]] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag != "equal":
            out.append((i1, i2, other[j1:j2]))
    return out


def _overlap(a: tuple[int, int], b: tuple[int, int]) -> bool:
    a1, a2 = a
    b1, b2 = b
    if a1 == a2 and b1 == b2:
        return a1 == b1
    if a1 == a2:
        return b1 < a1 < b2
    if b1 == b2:
        return a1 < b1 < a2
    return a1 < b2 and b1 < a2


def three_way_merge(base: str, local: str, official: str) -> tuple[str, int]:
    """按行三方合并；重叠改动保留本地并计入冲突数。返回（合并文本，冲突数）。"""
    base_lines = base.splitlines(keepends=True)
    local_hunks = _hunks(base_lines, local.splitlines(keepends=True))
    official_hunks = _hunks(base_lines, official.splitlines(keepends=True))
    chosen: list[tuple[int, int, list[str]]] = []
    conflicts = 0
    for hunk in official_hunks:
        clash = False
        for mine in local_hunks:
            if _overlap(hunk[:2], mine[:2]):
                if hunk[2] == mine[2]:
                    # 双方做了同样修改
                    clash = True
                    break
                conflicts += 1
                clash = True
                break
        if not clash:
            chosen.append(hunk)
    chosen.extend(local_hunks)
    chosen.sort(key=lambda h: (h[0], h[1]))
    out: list[str] = []
    pos = 0
    for i1, i2, repl in chosen:
        if i1 < pos:
            continue
        out.extend(base_lines[pos:i1])
        out.extend(repl)
        pos = i2
    out.extend(base_lines[pos:])
    return "".join(out), conflicts


def merge_official(root: Path, name: str, source: Path | None = None) -> dict:
    """把官方更新合并进本地模板，保留本地未冲突的修改。"""
    root = Path(root)
    source = Path(source or DEFAULT_ROOT)
    name = _require_template(name, source)
    detail = template_detail(root, name, source)
    if not detail["merge_available"]:
        raise ValueError("缺少官方基线，无法自动合并；请手动编辑或恢复官方默认")
    merged, conflicts = three_way_merge(
        detail["baseline"], detail["local"], detail["official"])
    snapshot(root, label=f"合并官方更新 {name}")
    target = root / name
    tmp = target.with_name("." + target.name + ".tmp")
    tmp.write_text(merged, encoding="utf-8", newline="\n")
    tmp.replace(target)
    os.utime(target, None)
    _set_baseline(root, name, detail["official"])
    result = template_detail(root, name, source)
    result["conflicts"] = conflicts
    return result


def read(root: Path, name: str) -> str:
    """读取提示词文件；按 mtime+size 缓存，文件改动后自动重读（热加载）。"""
    path = Path(root) / name
    stat = path.stat()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    hit = _cache.get(key)
    if hit is not None:
        return hit
    text = path.read_text(encoding="utf-8")
    for old in [k for k in _cache if k[0] == key[0] and k != key]:
        _cache.pop(old, None)
    _cache[key] = text
    return text


def blocks(text: str) -> dict[str, str]:
    """解析文本里的命名 block，返回 {名称: 内容}（内容已去首尾空白）。"""
    return {m.group("name"): m.group("body").strip()
            for m in _BLOCK_RE.finditer(text)}


def apply_blocks(text: str, overrides: dict[str, str] | None = None) -> str:
    """用 overrides 替换同名 block，并去掉标记只留正文；空段落整段删除。"""
    overrides = overrides or {}

    def repl(match: re.Match) -> str:
        name = match.group("name")
        body = overrides[name] if name in overrides else match.group("body")
        return (body or "").strip()

    merged = _BLOCK_RE.sub(repl, text)
    return re.sub(r"\n{3,}", "\n\n", merged).strip() + "\n"


def category_blocks(root: Path, category: str) -> dict[str, str]:
    """读取品类补丁文件的 block；没有标记时整段内容作为「补充说明」。"""
    key = canonical(category)
    if not key:
        return {}
    path = Path(root) / CATEGORY_DIR / f"{key}.md"
    if not path.is_file():
        return {}
    text = read(Path(root), f"{CATEGORY_DIR}/{key}.md")
    found = blocks(text)
    if found:
        return found
    plain = "\n".join(line for line in text.splitlines()
                      if not line.lstrip().startswith(("#", "<!--")))
    return {"extra": plain.strip()} if plain.strip() else {}


def seedream_template(root: Path, category: str = "") -> str:
    """基础 seedream 模板 + 品类覆盖，得到最终提示词文本。"""
    text = read(Path(root), "seedream.md")
    return apply_blocks(text, category_blocks(root, category))


def fields_of(root: Path, category: str) -> dict[str, str]:
    """按表单一组字段读取品类补丁，缺失字段给空串。"""
    found = category_blocks(root, category)
    return {name: found.get(name, "").strip() for name, _ in FIELDS}


def category_text(category: str, fields: dict[str, str]) -> str:
    """把表单内容格式化成可手工编辑的品类补丁文件。"""
    label = CATEGORY_LABELS.get(category, category)
    lines = [f"# {label}", "",
             "<!-- 只写需要覆盖基础模板的段落；留空表示沿用基础版。 -->", ""]
    for name, title in FIELDS:
        value = str(fields.get(name) or "").strip()
        if not value:
            continue
        lines.append(f"<!-- {title} -->")
        lines.append(f"<!-- block: {name} -->")
        lines.append(value)
        lines.append("<!-- /block -->")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def save_category(root: Path, category: str, fields: dict[str, str],
                  label: str = "") -> Path:
    """保存品类补丁，并把保存后的状态留一份版本快照。"""
    root = Path(root)
    key = canonical(category)
    if not key:
        raise ValueError("品类不能为空")
    path = root / CATEGORY_DIR / f"{key}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(category_text(key, fields), encoding="utf-8", newline="\n")
    tmp.replace(path)
    snapshot(root, label=label or f"保存 {CATEGORY_LABELS.get(key, key)}")
    return path


def _version_dirs(root: Path) -> list[Path]:
    """版本目录，按名称倒序（名称是时间戳，最新在前）。"""
    base = Path(root) / VERSIONS_DIR
    if not base.is_dir():
        return []
    return sorted((p for p in base.iterdir() if p.is_dir()),
                  key=lambda p: p.name, reverse=True)


def snapshot(root: Path, label: str = "", keep: int = KEEP_VERSIONS) -> Path | None:
    """把当前全部提示词复制成一个版本目录，并按 keep 滚动删除最旧的。"""
    root = Path(root)
    files = [p for p in root.rglob("*.md") if VERSIONS_DIR not in p.parts]
    if not files:
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = root / VERSIONS_DIR / stamp
    index = 1
    while path.exists():
        path = root / VERSIONS_DIR / f"{stamp}-{index}"
        index += 1
    for src in sorted(files):
        target = path / src.relative_to(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
    meta = {
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "label": label,
        "files": sorted(p.relative_to(root).as_posix() for p in files),
    }
    (path / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    for old in _version_dirs(root)[max(1, keep):]:
        shutil.rmtree(old, ignore_errors=True)
    return path


def versions(root: Path) -> list[dict]:
    """版本列表，最新在前。"""
    out: list[dict] = []
    for path in _version_dirs(Path(root)):
        meta = {}
        meta_path = path / "meta.json"
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except ValueError:
                meta = {}
        out.append({"id": path.name,
                    "created_at": meta.get("created_at", ""),
                    "label": meta.get("label", ""),
                    "files": list(meta.get("files") or [])})
    return out


def restore(root: Path, version_id: str) -> list[str]:
    """把指定版本里的提示词文件覆盖回工作区，返回恢复的相对路径。"""
    root = Path(root)
    name = Path(version_id).name
    src = root / VERSIONS_DIR / name
    if not name or not src.is_dir():
        raise ValueError("版本不存在")
    restored: list[str] = []
    for path in sorted(src.rglob("*.md")):
        rel = path.relative_to(src)
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        os.utime(target, None)  # 刷新 mtime，保证热加载缓存一定失效
        restored.append(rel.as_posix())
    return restored
