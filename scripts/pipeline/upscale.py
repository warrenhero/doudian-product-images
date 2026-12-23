"""固定 ESPCN 超分：Seedream 产物只有 1-2K，先补到目标长边再交给裁切/构图。

模型是 TensorFlow 冻结图（assets/sr/ESPCN_x{2,4}.pb），走 OpenCV 的
dnn_superres，CPU 上 1881×1254 放大约 4 秒。缺模型或 cv2 没带
dnn_superres（装成了非 contrib 的 opencv-python）时退回 Lanczos，
不影响流水线。
"""

from pathlib import Path

import cv2
import numpy as np
from PIL import Image

SR_DIR = Path(__file__).resolve().parents[2] / "assets" / "sr"
_MODELS = {2: "ESPCN_x2.pb", 4: "ESPCN_x4.pb"}
_impls: dict[int, object | None] = {}


def _impl(scale: int):
    """按 2/4 倍缓存超分器；模型缺失或加载失败时缓存 None。"""
    if scale in _impls:
        return _impls[scale]
    impl = None
    factory = getattr(getattr(cv2, "dnn_superres", None),
                      "DnnSuperResImpl_create", None)
    model = SR_DIR / _MODELS[scale]
    if factory is not None and model.is_file():
        try:
            impl = factory()
            impl.readModel(str(model))
            impl.setModel("espcn", scale)
        except Exception:
            impl = None
    _impls[scale] = impl
    return impl


def _super_resolve(rgb: np.ndarray, scale: int) -> np.ndarray | None:
    impl = _impl(scale)
    if impl is None:
        return None
    try:
        return impl.upsample(rgb)
    except Exception:
        return None


def _lanczos(img: Image.Image, long_edge: int) -> Image.Image:
    scale = long_edge / max(img.size)
    size = (max(1, round(img.width * scale)), max(1, round(img.height * scale)))
    return img.resize(size, Image.Resampling.LANCZOS)


def upscale(img: Image.Image, min_long_edge: int) -> Image.Image:
    """长边不足 min_long_edge 时用 ESPCN 放大到够用为止。

    已够大原样返回；2 倍够用只跑 x2，否则跑 x4，仍不够再用 Lanczos 补足。
    RGBA（透明背景主图）只对 RGB 跑 ESPCN，alpha 用 Lanczos 同步放大并保留。
    只用于 Seedream 产物：原图本身是相机分辨率，放大没有意义。
    """
    long_edge = max(img.size)
    if long_edge >= min_long_edge:
        return img
    ratio = min_long_edge / long_edge
    has_alpha = "A" in img.getbands()
    rgb = img.convert("RGB")
    out: Image.Image = img.convert("RGBA") if has_alpha else rgb
    sr = _super_resolve(np.asarray(rgb), 2 if ratio <= 2 else 4)
    if sr is not None:
        sr_img = Image.fromarray(sr)
        if has_alpha:
            alpha = img.convert("RGBA").getchannel("A").resize(
                sr_img.size, Image.Resampling.LANCZOS)
            sr_img.putalpha(alpha)
            out = sr_img
        else:
            out = sr_img
    if max(out.size) < min_long_edge:
        out = _lanczos(out, min_long_edge)
    return out
