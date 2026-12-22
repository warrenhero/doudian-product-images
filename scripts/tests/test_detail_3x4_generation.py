"""细节图 3:4：由 Seedream 同次按提示词生成 1:1 与 3:4，代码校验比例并缩放落目标像素。"""

from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from pipeline import refine, seedream, staging, verify
from pipeline.config import DetailConfig
from pipeline.doubao import RunResult
from pipeline.orchestrator import Orchestrator
from pipeline.refine import RefineResult, RefinedAsset, refine_product
from pipeline.rules import load_rule
from pipeline.select import Selection
from pipeline.verify import MetricResult, Verdict


def _jpeg(path: Path, size: tuple[int, int], color=(180, 190, 200)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, "JPEG", quality=95)
    return path


def _prompts(tmp_path: Path) -> Path:
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "seedream.md").write_text(
        "{{part}}\n{{background}}\n{{iron}}\n{{detail}}\n"
        "<!-- wash:begin -->\n<!-- wash:end -->", encoding="utf-8")
    return prompts


def test_generate_detail_pair_returns_both_from_single_call(tmp_path):
    src = tmp_path / "src.jpg"
    Image.new("RGB", (400, 300), (200, 200, 200)).save(src)
    calls = []

    def run_fn(work, _prompt, _cfg):
        calls.append(work)
        out = Path(work) / "out"
        out.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (32, 32), (200, 200, 200)).save(out / "square.png")
        Image.new("RGB", (24, 32), (210, 210, 210)).save(out / "tall.jpg")
        return RunResult(ok=True, products=sorted(out.iterdir()),
                         error=None, elapsed_s=0.0, attempts=1)

    square, tall = seedream.generate_detail_pair(
        src, tmp_path / "work", "prompt", SimpleNamespace(), run_fn, "detail-1-iron")

    assert len(calls) == 1
    with Image.open(square) as img:
        assert img.size == (32, 32)
    with Image.open(tall) as img:
        assert img.size == (24, 32)


def test_generate_detail_pair_requires_both_ratios(tmp_path):
    src = tmp_path / "src.jpg"
    Image.new("RGB", (400, 300), (200, 200, 200)).save(src)

    def run_fn(work, _prompt, _cfg):
        out = Path(work) / "out"
        out.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (32, 32), (200, 200, 200)).save(out / "square.png")
        return RunResult(ok=True, products=sorted(out.iterdir()),
                         error=None, elapsed_s=0.0, attempts=1)

    with pytest.raises(RuntimeError, match="3:4"):
        seedream.generate_detail_pair(
            src, tmp_path / "work", "prompt", SimpleNamespace(), run_fn, "detail-1-iron")


def test_refine_detail_outputs_both_ratios_without_cropping(tmp_path, monkeypatch):
    src = tmp_path / "d.jpg"
    Image.new("RGB", (40, 40), (220, 220, 220)).save(src)
    seen_prompt: list[str] = []

    def fake_pair(original, work_dir, prompt, cfg, run_fn, tag, max_edge=4000,
                  rotate=0.0):
        seen_prompt.append(prompt)
        base = Path(work_dir) / "seedream" / tag / "out"
        base.mkdir(parents=True, exist_ok=True)
        square = Image.new("RGB", (40, 40), (239, 239, 239))
        ImageDraw.Draw(square).rectangle((10, 5, 30, 35), fill=(60, 120, 190))
        tall = Image.new("RGB", (30, 40), (239, 239, 239))
        draw = ImageDraw.Draw(tall)
        draw.rectangle((3, 4, 27, 36), fill=(180, 60, 60))
        draw.rectangle((0, 0, 2, 2), fill=(10, 10, 10))  # 3:4 四角也保留独有像素
        draw.rectangle((27, 37, 29, 39), fill=(20, 20, 20))
        sp, tp = base / "square.jpg", base / "tall.jpg"
        square.save(sp, "JPEG", quality=95)
        tall.save(tp, "JPEG", quality=95)
        return sp, tp

    monkeypatch.setattr(refine, "DETAIL_SIZE", (40, 40))
    monkeypatch.setattr(refine, "DETAIL_3X4_SIZE", (30, 40))
    monkeypatch.setattr(refine, "_anchor_color", lambda img, *a, **k: img)
    monkeypatch.setattr(refine.seedream, "generate_detail_pair", fake_pair)
    cfg = SimpleNamespace(work_max_edge=2000, parallel_tasks=1)
    selection = Selection(main="", details=["d.jpg"], has_background={"d.jpg": True})

    result = refine_product(
        tmp_path, selection, tmp_path / "work", cfg, {}, run_fn=lambda *_a, **_k: None,
        variants=("iron",), prompts_root=_prompts(tmp_path), detail_bg="#EFEFEF",
        detail_padding=(0, 0))

    assert result.failures == []
    assert [a.kind for a in result.assets] == ["detail", "detail3x4"]
    square_asset, tall_asset = result.assets
    assert square_asset.path.name == "细节图-1-成品图.jpg"
    assert tall_asset.path.name == "细节图-1-成品图-3x4.jpg"
    with Image.open(square_asset.path) as img:
        assert img.size == (40, 40)
    with Image.open(tall_asset.path) as img:
        assert img.size == (30, 40)
        # 没有从 1:1 裁切/缩放：3:4 独有角落像素与主体都在
        r, g, b = img.convert("RGB").getpixel((15, 20))
        assert r > 140 and g < 100, (r, g, b)
        corner = img.convert("RGB").getpixel((1, 1))
        assert max(corner) < 80, corner
    assert "1:1" in seen_prompt[0] and "3:4" in seen_prompt[0]


@pytest.mark.parametrize("kwargs, top, bottom", [
    ({}, 10, 10),
    ({"detail_padding": (4, 6)}, 4, 6),
])
def test_refine_detail_3x4_applies_white_padding(
    tmp_path, monkeypatch, kwargs, top, bottom
):
    """3:4 成品按 1:1 同一留白标准加纯白上下边，默认各 10px。"""
    src = tmp_path / "d.jpg"
    Image.new("RGB", (40, 40), (220, 220, 220)).save(src)

    def fake_pair(original, work_dir, prompt, cfg, run_fn, tag, max_edge=4000,
                  rotate=0.0):
        base = Path(work_dir) / "seedream" / tag / "out"
        base.mkdir(parents=True, exist_ok=True)
        sp, tp = base / "square.jpg", base / "tall.jpg"
        Image.new("RGB", (40, 40), (239, 239, 239)).save(sp, "JPEG", quality=95)
        tall = Image.new("RGB", (30, 40), (180, 60, 60))
        draw = ImageDraw.Draw(tall)
        draw.rectangle((0, 0, 29, 2), fill=(10, 10, 10))
        draw.rectangle((0, 37, 29, 39), fill=(10, 10, 10))
        tall.save(tp, "JPEG", quality=95)
        return sp, tp

    monkeypatch.setattr(refine, "DETAIL_SIZE", (40, 40))
    monkeypatch.setattr(refine, "DETAIL_3X4_SIZE", (30, 40))
    monkeypatch.setattr(refine, "_anchor_color", lambda img, *a, **k: img)
    monkeypatch.setattr(refine.seedream, "generate_detail_pair", fake_pair)
    cfg = SimpleNamespace(work_max_edge=2000, parallel_tasks=1)
    selection = Selection(main="", details=["d.jpg"], has_background={"d.jpg": True})

    result = refine_product(
        tmp_path, selection, tmp_path / "work", cfg, {}, run_fn=lambda *_a, **_k: None,
        variants=("iron",), prompts_root=_prompts(tmp_path), **kwargs)

    assert result.failures == []
    tall = next(a.path for a in result.assets if a.kind == "detail3x4")
    with Image.open(tall) as img:
        assert img.size == (30, 40)
        rgb = img.convert("RGB")
        for y in list(range(top)) + list(range(40 - bottom, 40)):
            pixel = rgb.getpixel((15, y))
            assert min(pixel) >= 245, (y, pixel)
        r, g, b = rgb.getpixel((15, 20))
        assert r > 140 and g < 100 and b < 100, (r, g, b)


def test_refine_detail_resizes_matching_ratios_to_target_pixels(tmp_path, monkeypatch):
    src = tmp_path / "d.jpg"
    Image.new("RGB", (40, 40), (220, 220, 220)).save(src)

    def fake_pair(original, work_dir, prompt, cfg, run_fn, tag, max_edge=4000,
                  rotate=0.0):
        base = Path(work_dir) / "seedream" / tag / "out"
        base.mkdir(parents=True, exist_ok=True)
        sp, tp = base / "square.jpg", base / "tall.jpg"
        Image.new("RGB", (32, 32), (239, 239, 239)).save(sp, "JPEG")
        Image.new("RGB", (24, 32), (239, 239, 239)).save(tp, "JPEG")
        return sp, tp

    monkeypatch.setattr(refine, "DETAIL_SIZE", (40, 40))
    monkeypatch.setattr(refine, "DETAIL_3X4_SIZE", (30, 40))
    monkeypatch.setattr(refine, "_anchor_color", lambda img, *a, **k: img)
    monkeypatch.setattr(refine.seedream, "generate_detail_pair", fake_pair)
    cfg = SimpleNamespace(work_max_edge=2000, parallel_tasks=1)
    selection = Selection(main="", details=["d.jpg"], has_background={"d.jpg": True})

    result = refine_product(
        tmp_path, selection, tmp_path / "work", cfg, {}, run_fn=lambda *_a, **_k: None,
        variants=("iron",), prompts_root=_prompts(tmp_path), detail_bg="#EFEFEF")

    assert result.failures == []
    sizes = {a.kind: Image.open(a.path).size for a in result.assets}
    assert sizes == {"detail": (40, 40), "detail3x4": (30, 40)}


@pytest.mark.parametrize("sizes", [((40, 40), (40, 40)), ((40, 30), (30, 40))])
def test_refine_detail_rejects_wrong_ratio(tmp_path, monkeypatch, sizes):
    src = tmp_path / "d.jpg"
    Image.new("RGB", (40, 40), (220, 220, 220)).save(src)
    square_size, tall_size = sizes

    def fake_pair(original, work_dir, prompt, cfg, run_fn, tag, max_edge=4000,
                  rotate=0.0):
        base = Path(work_dir) / "seedream" / tag / "out"
        base.mkdir(parents=True, exist_ok=True)
        sp, tp = base / "square.jpg", base / "tall.jpg"
        Image.new("RGB", square_size, (239, 239, 239)).save(sp, "JPEG")
        Image.new("RGB", tall_size, (239, 239, 239)).save(tp, "JPEG")
        return sp, tp

    monkeypatch.setattr(refine, "DETAIL_SIZE", (40, 40))
    monkeypatch.setattr(refine, "DETAIL_3X4_SIZE", (30, 40))
    monkeypatch.setattr(refine, "_anchor_color", lambda img, *a, **k: img)
    monkeypatch.setattr(refine.seedream, "generate_detail_pair", fake_pair)
    cfg = SimpleNamespace(work_max_edge=2000, parallel_tasks=1)
    selection = Selection(main="", details=["d.jpg"], has_background={"d.jpg": True})

    result = refine_product(
        tmp_path, selection, tmp_path / "work", cfg, {}, run_fn=lambda *_a, **_k: None,
        variants=("iron",), prompts_root=_prompts(tmp_path), detail_bg="#EFEFEF")

    assert result.assets == []
    assert result.failures
    assert "比例不符" in result.failures[0]["reason"]


def test_seedream_default_pixels_resized_to_1200_and_900x1200(tmp_path):
    """Seedream 原生输出 1536×1536 / 1330×1773：比例达标，由代码规格化为目标像素。"""
    square = _jpeg(tmp_path / "square.jpg", (1536, 1536))
    tall = _jpeg(tmp_path / "tall.jpg", (1330, 1773))

    detail = refine._require_detail_image(square, refine.DETAIL_SIZE, "1:1")
    detail_3x4 = refine._require_detail_image(tall, refine.DETAIL_3X4_SIZE, "3:4")

    assert detail.size == (1200, 1200)
    assert detail_3x4.size == (900, 1200)


def test_verify_detail_3x4_runs_full_detail_checks(tmp_path):
    rules = load_rule("verify", Path(__file__).resolve().parents[2] / "assets" / "rules")
    original = _jpeg(tmp_path / "orig.jpg", (900, 1200), color=(230, 230, 230))
    good = _jpeg(tmp_path / "good.jpg", (900, 1200), color=(230, 230, 230))
    verdict = verify.verify_detail_3x4(good, original, rules)
    assert verdict.passed is True
    assert [m.name for m in verdict.results] == [
        "ratio", "size", "exposure", "highlight", "corner",
        "ab", "delta_e", "texture", "parts",
    ]

    square = _jpeg(tmp_path / "square.jpg", (1200, 1200), color=(230, 230, 230))
    failed = verify.verify_detail_3x4(square, original, rules)
    assert failed.passed is False
    assert "ratio" in failed.failed and "size" in failed.failed

    # 比例在 1% 容差内但像素数不对，仍判不合格
    near = _jpeg(tmp_path / "near.jpg", (901, 1200), color=(230, 230, 230))
    near_verdict = verify.verify_detail_3x4(near, original, rules)
    assert near_verdict.passed is False
    assert near_verdict.failed == ["size"]

    # 3:4 也按细节图阻断项校验：原图明亮而成品近黑必须拦下
    black = _jpeg(tmp_path / "black.jpg", (900, 1200), color=(10, 10, 10))
    black_verdict = verify.verify_detail_3x4(black, original, rules)
    assert black_verdict.passed is False
    assert "exposure" in black_verdict.failed


def test_verify_detail_3x4_ignores_standard_white_padding_bars(tmp_path):
    """3:4 验证按配置剥离上下标准白边，不把纯白留白误算进四角/曝光指标。"""
    rules = load_rule("verify", Path(__file__).resolve().parents[2] / "assets" / "rules")
    original = _jpeg(tmp_path / "orig.jpg", (900, 1200), color=(230, 230, 230))
    padded = Image.new("RGB", (900, 1200), (255, 255, 255))
    padded.paste(Image.new("RGB", (900, 1170), (230, 230, 230)), (0, 20))
    path = tmp_path / "padded.jpg"
    padded.save(path, "JPEG", quality=95)

    verdict = verify.verify_detail_3x4(path, original, rules, padding=(20, 10))
    assert verdict.passed is True, verdict.failed
    stripped_corner = next(m for m in verdict.results if m.name == "corner")
    assert stripped_corner.passed is True
    assert abs(stripped_corner.value - 230) <= 1

    unstripped = verify.verify_detail_3x4(path, original, rules)
    raw_corner = next(m for m in unstripped.results if m.name == "corner")
    assert raw_corner.passed is False
    assert raw_corner.value > 230


def test_orchestrator_verifies_detail_3x4_with_original_and_rules(tmp_path, monkeypatch):
    product = tmp_path / "产品A"
    source = product / "01_原始资料"
    source.mkdir(parents=True)
    (source / "细节1.jpg").write_bytes(b"x")
    tall_out = tmp_path / "细节图-1-成品图-3x4.jpg"
    tall_out.write_bytes(b"x")
    selection = Selection(main="", details=["细节1.jpg"], category="top")
    refined = RefineResult(assets=[
        RefinedAsset(kind="detail3x4", variant="iron", path=tall_out,
                     original="细节1.jpg", index=1),
    ])
    called = {}
    expected = Verdict(False, [MetricResult("exposure", None, False, "近黑")],
                       ["exposure"], [])

    def fake_verify(path, original, rules, *, padding=(0, 0)):
        called["args"] = (Path(path), Path(original), rules, tuple(padding))
        return expected

    monkeypatch.setattr(verify, "verify_detail_3x4", fake_verify)
    orch = object.__new__(Orchestrator)
    orch.cfg = SimpleNamespace(
        input_dir="01_原始资料", verify={"detail_size": [1200, 1200]},
        detail=DetailConfig(background="#EFEFEF", padding_top=25, padding_bottom=5))
    orch.deps = SimpleNamespace()

    results = orch._verify(product, selection, refined, tmp_path / "v1", 1)

    assert called["args"] == (tall_out, source / "细节1.jpg",
                              {"detail_size": [1200, 1200]}, (25, 5))
    assert results == [("细节1.jpg（3:4）", expected)]


def test_archive_finals_copies_generated_3x4_without_crop(tmp_path, monkeypatch):
    staging_dir = tmp_path / "staging"
    product_dir = tmp_path / "product"
    refined = staging_dir / "refined"
    _jpeg(refined / "主图-成品图.png", (40, 40))
    _jpeg(refined / "白底图-成品图.png", (40, 40))
    _jpeg(refined / "规格图-成品图.jpg", (40, 40))
    _jpeg(refined / "细节图-1-成品图.jpg", (40, 40))
    _jpeg(staging_dir / "layout" / "细节图-1-成品图.jpg", (120, 120),
          color=(200, 10, 10))
    tall_src = _jpeg(staging_dir / "detail3x4" / "细节图-1-成品图.jpg", (90, 120),
                    color=(10, 200, 30))
    selection = Selection(main="main.jpg", details=["d.jpg"])

    def fail_crop(*_a, **_k):
        raise AssertionError("3:4 不应再从 1:1 裁切派生")

    monkeypatch.setattr(staging, "crop_detail_3x4", fail_crop)
    staging.archive_finals(staging_dir, product_dir, tmp_path / "backup",
                           selection, {}, ("iron",))

    dst = product_dir / "03_成图" / "细节图3x4" / "01_细节图.jpg"
    assert dst.is_file()
    assert dst.read_bytes() == tall_src.read_bytes()
    assert (product_dir / "03_成图" / "细节图" / "01_细节图.jpg").is_file()


def test_stage_refined_places_3x4_directly_in_detail3x4(tmp_path):
    work = tmp_path / "work"
    raw_main = _jpeg(work / "refined" / "主图-成品图.png", (20, 20))
    raw_detail = _jpeg(work / "refined" / "细节图-1-成品图.jpg", (20, 20))
    raw_tall = _jpeg(work / "refined" / "细节图-1-成品图-3x4.jpg", (15, 20),
                     color=(20, 150, 200))
    result = RefineResult(assets=[
        RefinedAsset("main", "iron", raw_main, "main.jpg"),
        RefinedAsset("detail", "iron", raw_detail, "d.jpg", "", 1, True),
        RefinedAsset("detail3x4", "iron", raw_tall, "d.jpg", "", 1, True),
    ])
    selection = Selection(main="main.jpg", details=["d.jpg"],
                          has_background={"d.jpg": True})
    orch = object.__new__(Orchestrator)
    orch.cfg = SimpleNamespace(variants=("iron",))
    vdir = tmp_path / "v1"

    staged, issues = orch._stage_refined(result, vdir, selection)

    assert issues == []
    assert (vdir / "refined" / "细节图-1-成品图.jpg").is_file()
    assert not (vdir / "refined" / "细节图-1-成品图-3x4.jpg").exists()
    tall = vdir / "detail3x4" / "细节图-1-成品图.jpg"
    assert tall.is_file() and tall.read_bytes() == raw_tall.read_bytes()
    asset = next(a for a in staged.assets if a.kind == "detail3x4")
    assert asset.path == tall
