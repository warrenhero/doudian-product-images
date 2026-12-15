"""按 EXIF 方向读取图片。

手机竖拍的照片像素是横的，方向只写在 EXIF 里；不先转正就直接裁剪、缩放、
拼图，成品会整体旋转 90°。所有"用户原图"入口统一走这里。
"""

from pathlib import Path

from PIL import Image, ImageOps


def open_upright(path: Path) -> Image.Image:
    """打开图片并按 EXIF 转正；返回新对象，调用方负责 close（可 `with` 使用）。"""
    with Image.open(path) as img:
        return ImageOps.exif_transpose(img)
