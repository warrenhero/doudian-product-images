"""受限品牌商标库与细节图避让的纯逻辑。

- 商标库：工作区 `brands/` 目录下的 `brands.json` 清单与商标图片；每个品牌最多
  3 张商标，首次使用时从技能内置 `assets/brands/` 补齐默认 9 个品牌及商标，
  之后控制台可新增品牌、上传或替换商标图片。
- 品牌识别：拼提示词（所有已配置商标都作为参考图）、解析豆包返回的命中品牌与标志外接框。
- 取景避让：根据标志/纽扣外接框计算新的方形取景窗口，通过移动或放大避开标志，
  不做抠图或像素消除。
"""

from __future__ import annotations

import io
import json
import math
import os
import re
import shutil
import time
import unicodedata
import uuid
from dataclasses import dataclass, replace
from pathlib import Path

from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DIR = ROOT / "assets" / "brands"
DEFAULT_MANIFEST = "defaults.json"
MANIFEST_NAME = "brands.json"
MAX_BRAND_NAME = 40
MAX_LOGOS_PER_BRAND = 3
LOGO_MAX_EDGE = 800
AVOID_MARGIN_RATIO = 0.05
MIN_CROP_RATIO = 0.25


@dataclass(frozen=True)
class Brand:
    """商标库中的一个品牌条目；images/image_paths 为按上传顺序排列的商标。"""

    id: str
    name: str
    aliases: tuple[str, ...] = ()
    images: tuple[str, ...] = ()
    builtin: bool = False
    image_paths: tuple[Path | None, ...] = ()

    @property
    def image(self) -> str:
        """兼容旧清单的单个 image 字段：返回第一张商标文件名。"""
        return self.images[0] if self.images else ""

    @property
    def image_path(self) -> Path | None:
        """兼容旧调用：返回第一张实际存在的商标图片路径。"""
        for path in self.image_paths:
            if path is not None and path.is_file():
                return path
        return None


@dataclass(frozen=True)
class BrandHit:
    """某张细节图命中受限品牌的结果；boxes 为归一化 [x, y, w, h]。"""

    file: str
    brand_id: str
    brand_name: str
    boxes: tuple[tuple[float, float, float, float], ...] = ()

    def as_dict(self) -> dict:
        return {
            "file": self.file,
            "brand_id": self.brand_id,
            "brand_name": self.brand_name,
            "boxes": [list(box) for box in self.boxes],
        }


def brands_dir_of(cfg) -> Path:
    """工作区品牌商标目录：与工作区 prompts/ 同级，默认 <工作区>/brands。"""
    from pipeline import prompts as prompt_store

    return Path(prompt_store.root_of(cfg)).resolve().parent / "brands"


def _fold(text: object) -> str:
    return unicodedata.normalize("NFKD", str(text or "").casefold())


def _key(text: object) -> str:
    """品牌名匹配键：忽略大小写、重音、空白和常见分隔符。"""
    folded = "".join(ch for ch in _fold(text) if not unicodedata.combining(ch))
    return re.sub(r"[\s\-_./·'’&]+", "", folded)


def _brand_from_item(item: dict, directory: Path,
                     default_dir: Path) -> Brand | None:
    if not isinstance(item, dict):
        return None
    brand_id = str(item.get("id") or "").strip()
    name = str(item.get("name") or "").strip()
    if not brand_id or not name:
        return None
    aliases_raw = item.get("aliases")
    aliases = tuple(str(a).strip() for a in (aliases_raw or [])
                    if isinstance(a, (str, int, float)) and str(a).strip())
    images: list[str] = []
    raw_images = item.get("images")
    if isinstance(raw_images, (list, tuple)):
        for value in raw_images:
            if isinstance(value, str) and value.strip():
                images.append(value.strip())
    legacy = str(item.get("image") or "").strip()
    if not images and legacy:
        images.append(legacy)
    deduped: list[str] = []
    for image in images:
        if image not in deduped:
            deduped.append(image)
    images = deduped[:MAX_LOGOS_PER_BRAND]
    image_paths: list[Path | None] = []
    for image in images:
        found: Path | None = None
        if Path(image).name == image and image not in (".", ".."):
            for base in (directory, default_dir):
                candidate = base / image
                if candidate.is_file():
                    found = candidate
                    break
        image_paths.append(found)
    return Brand(id=brand_id, name=name, aliases=aliases,
                 images=tuple(images), builtin=bool(item.get("builtin", False)),
                 image_paths=tuple(image_paths))


def _read_manifest(path: Path, directory: Path,
                   default_dir: Path) -> list[Brand] | None:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        return None
    result: list[Brand] = []
    seen: set[str] = set()
    for item in raw["items"]:
        brand = _brand_from_item(item, directory, default_dir)
        if brand is not None and brand.id not in seen:
            seen.add(brand.id)
            result.append(brand)
    return result


def _manifest_payload(items: list[Brand]) -> dict:
    return {
        "version": 2,
        "items": [
            {
                "id": item.id,
                "name": item.name,
                "aliases": list(item.aliases),
                # 保留 image 字段供旧版本读取第一张商标，新版本以 images 为准
                "image": item.image,
                "images": list(item.images),
                "builtin": item.builtin,
            }
            for item in items
        ],
    }


def _write_manifest(directory: Path, items: list[Brand]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / MANIFEST_NAME
    tmp = directory / f".{MANIFEST_NAME}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
    try:
        tmp.write_text(json.dumps(_manifest_payload(items), ensure_ascii=False,
                                  indent=2), encoding="utf-8")
        os.replace(tmp, target)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    return target


def _seed_library(directory: Path, default_dir: Path) -> None:
    defaults = _read_manifest(default_dir / DEFAULT_MANIFEST,
                              default_dir, default_dir) or []
    directory.mkdir(parents=True, exist_ok=True)
    for item in defaults:
        for image, path in zip(item.images, item.image_paths):
            if path is None or not path.is_file():
                continue
            target = directory / image
            if not target.exists():
                shutil.copy2(path, target)
    _write_manifest(directory, defaults)


def _manifest_is_legacy(path: Path) -> bool:
    """旧版清单（version 1，或条目没有 images 数组）需要补齐内置品牌的多张商标。"""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        return False
    try:
        version = int(raw.get("version") or 1)
    except (TypeError, ValueError):
        version = 1
    if version < 2:
        return True
    return any(isinstance(item, dict) and "images" not in item
               for item in raw["items"])


def _upgrade_builtin_images(directory: Path, default_dir: Path,
                            items: list[Brand]) -> list[Brand] | None:
    """旧工作区清单升级：给内置品牌补齐内置新增的商标图，保留已有图片顺序。"""
    defaults = {item.id: item for item in (
        _read_manifest(default_dir / DEFAULT_MANIFEST, default_dir, default_dir) or [])}
    upgraded: list[Brand] = []
    changed = False
    for brand in items:
        default = defaults.get(brand.id) if brand.builtin else None
        if default is None or len(brand.images) >= MAX_LOGOS_PER_BRAND:
            upgraded.append(brand)
            continue
        images = list(brand.images)
        paths = list(brand.image_paths)
        while len(paths) < len(images):
            paths.append(None)
        for image, path in zip(default.images, default.image_paths):
            if len(images) >= MAX_LOGOS_PER_BRAND:
                break
            if image in images or path is None or not path.is_file():
                continue
            target = directory / image
            try:
                if not target.exists():
                    shutil.copy2(path, target)
            except OSError:
                continue
            images.append(image)
            paths.append(target)
            changed = True
        upgraded.append(replace(brand, images=tuple(images),
                                image_paths=tuple(paths)))
    return upgraded if changed else None


def load_library(directory: Path, default_dir: Path = DEFAULT_DIR) -> list[Brand]:
    """读取品牌商标库；工作区清单不存在时用内置默认商标初始化。"""
    directory = Path(directory)
    default_dir = Path(default_dir)
    try:
        if directory.resolve() == default_dir.resolve():
            return _read_manifest(default_dir / DEFAULT_MANIFEST,
                                  default_dir, default_dir) or []
    except OSError:
        pass
    manifest = directory / MANIFEST_NAME
    if not manifest.exists():
        try:
            _seed_library(directory, default_dir)
        except OSError:
            pass
    if manifest.exists():
        loaded = _read_manifest(manifest, directory, default_dir)
        if loaded is not None:
            if _manifest_is_legacy(manifest):
                try:
                    upgraded = _upgrade_builtin_images(directory, default_dir, loaded)
                except OSError:
                    upgraded = None
                if upgraded is not None:
                    loaded = upgraded
                try:
                    _write_manifest(directory, loaded)
                except OSError:
                    pass
            return loaded
    # 清单损坏或工作区不可写：退回内置默认，至少保证识别步骤可用
    return _read_manifest(default_dir / DEFAULT_MANIFEST,
                          default_dir, default_dir) or []


def image_path_for(directory: Path, brand_id: str,
                   default_dir: Path = DEFAULT_DIR) -> Path | None:
    for item in load_library(directory, default_dir):
        if item.id == brand_id:
            return item.image_path if item.image_path and item.image_path.is_file() else None
    return None


def normalize_logo_image(raw: bytes) -> bytes:
    """校验并规范化上传的商标图片：转白底 RGB、限长边、统一输出 PNG。"""
    try:
        with Image.open(io.BytesIO(raw)) as img:
            img.load()
            upright = ImageOps.exif_transpose(img)
            if upright.mode in ("RGBA", "LA") or (
                    upright.mode == "P" and "transparency" in upright.info):
                rgba = upright.convert("RGBA")
                rgb = Image.new("RGB", rgba.size, (255, 255, 255))
                rgb.paste(rgba, (0, 0), rgba)
            else:
                rgb = upright.convert("RGB")
            if max(rgb.size) > LOGO_MAX_EDGE:
                rgb.thumbnail((LOGO_MAX_EDGE, LOGO_MAX_EDGE),
                              Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgb.save(buf, "PNG")
            return buf.getvalue()
    except Exception as exc:
        raise ValueError("商标图片无法解析，请上传 PNG/JPG/WEBP 图片") from exc


def _new_brand_id(name: str, existing: list[Brand]) -> str:
    folded = "".join(ch for ch in _fold(name) if not unicodedata.combining(ch))
    base = re.sub(r"[^a-z0-9]+", "-", folded).strip("-")[:32] or "brand"
    used = {item.id for item in existing}
    candidate = base
    index = 2
    while candidate in used:
        candidate = f"{base}-{index}"
        index += 1
    return candidate


def _store_logo(directory: Path, brand_id: str,
                normalized: bytes) -> tuple[str, Path]:
    """保存已校验并规范化的商标 PNG，返回 (文件名, 路径)。"""
    directory.mkdir(parents=True, exist_ok=True)
    filename = f"{brand_id}-{int(time.time())}-{uuid.uuid4().hex[:6]}.png"
    target = directory / filename
    target.write_bytes(normalized)
    return filename, target


def add_brand(directory: Path, name: str, *,
              raw_image: bytes | None = None,
              raw_images: list[bytes] | None = None,
              default_dir: Path = DEFAULT_DIR) -> Brand:
    directory = Path(directory)
    library = load_library(directory, default_dir)
    clean = re.sub(r"\s+", " ", str(name or "")).strip()
    if not clean:
        raise ValueError("品牌名称不能为空")
    if len(clean) > MAX_BRAND_NAME:
        raise ValueError(f"品牌名称最多 {MAX_BRAND_NAME} 字")
    key = _key(clean)
    for item in library:
        keys = {_key(item.id), _key(item.name), *(_key(alias) for alias in item.aliases)}
        if key and key in keys:
            raise ValueError(f"品牌已存在：{item.name}")

    uploads: list[bytes] = []
    if raw_image is not None:
        uploads.append(raw_image)
    uploads.extend(raw_images or [])
    if len(uploads) > MAX_LOGOS_PER_BRAND:
        raise ValueError(f"每个品牌最多上传 {MAX_LOGOS_PER_BRAND} 张商标图片")
    normalized = [normalize_logo_image(raw) for raw in uploads]

    brand_id = _new_brand_id(clean, library)
    images: list[str] = []
    paths: list[Path] = []
    for data in normalized:
        image, path = _store_logo(directory, brand_id, data)
        images.append(image)
        paths.append(path)
    brand = Brand(id=brand_id, name=clean, aliases=(), images=tuple(images),
                  builtin=False, image_paths=tuple(paths))
    _write_manifest(directory, [*library, brand])
    return brand


def replace_logo(directory: Path, brand_id: str, raw_image: bytes, *,
                 index: int = 0,
                 default_dir: Path = DEFAULT_DIR) -> Brand:
    """替换品牌指定位置的商标；index 指向空位时追加（最多 3 张）。"""
    directory = Path(directory)
    library = load_library(directory, default_dir)
    position = next((i for i, item in enumerate(library) if item.id == brand_id), None)
    if position is None:
        raise ValueError(f"品牌不存在：{brand_id}")
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        raise ValueError("商标位置无效")
    brand = library[position]
    images = list(brand.images)
    paths = list(brand.image_paths)
    while len(paths) < len(images):
        paths.append(None)
    if index >= len(images) and len(images) >= MAX_LOGOS_PER_BRAND:
        raise ValueError(f"每个品牌最多 {MAX_LOGOS_PER_BRAND} 张商标图片，"
                         "已满，请替换已有商标")
    normalized = normalize_logo_image(raw_image)
    image, image_path = _store_logo(directory, brand_id, normalized)
    if index < len(images):
        images[index] = image
        paths[index] = image_path
    else:
        images.append(image)
        paths.append(image_path)
    updated = replace(brand, images=tuple(images), image_paths=tuple(paths))
    library[position] = updated
    _write_manifest(directory, library)
    return updated


def remove_brand(directory: Path, brand_id: str, *,
                 default_dir: Path = DEFAULT_DIR) -> Brand:
    """删除品牌及其商标图片文件；内置默认模板中的图片不受影响。"""
    directory = Path(directory)
    library = load_library(directory, default_dir)
    position = next((i for i, item in enumerate(library) if item.id == brand_id), None)
    if position is None:
        raise ValueError(f"品牌不存在：{brand_id}")
    removed = library[position]
    _write_manifest(directory, [*library[:position], *library[position + 1:]])
    root = directory.resolve()
    for path in removed.image_paths:
        if path is None or not path.is_file():
            continue
        try:
            if path.resolve().is_relative_to(root):
                path.unlink(missing_ok=True)
        except OSError:
            pass
    return removed


def _iter_json_objects(text: str):
    decoder = json.JSONDecoder()
    index = text.find("{")
    while index != -1:
        try:
            obj, end = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            index = text.find("{", index + 1)
            continue
        yield obj
        index = text.find("{", end)


def _parse_box(raw) -> tuple[float, float, float, float] | None:
    if isinstance(raw, dict):
        values = [raw.get(k) for k in ("x", "y", "w", "h")]
    elif isinstance(raw, (list, tuple)) and len(raw) >= 4:
        values = list(raw[:4])
    else:
        return None
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in values):
        return None
    x, y, w, h = (float(v) for v in values)
    if not all(math.isfinite(v) for v in (x, y, w, h)):
        return None
    if w <= 0 or h <= 0:
        return None
    x = min(max(x, 0.0), 1.0)
    y = min(max(y, 0.0), 1.0)
    w = min(w, 1.0 - x)
    h = min(h, 1.0 - y)
    if w <= 0 or h <= 0:
        return None
    return (x, y, w, h)


def _parse_boxes(raw) -> tuple[tuple[float, float, float, float], ...]:
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return ()
    if len(raw) == 4 and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                             for v in raw):
        raw = [raw]
    boxes = []
    for item in raw:
        box = _parse_box(item)
        if box is not None:
            boxes.append(box)
    return tuple(boxes)


def parse_results(raw: str, expected_files: list[str],
                  library: list[Brand]) -> dict[str, BrandHit] | None:
    """解析品牌识别 JSON；找不到 results 数组返回 None，合法但无命中返回 {}。"""
    text = (raw or "").strip()
    candidates = []
    try:
        candidates.append(json.loads(text))
    except (json.JSONDecodeError, TypeError):
        pass
    candidates.extend(_iter_json_objects(text))
    data = next((item for item in candidates
                 if isinstance(item, dict) and isinstance(item.get("results"), list)),
                None)
    if data is None:
        return None

    expected_by_name: dict[str, str] = {}
    for name in expected_files:
        expected_by_name[str(name)] = str(name)
        expected_by_name.setdefault(Path(str(name)).name.lower(), str(name))

    brand_map: dict[str, Brand] = {}
    for brand in library:
        for label in (brand.id, brand.name, *brand.aliases):
            key = _key(label)
            if key:
                brand_map.setdefault(key, brand)

    hits: dict[str, BrandHit] = {}
    for item in data["results"]:
        if not isinstance(item, dict):
            continue
        raw_file = str(item.get("file") or item.get("filename") or "").strip()
        file_name = expected_by_name.get(raw_file)
        if file_name is None:
            file_name = expected_by_name.get(Path(raw_file).name.lower())
        if file_name is None or file_name in hits:
            continue
        branch = (item.get("brand_id") or item.get("brand") or
                  item.get("brandId") or item.get("brand_name") or "")
        key = _key(branch)
        if not key or key in {"none", "nonebrand", "无", "未命中", "未识别"}:
            continue
        brand = brand_map.get(key)
        if brand is None:
            continue
        hits[file_name] = BrandHit(
            file=file_name, brand_id=brand.id, brand_name=brand.name,
            boxes=_parse_boxes(item.get("boxes")))
    return hits


def build_prompt(template: str, library: list[Brand],
                 images: list[tuple[str, str]],
                 refs: dict[str, str | list[str]] | None = None) -> str:
    """填充品牌识别提示词；images 为 (原图文件名, 检查图相对路径)。

    refs 中每个品牌可以是单张参考图路径，或多张商标参考图路径列表。
    """
    refs = refs or {}
    brand_lines = []
    for brand in library:
        aliases = "、".join(brand.aliases) if brand.aliases else "无"
        raw_ref = refs.get(brand.id)
        if isinstance(raw_ref, (list, tuple)):
            parts = [str(item).strip() for item in raw_ref if str(item).strip()]
            ref = "、".join(parts) if parts else "无（按品牌名称识别）"
        else:
            ref = str(raw_ref or "").strip() or "无（按品牌名称识别）"
        brand_lines.append(
            f"- 品牌ID：{brand.id}｜名称：{brand.name}｜别名：{aliases}｜商标参考图：{ref}")
    image_lines = [
        f"- 原图文件名：{name}｜检查图：{rel}" for name, rel in images
    ]
    return (template
            .replace("{{brands}}", "\n".join(brand_lines) or "（无品牌）")
            .replace("{{images}}", "\n".join(image_lines) or "（无细节图）"))


def _clamp(value: float, low: int, high: int) -> int:
    return max(low, min(high, int(round(value))))


def _intersection_area(rect: tuple[int, int, int, int],
                       other: tuple[int, int, int, int]) -> int:
    left = max(rect[0], other[0])
    top = max(rect[1], other[1])
    right = min(rect[2], other[2])
    bottom = min(rect[3], other[3])
    if right <= left or bottom <= top:
        return 0
    return (right - left) * (bottom - top)


def _overlaps(rect: tuple[int, int, int, int],
              forbidden: list[tuple[int, int, int, int]]) -> bool:
    for other in forbidden:
        if (rect[0] < other[2] and rect[2] > other[0]
                and rect[1] < other[3] and rect[3] > other[1]):
            return True
    return False


def _candidate_axis(limit: int, side: int, preferred: float,
                    obstacles: list[tuple[int, int]]) -> list[int]:
    span = limit - side
    if span <= 0:
        return [0]
    values = {0, span, _clamp(preferred - side / 2, 0, span)}
    values.update(int(round(span * i / 8)) for i in range(9))
    for start, end in obstacles:
        for raw in (start - side, start, end - side, end):
            values.add(_clamp(raw, 0, span))
    return sorted(values)


def _search_rect(W: int, H: int, w: int, h: int,
                 forbidden: list[tuple[int, int, int, int]],
                 preferred: tuple[float, float]) -> tuple[float, int, int] | None:
    xs = _candidate_axis(W, w, preferred[0],
                         [(f[0], f[2]) for f in forbidden])
    ys = _candidate_axis(H, h, preferred[1],
                         [(f[1], f[3]) for f in forbidden])
    best: tuple[float, int, int] | None = None
    for left in xs:
        for top in ys:
            rect = (left, top, left + w, top + h)
            if _overlaps(rect, forbidden):
                continue
            center_x = left + w / 2.0
            center_y = top + h / 2.0
            score = ((center_x - preferred[0]) ** 2 +
                     (center_y - preferred[1]) ** 2)
            if best is None or score < best[0]:
                best = (score, left, top)
    return best


def _ratio_dims(width: int, ratio: float) -> tuple[int, int]:
    """按宽高比 ratio（w/h）把宽度换算成整数 (w, h)。"""
    w = max(1, int(width))
    return w, max(1, int(round(w / ratio)))


def avoid_crop_box(size: tuple[int, int],
                   boxes: list[tuple[float, float, float, float]]
                   | tuple[tuple[float, float, float, float], ...],
                   preferred_center: tuple[float, float] | None = None, *,
                   ratio: float = 1.0,
                   preferred_box: tuple[int, int, int, int] | None = None
                   ) -> tuple[int, int, int, int]:
    """计算避开 boxes（归一化 x,y,w,h）的最大取景窗口，宽高比固定为 ratio（w/h）。

    - 传入 preferred_box（像素 left/top/right/bottom）时：原框若已避开 boxes 则原样返回；
      否则优先保持原尺寸平移，放不下再逐步收紧取景（放大主体）。
    - 未传 preferred_box 时：从最大窗口开始，优先保留最大面积并靠近 preferred_center。
    返回像素坐标 (left, top, right, bottom)。
    """
    W, H = int(size[0]), int(size[1])
    if W <= 0 or H <= 0:
        raise ValueError("图片尺寸无效")
    ratio = float(ratio) if ratio and ratio > 0 else 1.0
    min_side = min(W, H)
    margin = max(4, int(round(min_side * AVOID_MARGIN_RATIO)))
    forbidden: list[tuple[int, int, int, int]] = []
    for raw in boxes or ():
        if not isinstance(raw, (list, tuple)) or len(raw) < 4:
            continue
        try:
            x, y, w, h = (float(v) for v in raw[:4])
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(v) for v in (x, y, w, h)) or w <= 0 or h <= 0:
            continue
        x1 = _clamp(x * W - margin, 0, W)
        y1 = _clamp(y * H - margin, 0, H)
        x2 = _clamp((x + w) * W + margin, 0, W)
        y2 = _clamp((y + h) * H + margin, 0, H)
        if x2 > x1 and y2 > y1:
            forbidden.append((x1, y1, x2, y2))

    max_w = min(W, int(H * ratio))
    while max_w > 1 and round(max_w / ratio) > H:
        max_w -= 1
    max_h = max(1, int(round(max_w / ratio)))

    if preferred_box is not None:
        left, top, right, bottom = (int(round(v)) for v in preferred_box)
        left = _clamp(left, 0, W - 1)
        top = _clamp(top, 0, H - 1)
        right = _clamp(right, left + 1, W)
        bottom = _clamp(bottom, top + 1, H)
        pref_box = (left, top, right, bottom)
        pref = ((left + right) / 2.0, (top + bottom) / 2.0)
        if not forbidden or not _overlaps(pref_box, forbidden):
            return pref_box
        base_w = max(1, min(right - left, max_w))
    else:
        pref = ((W / 2.0, H / 2.0) if preferred_center is None
                else (float(preferred_center[0]), float(preferred_center[1])))
        base_w = max_w
        if not forbidden:
            w, h = _ratio_dims(max_w, ratio)
            left = _clamp(pref[0] - w / 2, 0, W - w)
            top = _clamp(pref[1] - h / 2, 0, H - h)
            return (left, top, left + w, top + h)

    floor_w = max(1, int(max_w * MIN_CROP_RATIO))
    widths: list[int] = []
    current = float(base_w)
    while True:
        w, _h = _ratio_dims(max(1, int(round(current))), ratio)
        if not widths or w != widths[-1]:
            widths.append(w)
        if w <= floor_w:
            break
        current *= 0.85
    if widths[-1] != floor_w and floor_w < widths[-1]:
        widths.append(floor_w)

    for w in widths:
        w, h = _ratio_dims(w, ratio)
        if w > W or h > H:
            continue
        found = _search_rect(W, H, w, h, forbidden, pref)
        if found is not None:
            _, left, top = found
            return (left, top, left + w, top + h)

    # 极端情况（标志框几乎铺满整图）：选重叠面积最小的窗口兜底
    fallback_w = max(1, min(max_w, max(floor_w, max_w // 2)))
    w, h = _ratio_dims(fallback_w, ratio)
    w, h = min(w, W), min(h, H)
    best: tuple[int, float, int, int] | None = None
    for ix in range(9):
        left = int(round((W - w) * ix / 8))
        for iy in range(9):
            top = int(round((H - h) * iy / 8))
            rect = (left, top, left + w, top + h)
            overlap = sum(_intersection_area(rect, other) for other in forbidden)
            center_x, center_y = left + w / 2, top + h / 2
            distance = ((center_x - pref[0]) ** 2 + (center_y - pref[1]) ** 2)
            score = (overlap, distance, left, top)
            if best is None or score < best:
                best = score
    assert best is not None
    _, _, left, top = best
    return (left, top, left + w, top + h)
