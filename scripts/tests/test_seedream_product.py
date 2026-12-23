from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageDraw

from pipeline import seedream
from pipeline.doubao import RunResult


def test_generate_picks_largest_product(tmp_path):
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


def test_generate_accepts_output_named_after_reference(tmp_path):
    Image.new("RGB", (400, 300), (200, 200, 200)).save(tmp_path / "src.jpg")

    def run_fn(work, _prompt, _cfg):
        out = Path(work) / "out"
        out.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (2400, 1800), (240, 240, 240)).save(out / "参考图.jpg")
        Image.new("RGB", (1200, 1200), (210, 215, 220)).save(out / "参考图_1x1.jpg")
        return RunResult(ok=True, products=sorted(out.iterdir()),
                         error=None, elapsed_s=0.0, attempts=1)

    product = seedream.generate(tmp_path / "src.jpg", tmp_path / "work",
                                "prompt", SimpleNamespace(), run_fn, "t")
    assert product.name == "参考图_1x1.jpg"


def test_generate_reference_image_is_upright(tmp_path):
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


def test_generate_writes_only_original_and_explicit_shape_reference(tmp_path):
    transparent = Image.new("RGBA", (120, 120), (0, 0, 0, 0))
    ImageDraw.Draw(transparent).rectangle((30, 20, 90, 100), fill=(200, 30, 30, 255))
    transparent.save(tmp_path / "shape.png")
    shape_src = Image.new("RGB", (100, 80), (30, 60, 200))
    shape_src.save(tmp_path / "blue.jpg")
    seen: dict[str, object] = {}

    def run_fn(work, _prompt, _cfg):
        in_dir = Path(work) / "in"
        seen["files"] = sorted(p.name for p in in_dir.iterdir())
        with Image.open(in_dir / "参考图.jpg") as shape:
            seen["corner"] = shape.convert("RGB").getpixel((2, 2))
            seen["center"] = shape.convert("RGB").getpixel((60, 60))
        with Image.open(in_dir / "版型参考.jpg") as ref:
            seen["shape"] = tuple(ref.convert("RGB").getpixel((10, 10)))
        out = Path(work) / "out"
        out.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (800, 800), (210, 215, 220)).save(out / "result.jpg")
        return RunResult(ok=True, products=sorted(out.iterdir()),
                         error=None, elapsed_s=0.0, attempts=1)

    product = seedream.generate(
        tmp_path / "shape.png", tmp_path / "work", "prompt", SimpleNamespace(),
        run_fn, "main-blue-iron", shape_reference=tmp_path / "blue.jpg")
    assert product.name == "result.jpg"
    assert seen["files"] == ["参考图.jpg", "版型参考.jpg"]
    corner, center = seen["corner"], seen["center"]
    assert corner[0] > 240 and corner[1] > 240 and corner[2] > 240
    assert center[0] > 180 and center[2] < 80
    assert all(abs(a - b) <= 4 for a, b in zip(seen["shape"], (30, 60, 200)))
