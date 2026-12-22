from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PIL import Image, ImageDraw

from pipeline import seedream
from pipeline.doubao import RunResult


def test_generate_picks_largest_product(tmp_path):
    """out/ 里可能同时有预览图/蒙版，产物按体积取最大的那张，避免把蒙版当成品。"""
    Image.new("RGB", (400, 300), (200, 200, 200)).save(tmp_path / "src.jpg")

    def run_fn(work, _prompt, _cfg):
        out = Path(work) / "out"
        out.mkdir(parents=True, exist_ok=True)
        Image.new("L", (60, 40), 255).save(out / "mask.png")
        Image.new("RGB", (1200, 900), (210, 215, 220)).save(out / "result.jpg")
        return RunResult(ok=True, products=sorted(out.iterdir()),
                         error=None, elapsed_s=0.0, attempts=1)

    product = seedream.generate(tmp_path / "src.jpg", tmp_path / "work",
                                "prompt", SimpleNamespace(), run_fn, "t")

    assert product.name == "result.jpg"


def test_generate_ignores_reference_copy(tmp_path):
    """参考图副本体积可能比成品大，不能被当成成品。"""
    Image.new("RGB", (400, 300), (200, 200, 200)).save(tmp_path / "src.jpg")

    def run_fn(work, _prompt, _cfg):
        out = Path(work) / "out"
        out.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (2400, 1800), (240, 240, 240)).save(out / "参考图.jpg")
        Image.new("RGB", (800, 600), (210, 215, 220)).save(out / "result.jpg")
        return RunResult(ok=True, products=sorted(out.iterdir()),
                         error=None, elapsed_s=0.0, attempts=1)

    product = seedream.generate(tmp_path / "src.jpg", tmp_path / "work",
                                "prompt", SimpleNamespace(), run_fn, "t")

    assert product.name == "result.jpg"


def test_generate_reference_image_is_upright(tmp_path):
    """手机竖拍原图（EXIF 方向 6）要先转正，再交给模型当参考图。"""
    src = Image.new("RGB", (300, 200), (180, 120, 90))
    exif = Image.Exif()
    exif[0x0112] = 6
    src.save(tmp_path / "src.jpg", exif=exif)

    seen: dict[str, tuple[int, int]] = {}

    def run_fn(work, _prompt, _cfg):
        with Image.open(Path(work) / "in" / "参考图.jpg") as ref:
            seen["size"] = ref.size
        out = Path(work) / "out"
        out.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (800, 600), (210, 215, 220)).save(out / "result.jpg")
        return RunResult(ok=True, products=sorted(out.iterdir()),
                         error=None, elapsed_s=0.0, attempts=1)

    seedream.generate(tmp_path / "src.jpg", tmp_path / "work",
                      "prompt", SimpleNamespace(), run_fn, "t")

    assert seen["size"] == (200, 300)


def test_generate_rotates_material_reference_to_lower_left_upper_right(tmp_path):
    """材质参考图旋转 +45° 后，水平折痕变成左低右高（左下到右上），且无旋转黑角。"""
    src = Image.new("RGB", (800, 800), (220, 220, 220))
    ImageDraw.Draw(src).rectangle((100, 370, 699, 429), fill=(40, 40, 40))
    src.save(tmp_path / "src.jpg", "JPEG", quality=95)

    seen: dict[str, object] = {}

    def run_fn(work, _prompt, _cfg):
        with Image.open(Path(work) / "in" / "参考图.jpg") as ref:
            arr = np.asarray(ref.convert("RGB"))
            seen["size"] = ref.size
            dark = arr.mean(axis=2) < 110
            ys, xs = np.nonzero(dark)
            seen["left_y"] = float(ys[xs < ref.width * 0.35].mean())
            seen["right_y"] = float(ys[xs > ref.width * 0.65].mean())
            seen["corners"] = [arr[0, 0], arr[0, -1], arr[-1, 0], arr[-1, -1]]
        out = Path(work) / "out"
        out.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (800, 800), (210, 215, 220)).save(out / "result.jpg")
        return RunResult(ok=True, products=sorted(out.iterdir()),
                         error=None, elapsed_s=0.0, attempts=1)

    seedream.generate(tmp_path / "src.jpg", tmp_path / "work",
                      "prompt", SimpleNamespace(), run_fn, "t", rotate=45.0)

    width, height = seen["size"]
    assert width == height and 540 <= width <= 570  # 内接正方形，避开旋转空白
    # 图像 y 轴向下：左侧中心 y 更大（更低），右侧更小（更高）
    assert seen["left_y"] > seen["right_y"] + 10
    assert all(int(pixel.min()) > 150 for pixel in seen["corners"])


def test_generate_without_rotate_keeps_original_orientation(tmp_path):
    """未传 rotate（带背景的普通细节图）不改参考图方向与比例。"""
    src = Image.new("RGB", (800, 600), (220, 220, 220))
    ImageDraw.Draw(src).rectangle((0, 270, 799, 329), fill=(40, 40, 40))
    src.save(tmp_path / "src.jpg", "JPEG", quality=95)
    seen: dict[str, object] = {}

    def run_fn(work, _prompt, _cfg):
        with Image.open(Path(work) / "in" / "参考图.jpg") as ref:
            arr = np.asarray(ref.convert("RGB"))
            seen["size"] = ref.size
            dark = arr.mean(axis=2) < 110
            ys, xs = np.nonzero(dark)
            seen["left_y"] = float(ys[xs < ref.width * 0.25].mean())
            seen["right_y"] = float(ys[xs > ref.width * 0.75].mean())
        out = Path(work) / "out"
        out.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (800, 600), (210, 215, 220)).save(out / "result.jpg")
        return RunResult(ok=True, products=sorted(out.iterdir()),
                         error=None, elapsed_s=0.0, attempts=1)

    seedream.generate(tmp_path / "src.jpg", tmp_path / "work",
                      "prompt", SimpleNamespace(), run_fn, "t")

    assert seen["size"] == (800, 600)
    assert abs(seen["left_y"] - seen["right_y"]) < 5


def test_generate_with_color_reference_writes_shape_and_color_refs(tmp_path):
    """多色主图：参考图.jpg 来自主推色成品（透明底铺白），颜色参考.jpg 来自目标色原图。"""
    base = Image.new("RGBA", (120, 120), (0, 0, 0, 0))
    ImageDraw.Draw(base).rectangle((30, 20, 90, 100), fill=(200, 30, 30, 255))
    base.save(tmp_path / "base.png")
    color_src = Image.new("RGB", (100, 80), (30, 60, 200))
    color_src.save(tmp_path / "blue.jpg")

    seen: dict[str, object] = {}

    def run_fn(work, _prompt, _cfg):
        in_dir = Path(work) / "in"
        with Image.open(in_dir / "参考图.jpg") as shape:
            seen["shape_corner"] = shape.convert("RGB").getpixel((2, 2))
            seen["shape_center"] = shape.convert("RGB").getpixel((60, 60))
        with Image.open(in_dir / "颜色参考.jpg") as color:
            seen["color"] = color.convert("RGB").getpixel((10, 10))
        out = Path(work) / "out"
        out.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (800, 800), (210, 215, 220)).save(out / "result.jpg")
        return RunResult(ok=True, products=sorted(out.iterdir()),
                         error=None, elapsed_s=0.0, attempts=1)

    product = seedream.generate(
        tmp_path / "base.png", tmp_path / "work", "prompt", SimpleNamespace(),
        run_fn, "main-blue-iron", color_reference=tmp_path / "blue.jpg")

    assert product.name == "result.jpg"
    corner = seen["shape_corner"]
    center = seen["shape_center"]
    assert corner[0] > 240 and corner[1] > 240 and corner[2] > 240
    assert center[0] > 180 and center[2] < 80
    color = tuple(seen["color"])
    assert all(abs(a - b) <= 4 for a, b in zip(color, (30, 60, 200)))
