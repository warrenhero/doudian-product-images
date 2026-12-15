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
    """把默认模板里缺失的提示词补进工作区；已存在的文件不覆盖。返回新增的相对路径。"""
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
    return copied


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
