import cv2
import pytest
from PIL import Image
from types import SimpleNamespace
from pathlib import Path

from pipeline import refine, upscale
from pipeline.doubao import RunResult
from pipeline.select import Selection


@pytest.fixture(autouse=True)
def _clear_cache():
    upscale._impls.clear()
    yield
    upscale._impls.clear()


def test_already_large_image_is_returned_untouched():
    src = Image.new("RGB", (4000, 3000), (10, 20, 30))
    assert upscale.upscale(src, 4000) is src


def test_missing_model_falls_back_to_lanczos(tmp_path, monkeypatch):
    monkeypatch.setattr(upscale, "SR_DIR", tmp_path)
    out = upscale.upscale(Image.new("RGB", (100, 80), (90, 90, 90)), 300)
    assert out.size == (300, 240)


def test_uses_x2_when_double_is_enough(monkeypatch):
    calls = []

    class Fake:
        def upsample(self, arr):
            calls.append(arr.shape)
            return cv2.resize(arr, (arr.shape[1] * 2, arr.shape[0] * 2))

    monkeypatch.setattr(upscale, "_impl", lambda scale: Fake() if scale == 2 else None)
    out = upscale.upscale(Image.new("RGB", (1000, 800), (50, 60, 70)), 2000)
    assert calls and out.size == (2000, 1600)


def test_uses_x4_and_then_lanczos_for_tiny_input(monkeypatch):
    scales = []

    def fake_impl(scale):
        scales.append(scale)

        class Fake:
            def upsample(self, arr):
                return cv2.resize(arr, (arr.shape[1] * scale, arr.shape[0] * scale))

        return Fake()

    monkeypatch.setattr(upscale, "_impl", fake_impl)
    out = upscale.upscale(Image.new("RGB", (100, 80), (50, 60, 70)), 600)
    assert scales == [4]
    # x4 只有 400，仍需 Lanczos 补到 600
    assert out.size == (600, 480)


def test_super_resolve_failure_falls_back_to_lanczos(monkeypatch):
    class Boom:
        def upsample(self, arr):
            raise cv2.error("boom")

    monkeypatch.setattr(upscale, "_impl", lambda scale: Boom())
    out = upscale.upscale(Image.new("RGB", (100, 80), (50, 60, 70)), 300)
    assert out.size == (300, 240)


def test_real_espcn_model_quadruples():
    if not hasattr(cv2, "dnn_superres"):
        pytest.skip("当前 cv2 没有 dnn_superres（需要 opencv-contrib-python）")
    if not (upscale.SR_DIR / "ESPCN_x4.pb").is_file():
        pytest.skip("缺少 assets/sr/ESPCN_x4.pb")
    out = upscale.upscale(Image.new("RGB", (64, 48), (120, 130, 140)), 250)
    assert out.size == (256, 192)


def test_refine_upscales_seedream_products(tmp_path, monkeypatch):
    """主图补到画布长边、细节图补到落规格长边，且只对 Seedream 产物做。"""
    monkeypatch.setattr(refine, "MAIN_CANVAS", (400, 400))
    monkeypatch.setattr(refine, "DETAIL_SIZE", (600, 400))
    edges = []
    monkeypatch.setattr(upscale, "upscale",
                        lambda img, edge: edges.append(edge) or img)

    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "seedream.md").write_text("{{part}}", encoding="utf-8")
    for name in ("main.jpg", "d1.jpg"):
        Image.new("RGB", (200, 160), (235, 235, 235)).save(tmp_path / name)

    def run_fn(work, _prompt, _cfg):
        out = Path(work) / "out"
        out.mkdir(parents=True, exist_ok=True)
        product = out / "result.png"
        Image.new("RGB", (180, 140), (230, 230, 230)).save(product)
        return RunResult(ok=True, products=[product], error=None, elapsed_s=0.0,
                         attempts=1)

    refine.refine_product(
        tmp_path,
        Selection(main="main.jpg", details=["d1.jpg"],
                  has_background={"d1.jpg": True}),
        tmp_path / "work", SimpleNamespace(), {}, run_fn=run_fn,
        variants=("iron",), prompts_root=prompts)
    assert edges == [400, 600]
