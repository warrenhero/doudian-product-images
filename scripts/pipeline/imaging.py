"""按 EXIF 方向读取图片。

手机竖拍的照片像素是横的，方向只写在 EXIF 里；不先转正就直接裁剪、缩放、
拼图，成品会整体旋转 90°。所有"用户原图"入口统一走这里。
"""

from pathlib import Path

from PIL import Image, ImageColor, ImageOps

# 细节图上下留白固定纯白，不随细节图背景色变化
DETAIL_PADDING_COLOR = "#FFFFFF"


def open_upright(path: Path) -> Image.Image:
    """打开图片并按 EXIF 转正；返回新对象，调用方负责 close（可 `with` 使用）。"""
    with Image.open(path) as img:
        return ImageOps.exif_transpose(img)


def normalize_vertical_padding(padding) -> tuple[int, int]:
    """规范化上下留白像素，非法或负数按 0 处理。"""
    def one(value) -> int:
        if isinstance(value, bool):
            return 0
        try:
            number = int(value)
        except (TypeError, ValueError):
            return 0
        return max(0, number)

    try:
        top, bottom = padding
    except (TypeError, ValueError):
        return 0, 0
    return one(top), one(bottom)


def detail_canvas(content: Image.Image, canvas_size: tuple[int, int],
                  padding) -> Image.Image:
    """把内容贴到纯白画布，上下留出指定像素的纯白边。"""
    width, height = canvas_size
    pad_top, _pad_bottom = normalize_vertical_padding(padding)
    base = Image.new("RGB", (width, height), ImageColor.getrgb(DETAIL_PADDING_COLOR))
    base.paste(content, (0, pad_top))
    return base


def pad_detail_image(img: Image.Image, padding) -> Image.Image:
    """细节图成品上下加纯白留白边：内容等比裁切后居中落版，画布尺寸不变。"""
    pad_top, pad_bottom = normalize_vertical_padding(padding)
    width, height = img.size
    if pad_top == 0 and pad_bottom == 0:
        return img.convert("RGB")
    content_h = max(1, height - pad_top - pad_bottom)
    content = ImageOps.fit(img.convert("RGB"), (width, content_h),
                           Image.Resampling.LANCZOS)
    return detail_canvas(content, (width, height), (pad_top, pad_bottom))
