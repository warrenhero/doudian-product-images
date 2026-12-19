"""构建可发布的程序 zip、受管文件清单与 SHA256SUMS.txt。

发布包只包含程序目录的受控文件，不包含工作区数据、测试、文档源目录与 CI 配置。
清单 `.release-manifest.json` 记录每个受管文件的 sha256 与升级时应清理的旧遗留文件。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from pipeline import app_version  # noqa: E402

ZIP_NAME = "doudian-product-images.zip"
SUMS_NAME = "SHA256SUMS.txt"
MANIFEST_NAME = ".release-manifest.json"
LEGACY_REMOVE = ("ange.bat", "scripts/ange.py")

_REQUIRED = ("VERSION", "scripts/app.py", "安装.bat", "assets/config.yaml")
_EXCLUDED_DIRS = {".git", ".github", "docs", ".tmp", ".state", ".playwright-mcp",
                  "__pycache__", ".pytest_cache", "dist"}
_EXCLUDED_REL_DIRS = {"scripts/tests"}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _release_bytes(path: Path) -> bytes:
    data = path.read_bytes()
    if path.suffix.lower() in {".bat", ".cmd"}:
        data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n").replace(b"\n", b"\r\n")
    return data


def _collect(root: Path, out_dir: Path) -> list[Path]:
    root = root.resolve()
    out_resolved = out_dir.resolve()
    out_inside_root = out_resolved.is_relative_to(root)
    files: list[Path] = []
    for path in root.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(root)
        parts = rel.parts
        rel_posix = rel.as_posix()
        keep_template = (path.name == ".gitkeep" and len(parts) >= 3
                         and parts[0] == "assets" and parts[1] == "workspace")
        if not keep_template and any(part in _EXCLUDED_DIRS or part.startswith(".")
                                     for part in parts):
            continue
        if any(rel_posix == item or rel_posix.startswith(item + "/")
               for item in _EXCLUDED_REL_DIRS):
            continue
        if rel_posix in LEGACY_REMOVE or path.name == MANIFEST_NAME:
            continue
        if path.suffix in {".pyc", ".stackdump"} or path.name.startswith(".env"):
            continue
        if out_inside_root:
            try:
                if path.resolve().is_relative_to(out_resolved):
                    continue
            except ValueError:
                pass
        files.append(path)
    return sorted(files, key=lambda p: p.relative_to(root).as_posix())


def build_release(root: Path, out_dir: Path, version: str | None = None) -> dict:
    """收集受控文件并生成 zip、`.release-manifest.json` 与 `SHA256SUMS.txt`。"""
    root = Path(root).resolve()
    out_dir = Path(out_dir).resolve()
    missing = [rel for rel in _REQUIRED if not (root / rel).is_file()]
    if missing:
        raise ValueError("缺少发布必需文件：" + "、".join(missing))

    if version is None:
        version = (root / "VERSION").read_text(encoding="utf-8").strip()
    if app_version.parse_version(version) is None:
        raise ValueError(f"版本号必须是语义化版本（如 1.6.0）：{version!r}")
    declared = (root / "VERSION").read_text(encoding="utf-8").strip()
    if declared and declared != version:
        raise ValueError(f"版本号 {version} 与 VERSION 文件 {declared} 不一致")

    files = _collect(root, out_dir)
    rels = [path.relative_to(root).as_posix() for path in files]
    hashes: dict[str, str] = {}
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / ZIP_NAME
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, rel in zip(files, rels):
            data = _release_bytes(path)
            hashes[rel] = _sha256(data)
            zf.writestr(rel, data)
        manifest = {"version": version, "files": hashes, "remove": list(LEGACY_REMOVE)}
        zf.writestr(MANIFEST_NAME, json.dumps(manifest, ensure_ascii=False, indent=2))
    sums_path = out_dir / SUMS_NAME
    sums_path.write_text(f"{_sha256(zip_path.read_bytes())}  {ZIP_NAME}\n", encoding="utf-8")
    return {"zip": zip_path, "sums": sums_path, "version": version, "files": rels}


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="构建 GitHub Release 发布包")
    parser.add_argument("--out", default="dist", help="输出目录（默认 dist）")
    parser.add_argument("--version", help="发布版本号（默认读取根目录 VERSION）")
    args = parser.parse_args(argv)
    try:
        result = build_release(ROOT, Path(args.out), args.version)
    except (OSError, ValueError) as exc:
        print(f"[X] 构建发布包失败：{exc}", file=sys.stderr)
        return 1
    print(f"版本：{result['version']}")
    print(f"文件数：{len(result['files'])}")
    print(f"发布包：{result['zip']}")
    print(f"校验文件：{result['sums']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
