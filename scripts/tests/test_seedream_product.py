from pathlib import Path
from types import SimpleNamespace

from PIL import Image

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
