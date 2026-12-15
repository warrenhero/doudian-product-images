import hashlib
from pathlib import Path

import yaml


def load_rule(name: str, root: Path) -> dict:
    """读取 `<root>/<name>.yaml`，空文件返回空字典。"""
    path = Path(root) / f"{name}.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _files(root: Path, pattern: str) -> list[Path]:
    root = Path(root)
    if not root.is_dir():
        return []
    return [p for p in root.glob(pattern) if p.is_file()]


def rules_fingerprint(rules_root: Path, prompts_root: Path) -> str:
    """规则指纹：按文件名排序后把「文件名 + 换行 + 内容」连写再取 sha256。

    提示词含工作区里的品类补丁（prompts/categories/*.md）；`.versions/` 不算，
    否则每次留档都会让指纹变化。
    """
    files = (_files(rules_root, "*.yaml")
             + _files(prompts_root, "*.md")
             + _files(Path(prompts_root) / "categories", "*.md"))
    files.sort(key=lambda p: p.name)
    digest = hashlib.sha256()
    for path in files:
        digest.update(path.name.encode("utf-8"))
        digest.update(b"\n")
        digest.update(path.read_bytes())
    return digest.hexdigest()
