"""细节图预取景：非方形原图裁成方形参考图、不补空白，以及扩画幅补齐提示。"""

from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PIL import Image, ImageDraw

from pipeline import refine
from pipeline.select import Selection


def _landscape_original(path: Path) -> Path:
    """3:2 横向原图：白灰背景上放一块蓝色衣身。"""
    src = Image.new("RGB", (300, 200), (225, 225, 225))
    ImageDraw.Draw(src).rectangle((60, 40, 240, 180), fill=(160, 185, 220))
    src.save(path, "JPEG", quality=95)
    return path


def test_prepare_detail_reference_crops_background_square_without_padding(tmp_path):
    src = _landscape_original(tmp_path / "src.jpg")
    ref = refine._prepare_detail_reference(src, tmp_path / "work", "detail-1-iron")

    assert ref != src
    with Image.open(ref) as img:
        assert img.size == (200, 200)
        rgb = img.convert("RGB")
        # 不补 #EFEFEF 空白带：四角仍是原图灰背景，画面中心是蓝色衣身
        corner = rgb.getpixel((0, 0))
        assert all(abs(c - 225) <= 4 for c in corner), corner
        r, g, b = rgb.getpixel((100, 100))
        assert b > r + 30, (r, g, b)


def test_prepare_detail_reference_crops_square_for_no_background(tmp_path):
    src = _landscape_original(tmp_path / "src.jpg")
    ref = refine._prepare_detail_reference(src, tmp_path / "work", "detail-2-iron")

    with Image.open(ref) as img:
        assert img.size == (200, 200)
        rgb = img.convert("RGB")
        # 不补背景色：四角仍是原图内容（浅灰背景），不是 #EFEFEF 留白
        corner = rgb.getpixel((0, 0))
        assert all(abs(c - 225) <= 4 for c in corner), corner


def test_square_crop_falls_back_to_center_when_corners_not_uniform(tmp_path):
    """原图四角背景不一致（主体掩膜不可信）时居中裁剪，不跟着小块印花跑偏。"""
    src = Image.new("RGB", (300, 200), (225, 225, 225))
    draw = ImageDraw.Draw(src)
    draw.rectangle((0, 0, 30, 30), fill=(185, 185, 185))  # 打乱四角均匀性
    draw.rectangle((245, 80, 265, 120), fill=(60, 110, 190))  # 靠右的小块蓝色细节
    src.save(tmp_path / "src.jpg", "JPEG", quality=95)

    out = refine._prepare_detail_reference(
        tmp_path / "src.jpg", tmp_path / "work", "detail-3-iron")

    with Image.open(out) as img:
        rgb = img.convert("RGB")
        assert img.size == (200, 200)
        # 居中窗口为原图 x=50..250，不含右侧蓝色小块
        r, g, b = rgb.getpixel((170, 100))
        assert b < 240 and r > 180, (r, g, b)


def test_prepare_detail_reference_keeps_square_original(tmp_path):
    src = tmp_path / "square.jpg"
    Image.new("RGB", (200, 200), (180, 180, 180)).save(src)
    ref = refine._prepare_detail_reference(src, tmp_path / "work", "detail-1-iron")
    assert ref == src


def _prompts(tmp_path: Path) -> Path:
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "seedream.md").write_text(
        "{{part}}\n{{background}}\n{{iron}}\n{{detail}}\n"
        "<!-- wash:begin -->\n<!-- wash:end -->",
        encoding="utf-8",
    )
    return prompts


def test_detail_job_sends_cropped_square_reference_and_anchors_color(
    tmp_path, monkeypatch
):
    src = _landscape_original(tmp_path / "d.jpg")
    seen: dict[str, object] = {}

    def fake_generate(original, work_dir, prompt, cfg, run_fn, tag, max_edge=4000,
                      rotate=0.0):
        seen["path"] = Path(original)
        seen["prompt"] = prompt
        with Image.open(original) as img:
            seen["size"] = img.size
            seen["corner"] = img.convert("RGB").getpixel((2, 2))
        out = Image.new("RGB", (100, 100), (239, 239, 239))
        # 模型输出的主体偏暗偏蓝，颜色锚定应把它拉回参考图的浅蓝
        ImageDraw.Draw(out).rectangle((15, 30, 85, 95), fill=(110, 135, 175))
        tall = Image.new("RGB", (75, 100), (239, 239, 239))
        ImageDraw.Draw(tall).rectangle((10, 35, 65, 95), fill=(110, 135, 175))
        base = tmp_path / "seedream" / tag / "out"
        base.mkdir(parents=True, exist_ok=True)
        square, upright = base / "square.jpg", base / "tall.jpg"
        out.save(square, "JPEG", quality=95)
        tall.save(upright, "JPEG", quality=95)
        return square, upright

    monkeypatch.setattr(refine, "DETAIL_SIZE", (100, 100))
    monkeypatch.setattr(refine, "DETAIL_3X4_SIZE", (75, 100))
    monkeypatch.setattr(refine.seedream, "generate_detail_pair", fake_generate)
    cfg = SimpleNamespace(work_max_edge=2000, parallel_tasks=1)
    selection = Selection(main="", details=["d.jpg"], has_background={"d.jpg": True})

    result = refine.refine_product(
        tmp_path, selection, tmp_path / "work", cfg, {},
        run_fn=lambda *_a, **_k: None, variants=("iron",),
        prompts_root=_prompts(tmp_path), detail_bg="#EFEFEF",
    )

    assert result.failures == []
    assert seen["path"] != src
    assert seen["size"] == (200, 200)
    assert all(abs(c - 225) <= 4 for c in seen["corner"])
    assert "不得只填充纯色背景" in str(seen["prompt"])
    assert "可上下自然延展同色背景与留白" not in str(seen["prompt"])
    with Image.open(result.detail_jpgs[0]) as img:
        r, g, b = img.convert("RGB").getpixel((50, 75))
    assert b > r + 30 and r > 130, (r, g, b)


def test_detail_job_allows_full_frame_subject_after_crop(tmp_path, monkeypatch):
    """参考图已裁成方形，模型输出满幅衣身/面料不再按“背景占比不足”误判。"""
    src = _landscape_original(tmp_path / "d.jpg")

    def fake_generate(original, work_dir, prompt, cfg, run_fn, tag, max_edge=4000,
                      rotate=0.0):
        base = tmp_path / "seedream" / tag / "out"
        base.mkdir(parents=True, exist_ok=True)
        square, upright = base / "square.jpg", base / "tall.jpg"
        Image.new("RGB", (100, 100), (140, 165, 200)).save(square, "JPEG", quality=95)
        Image.new("RGB", (75, 100), (140, 165, 200)).save(upright, "JPEG", quality=95)
        return square, upright

    monkeypatch.setattr(refine, "DETAIL_SIZE", (100, 100))
    monkeypatch.setattr(refine, "DETAIL_3X4_SIZE", (75, 100))
    monkeypatch.setattr(refine.seedream, "generate_detail_pair", fake_generate)
    cfg = SimpleNamespace(work_max_edge=2000, parallel_tasks=1)
    selection = Selection(main="", details=["d.jpg"], has_background={"d.jpg": True})

    result = refine.refine_product(
        tmp_path, selection, tmp_path / "work", cfg, {},
        run_fn=lambda *_a, **_k: None, variants=("iron",),
        prompts_root=_prompts(tmp_path), detail_bg="#EFEFEF",
    )

    assert result.failures == []
    assert len(result.detail_jpgs) == 1
    assert any(a.kind == "detail3x4" for a in result.assets)


def test_detail_job_anchors_with_original_not_cropped_reference(tmp_path, monkeypatch):
    """带背景细节图用未裁剪原图做颜色锚定参考，四角不统一时仍按原图判定主体掩膜。"""
    src = Image.new("RGB", (300, 200), (198, 198, 198))
    # 衣身占住右侧两角：原图四角不统一，主体掩膜不可信
    ImageDraw.Draw(src).rectangle((200, 0, 299, 199), fill=(150, 170, 200))
    src.save(tmp_path / "d.jpg", "JPEG", quality=95)
    seen: dict[str, object] = {}

    def fake_generate(original, work_dir, prompt, cfg, run_fn, tag, max_edge=4000,
                      rotate=0.0):
        out = Image.new("RGB", (200, 200), (239, 239, 239))
        ImageDraw.Draw(out).rectangle((40, 40, 160, 160), fill=(180, 195, 225))
        tall = Image.new("RGB", (150, 200), (239, 239, 239))
        ImageDraw.Draw(tall).rectangle((30, 40, 120, 160), fill=(180, 195, 225))
        base = tmp_path / "seedream" / tag / "out"
        base.mkdir(parents=True, exist_ok=True)
        square, upright = base / "square.jpg", base / "tall.jpg"
        out.save(square, "JPEG", quality=95)
        tall.save(upright, "JPEG", quality=95)
        return square, upright

    real_anchor = refine._anchor_color

    def spy_anchor(product, reference, *, subject_only=True, tone=None):
        seen["reference"] = Path(reference)
        seen["subject_only"] = subject_only
        seen["calls"] = seen.get("calls", 0) + 1
        return real_anchor(product, reference, subject_only=subject_only, tone=tone)

    monkeypatch.setattr(refine, "DETAIL_SIZE", (200, 200))
    monkeypatch.setattr(refine, "DETAIL_3X4_SIZE", (150, 200))
    monkeypatch.setattr(refine.seedream, "generate_detail_pair", fake_generate)
    monkeypatch.setattr(refine, "_anchor_color", spy_anchor)
    cfg = SimpleNamespace(work_max_edge=2000, parallel_tasks=1)
    selection = Selection(main="", details=["d.jpg"], has_background={"d.jpg": True})

    result = refine.refine_product(
        tmp_path, selection, tmp_path / "work", cfg, {},
        run_fn=lambda *_a, **_k: None, variants=("iron",),
        prompts_root=_prompts(tmp_path), detail_bg="#EFEFEF",
    )

    assert result.failures == []
    assert seen["reference"].resolve() == (tmp_path / "d.jpg").resolve()
    assert seen["subject_only"] is True
    # 原图掩膜不可信 -> 跳过锚定，成品高光/颜色保持模型输出而不是被桌面分位数拉偏
    with Image.open(result.detail_jpgs[0]) as img:
        r, g, b = img.convert("RGB").getpixel((100, 100))
    assert abs(r - 180) <= 6 and abs(g - 195) <= 6 and abs(b - 225) <= 6, (r, g, b)
