import cv2
import pytest
from PIL import Image

from pipeline import upscale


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


def test_rgba_alpha_channel_is_preserved_through_super_resolution(monkeypatch):
    class Fake:
        def upsample(self, arr):
            return cv2.resize(arr, (arr.shape[1] * 2, arr.shape[0] * 2))

    monkeypatch.setattr(upscale, "_impl", lambda scale: Fake() if scale == 2 else None)
    rgba = Image.new("RGBA", (100, 80), (0, 0, 0, 0))
    rgba.paste(Image.new("RGBA", (50, 80), (200, 30, 20, 255)), (50, 0))
    out = upscale.upscale(rgba, 200)
    assert out.size == (200, 160)
    assert "A" in out.getbands()
    assert out.getpixel((0, 0))[3] == 0
    assert out.getpixel((190, 0))[3] == 255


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
