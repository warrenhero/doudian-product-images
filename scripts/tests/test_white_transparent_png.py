"""白底图输出：透明背景 PNG，主体保真不铺白底。"""

from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageDraw

from pipeline import refine, upscale
from pipeline.doubao import RunResult
from pipeline.select import Selection


def test_white_background_is_transparent_png(tmp_path):
    rgba = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    ImageDraw.Draw(rgba).rectangle((60, 40, 140, 160), fill=(180, 60, 60, 255))
    out = tmp_path / "白底图-成品图.png"

    refine._white_png(rgba, out)

    with Image.open(out) as img:
        assert img.format == "PNG"
        assert img.mode == "RGBA"
        assert img.size == (1200, 1200)
        assert img.getpixel((0, 0))[3] == 0
        assert img.getpixel((600, 600)) == (180, 60, 60, 255)


def test_refine_outputs_white_background_as_png_asset(tmp_path, monkeypatch):
    """完整精修链路里白底图文件名与资产路径都应是 .png。"""
    monkeypatch.setattr(upscale, "upscale", lambda img, _edge: img)
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "seedream.md").write_text("{{part}}", encoding="utf-8")
    for name in ("main.jpg", "d1.jpg"):
        Image.new("RGB", (200, 160), (235, 235, 235)).save(tmp_path / name)

    def run_fn(work, _prompt, _cfg):
        out = Path(work) / "out"
        out.mkdir(parents=True, exist_ok=True)
        if Path(work).name.startswith("detail-"):
            square, tall = out / "1x1.png", out / "3x4.png"
            Image.new("RGB", (1200, 1200), (235, 235, 235)).save(square)
            Image.new("RGB", (900, 1200), (235, 235, 235)).save(tall)
            products = [square, tall]
        else:
            product = out / "result.png"
            Image.new("RGB", (120, 120), (235, 235, 235)).save(product)
            products = [product]
        return RunResult(ok=True, products=products, error=None, elapsed_s=0.0,
                         attempts=1)

    result = refine.refine_product(
        tmp_path,
        Selection(main="main.jpg", details=["d1.jpg"],
                  has_background={"d1.jpg": True}),
        tmp_path / "work", SimpleNamespace(work_max_edge=2000), {},
        run_fn=run_fn, variants=("iron",), prompts_root=prompts)

    white = next(a for a in result.assets if a.kind == "white")
    assert white.path.name == "白底图-成品图.png"
    with Image.open(white.path) as img:
        assert img.format == "PNG"
        assert img.mode == "RGBA"
        assert img.getpixel((0, 0))[3] == 0
