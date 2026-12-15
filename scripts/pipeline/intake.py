"""原始资料整理：按格式归类表格、为图片生成供视觉模型查看的缩略图。

只读 `01_原始资料/`：表格复制到 `02_图片处理/00_表格/`，图片只生成缩略图，
原件不移动、不删除、不改名。
"""

import hashlib
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image

from pipeline import imaging
from pipeline.config import IntakeConfig

IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png")
PROCESS_SUBDIR = "02_图片处理"
TABLE_SUBDIR = "00_表格"
IDENTIFY_SUBDIR = "01_识别"
CLASSIFIED_SUBDIR = "02_已分类"
INTERMEDIATE_SUBDIR = "04_加工中间"
THUMB_SUBDIR = "缩略图"

# 用途 id 与中文目录名；与 classify 的输出枚举一致
PURPOSES: dict[str, str] = {
    "main": "主图",
    "white_bg": "白底图",
    "detail": "细节图",
    "wash_label": "水洗标",
    "model_size": "模特尺码图",
    "spec": "规格图",
    "unknown": "未识别",
}

_CHUNK = 1 << 20


@dataclass
class IntakeReport:
    """整理结果；路径均为字符串，便于直接写 JSON 日志。"""

    tables: list[dict] = field(default_factory=list)
    images: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def process_dir(product_dir: Path) -> Path:
    return Path(product_dir) / PROCESS_SUBDIR


def classified_dir(product_dir: Path, purpose: str) -> Path:
    """用途对应的分类目录；未知用途统一进「未识别」。"""
    return process_dir(product_dir) / CLASSIFIED_SUBDIR / PURPOSES.get(purpose, PURPOSES["unknown"])


def ensure_layout(product_dir: Path) -> None:
    """建齐本链路会用到的目录（幂等）。"""
    base = process_dir(product_dir)
    for path in (base / TABLE_SUBDIR, base / IDENTIFY_SUBDIR,
                 base / INTERMEDIATE_SUBDIR / THUMB_SUBDIR,
                 *[base / CLASSIFIED_SUBDIR / name for name in PURPOSES.values()]):
        path.mkdir(parents=True, exist_ok=True)


def _copy_table(src: Path, dst_dir: Path) -> dict:
    dst = dst_dir / src.name
    digest = sha256(src)
    record = {"src": str(src), "dst": str(dst), "sha256": digest}
    if dst.exists() and sha256(dst) == digest:
        record["action"] = "kept"
        return record
    if dst.exists():
        record["previous_sha256"] = sha256(dst)
    shutil.copy2(src, dst)
    record["action"] = "copied"
    return record


def _thumb_name(src: Path, used: set[str]) -> str:
    """同名不同扩展名时加后缀区分，避免缩略图互相覆盖。"""
    name = f"{src.stem}.jpg"
    if name in used:
        name = f"{src.stem}-{src.suffix.lstrip('.').lower()}.jpg"
    used.add(name)
    return name


def _make_thumb(src: Path, dst: Path, edge: int, quality: int) -> None:
    with imaging.open_upright(src) as img:
        thumb = img.convert("RGB")
        thumb.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        thumb.save(dst, "JPEG", quality=quality)


def run(product_dir: Path, input_dir: Path, cfg: IntakeConfig) -> IntakeReport:
    """扫描输入目录：表格复制、图片生成缩略图、其余只记录跳过。"""
    product_dir = Path(product_dir)
    input_dir = Path(input_dir)
    ensure_layout(product_dir)
    table_dir = process_dir(product_dir) / TABLE_SUBDIR
    thumb_dir = process_dir(product_dir) / INTERMEDIATE_SUBDIR / THUMB_SUBDIR
    report = IntakeReport()
    used: set[str] = set()

    for path in sorted(input_dir.iterdir(), key=lambda p: p.name):
        if not path.is_file() or path.name.startswith(("~$", ".")):
            continue
        suffix = path.suffix.lower()
        if suffix in cfg.table_ext:
            report.tables.append(_copy_table(path, table_dir))
            continue
        if suffix not in IMAGE_SUFFIXES:
            report.skipped.append({"file": path.name, "reason": "非图片非表格"})
            continue
        name = _thumb_name(path, used)
        thumb = thumb_dir / name
        try:
            _make_thumb(path, thumb, cfg.thumb_edge, cfg.thumb_quality)
        except (OSError, ValueError) as exc:
            report.skipped.append({"file": path.name, "reason": f"缩略图失败：{exc}"})
            continue
        report.images.append({
            "file": path.name,
            "src": str(path),
            "thumb": str(thumb),
            "sha256": sha256(path),
        })
    return report
