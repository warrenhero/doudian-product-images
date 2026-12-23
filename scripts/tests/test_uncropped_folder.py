"""03_成图/00_新建文件夹：原图同比例不裁剪版本（最高像素输出 + 内置超分到 4K）。"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from pipeline import refine, select, staging, state, uncropped, verify
from pipeline.brands import BrandHit
from pipeline.doubao import DailyLimitReached
from pipeline.orchestrator import Orchestrator
from pipeline.refine import RefinedAsset, RefineResult
from pipeline.store import Store, Task
from pipeline.verify import MetricResult, Verdict

ROOT = Path(__file__).resolve().parents[2]
PROMPT = ROOT / "assets" / "prompts" / "seedream.md"


def _prompt_template() -> str:
    return PROMPT.read_text(encoding="utf-8")


def _uncropped_prompt(kind, part, background=True, iron=True):
    return uncropped.seedream.build_prompt(
        _prompt_template(), part=part, kind=kind,
        has_background=background, iron=iron, uncropped=True)


def test_uncropped_prompt_requires_highest_pixels_and_no_followup_actions():
    for kind, part in (("main", "主图"), ("detail", "细节图"), ("wash", "水洗标")):
        prompt = _uncropped_prompt(kind, part)
        assert "{{" not in prompt
        assert "最高像素" in prompt
        assert "不要要求 4K" not in prompt
        assert "禁止调用任何工具" in prompt
        assert "禁止编写或运行任何程序" in prompt
        assert "不裁切" in prompt and "不扩画幅" in prompt
        assert "原图" in prompt and "比例" in prompt
        assert "1:1" not in prompt and "3:4" not in prompt
        assert "1200×1200" not in prompt and "900×1200" not in prompt


def test_normal_prompt_keeps_existing_resolution_guidance():
    normal = uncropped.seedream.build_prompt(
        _prompt_template(), part="主图", kind="main",
        has_background=True, iron=True)
    assert "不要要求 4K" in normal
    assert "1200×1200" in normal


def _write_original(path: Path, size: tuple[int, int], color=(210, 210, 210),
                    fmt: str | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    ext = path.suffix.lower()
    if fmt is None:
        fmt = "PNG" if ext == ".png" else "JPEG"
    Image.new("RGB", size, color).save(path, fmt)
    return path


def _selection(details=("d1.jpg",), wash=("w1.jpg",)):
    return select.Selection(
        main="main.jpg", details=list(details),
        purposes={name: "wash_label" for name in wash},
        has_background={name: True for name in details},
        category="top")


def _fast_upscale(monkeypatch, calls: list[int]):
    def fake(img, long_edge):
        calls.append(long_edge)
        scale = long_edge / max(img.size)
        size = (max(1, round(img.width * scale)), max(1, round(img.height * scale)))
        return img.resize(size, Image.Resampling.LANCZOS)
    monkeypatch.setattr(uncropped.upscale, "upscale", fake)


def _fake_outputs(calls: list[str], *, wrong_ratio_for: set[str] | None = None,
                  sizes: dict[str, tuple[int, int]] | None = None):
    """按 Seedream 工作目录名生成固定比例成品，返回和真实 run_fn 相同结构。"""
    from pipeline.doubao import RunResult

    wrong_ratio_for = wrong_ratio_for or set()
    sizes = sizes or {}

    def run_fn(work, prompt, _cfg):
        work = Path(work)
        tag = work.name
        calls.append(tag)
        out = work / "out"
        out.mkdir(parents=True, exist_ok=True)
        if tag.startswith("full-main"):
            size = (160, 120)
        elif tag.startswith("full-detail"):
            size = (120, 160)
        else:
            size = (100, 200)
        for key, value in sizes.items():
            if key in tag:
                size = value
        if any(key in tag for key in wrong_ratio_for):
            size = (160, 160)
        colors = {
            "full-main-red": (200, 30, 30),
            "full-main-blue": (30, 60, 200),
        }
        color = next((v for k, v in colors.items() if k in tag), (180, 190, 200))
        target = out / "result.png"
        Image.new("RGB", size, color).save(target)
        return RunResult(ok=True, products=[target], error=None, elapsed_s=0.0, attempts=1)
    return run_fn


def _generate(tmp_path, monkeypatch, selection, *, run_fn=None, reuse=False,
              only=None, brand_avoid=None, variants=("iron",), prompts=None,
              refined=None):
    source = tmp_path / "src"
    source.mkdir(exist_ok=True)
    calls: list[int] = []
    _fast_upscale(monkeypatch, calls)
    monkeypatch.setattr(uncropped, "_anchor_color", lambda img, *a, **k: img)
    if prompts is None:
        prompts = tmp_path / "prompts"
        prompts.mkdir(exist_ok=True)
        (prompts / "seedream.md").write_text(_prompt_template(), encoding="utf-8")
    out_dir = tmp_path / "out" / "uncropped"
    work = tmp_path / "work"
    result = uncropped.generate(
        source, selection, out_dir, work, SimpleNamespace(parallel_tasks=1),
        {}, run_fn=run_fn or _fake_outputs([]), variants=variants,
        prompts_root=prompts, reuse=reuse, only=only, brand_avoid=brand_avoid,
        refined=refined)
    return result, out_dir, calls


def test_generates_same_ratio_uncropped_versions_and_upscales_to_4k(tmp_path, monkeypatch):
    source = tmp_path / "src"
    source.mkdir()
    _write_original(source / "main.jpg", (400, 300))
    _write_original(source / "d1.jpg", (300, 400))
    _write_original(source / "w1.jpg", (200, 400))
    selection = _selection()
    tags: list[str] = []
    prompts: list[str] = []
    outs = tmp_path / "out" / "uncropped"

    def run_fn(work, prompt, _cfg):
        from pipeline.doubao import RunResult
        work = Path(work)
        tags.append(work.name)
        prompts.append(prompt)
        out = work / "out"
        out.mkdir(parents=True, exist_ok=True)
        if work.name.startswith("full-main"):
            size = (160, 120)
        elif work.name.startswith("full-detail"):
            size = (120, 160)
        else:
            size = (100, 200)
        target = out / "result.png"
        Image.new("RGB", size, (180, 190, 200)).save(target)
        return RunResult(ok=True, products=[target], error=None, elapsed_s=0.0, attempts=1)

    result, out_dir, upscale_calls = _generate(
        tmp_path, monkeypatch, selection, run_fn=run_fn)

    assert result.failures == []
    assert tags == ["full-main-single-iron", "full-detail-1-iron", "full-wash-1-iron"]
    assert all("最高像素" in p and "不裁切" in p for p in prompts)
    assert all("不要要求 4K" not in p for p in prompts)
    assert upscale_calls == [uncropped.TARGET_LONG_EDGE] * 3
    assert uncropped.TARGET_LONG_EDGE == 4096
    expected = {"main.jpg": (4096, 3072), "d1.jpg": (3072, 4096),
                "w1.jpg": (2048, 4096)}
    for name, size in expected.items():
        path = out_dir / name
        assert path.is_file(), name
        with Image.open(path) as img:
            assert img.size == size, (name, img.size)
        with Image.open(source / name) as orig, Image.open(path) as out:
            assert abs(out.width / out.height - orig.width / orig.height) < 0.01


def test_accepts_model_output_without_ratio_enforcement(tmp_path, monkeypatch):
    source = tmp_path / "src"
    source.mkdir()
    _write_original(source / "main.jpg", (400, 300))
    _write_original(source / "d1.jpg", (300, 400))
    _write_original(source / "w1.jpg", (200, 400))
    tags: list[str] = []
    result, out_dir, _ = _generate(
        tmp_path, monkeypatch, _selection(),
        run_fn=_fake_outputs(tags, wrong_ratio_for={"full-main"}))
    assert result.failures == []
    assert (out_dir / "main.jpg").is_file()
    with Image.open(out_dir / "main.jpg") as img:
        assert img.size == (4096, 4096)
    assert (out_dir / "d1.jpg").is_file()
    assert (out_dir / "w1.jpg").is_file()


def test_reuse_skips_existing_and_only_regenerates_selected_original(tmp_path, monkeypatch):
    source = tmp_path / "src"
    source.mkdir()
    for name, size in (("main.jpg", (400, 300)), ("d1.jpg", (300, 400)),
                       ("w1.jpg", (200, 400))):
        _write_original(source / name, size)
    out_dir = tmp_path / "out" / "uncropped"
    out_dir.mkdir(parents=True)
    for name, size in (("main.jpg", (400, 300)), ("d1.jpg", (300, 400)),
                       ("w1.jpg", (200, 400))):
        _write_original(out_dir / name, size)
    calls: list[int] = []
    _fast_upscale(monkeypatch, calls)
    monkeypatch.setattr(uncropped, "_anchor_color", lambda img, *a, **k: img)
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "seedream.md").write_text(_prompt_template(), encoding="utf-8")

    tags: list[str] = []
    whole = uncropped.generate(
        source, _selection(), out_dir, tmp_path / "work",
        SimpleNamespace(parallel_tasks=1), {}, run_fn=_fake_outputs(tags),
        variants=("iron",), prompts_root=prompts, reuse=True)
    assert whole.failures == []
    assert tags == []
    assert {a.path.name for a in whole.assets} == {"main.jpg", "d1.jpg", "w1.jpg"}

    # 损坏文件不复用，只重新生成损坏的图
    (out_dir / "main.jpg").write_bytes(b"broken")
    tags = []
    retry = uncropped.generate(
        source, _selection(), out_dir, tmp_path / "work2",
        SimpleNamespace(parallel_tasks=1), {}, run_fn=_fake_outputs(tags),
        variants=("iron",), prompts_root=prompts, reuse=True)
    assert retry.failures == []
    assert tags == ["full-main-single-iron"]

    # only 只重做指定原图，其他原图成品保留
    tags = []
    partial = uncropped.generate(
        source, _selection(), out_dir, tmp_path / "work3",
        SimpleNamespace(parallel_tasks=1), {}, run_fn=_fake_outputs(tags),
        variants=("iron",), prompts_root=prompts, only=["d1.jpg"])
    assert partial.failures == []
    assert tags == ["full-detail-1-iron"]
    assert {a.path.name for a in partial.assets} == {"main.jpg", "d1.jpg", "w1.jpg"}


def test_multicolor_generates_each_original_with_its_own_color(tmp_path, monkeypatch):
    source = tmp_path / "src"
    source.mkdir()
    _write_original(source / "red.jpg", (400, 300), (200, 30, 30))
    _write_original(source / "blue.jpg", (400, 300), (30, 60, 200))
    selection = select.Selection(
        main="", details=[], multi_color=True, primary_color="红色",
        colors=[select.ColorGroup("红色", "red.jpg"),
                select.ColorGroup("蓝色", "blue.jpg")], category="top")
    tags: list[str] = []
    prompts: list[str] = []
    out_dir = tmp_path / "out" / "uncropped"

    def run_fn(work, prompt, _cfg):
        from pipeline.doubao import RunResult
        work = Path(work)
        tags.append(work.name)
        prompts.append(prompt)
        out = work / "out"
        out.mkdir(parents=True, exist_ok=True)
        target = out / "result.png"
        Image.new("RGB", (160, 120), (180, 180, 180)).save(target)
        return RunResult(ok=True, products=[target], error=None, elapsed_s=0.0, attempts=1)

    result, out_dir, _ = _generate(
        tmp_path, monkeypatch, selection, run_fn=run_fn)
    assert result.failures == []
    assert tags == ["full-main-红色-iron", "full-main-蓝色-iron"]
    assert (out_dir / "red.jpg").is_file() and (out_dir / "blue.jpg").is_file()
    assert "红色" in prompts[0] and "蓝色" in prompts[1]
    assert "多色主图一致性" in prompts[1]
    assert "in/版型参考.jpg" in prompts[1]


def test_uncropped_uses_1to1_finished_images_as_references(tmp_path, monkeypatch):
    source = tmp_path / "src"
    source.mkdir()
    _write_original(source / "main.jpg", (400, 300))
    _write_original(source / "d1.jpg", (300, 400))
    _write_original(source / "w1.jpg", (200, 400))
    ref_dir = tmp_path / "refined"
    ref_dir.mkdir()
    ref_main = _write_original(ref_dir / "主图-成品图.png", (120, 120))
    ref_detail = _write_original(ref_dir / "细节图-1-成品图.jpg", (120, 120))
    ref_wash = _write_original(ref_dir / "水洗标-1-成品图.jpg", (120, 120))
    refined = RefineResult(assets=[
        RefinedAsset("main", "iron", ref_main, "main.jpg"),
        RefinedAsset("detail", "iron", ref_detail, "d1.jpg", "", 1),
        RefinedAsset("wash", "iron", ref_wash, "w1.jpg", "", 1),
    ])
    tags: list[str] = []
    prompts: dict[str, str] = {}
    files: dict[str, list[str]] = {}

    def run_fn(work, prompt, _cfg):
        from pipeline.doubao import RunResult
        work = Path(work)
        tags.append(work.name)
        prompts[work.name] = prompt
        files[work.name] = sorted(p.name for p in (work / "in").iterdir())
        out = work / "out"
        out.mkdir(parents=True, exist_ok=True)
        size = (160, 120) if work.name.startswith("full-main") else (
            (120, 160) if work.name.startswith("full-detail") else (100, 200))
        target = out / "result.png"
        Image.new("RGB", size, (180, 190, 200)).save(target)
        return RunResult(ok=True, products=[target], error=None, elapsed_s=0.0, attempts=1)

    result, out_dir, _ = _generate(
        tmp_path, monkeypatch, _selection(), run_fn=run_fn, refined=refined)
    assert result.failures == []
    assert tags == ["full-main-single-iron", "full-detail-1-iron", "full-wash-1-iron"]
    for tag in tags:
        assert files[tag] == ["参考图.jpg", "成品参考.jpg"], tag
        assert "in/成品参考.jpg" in prompts[tag]
    assert "材质" in prompts["full-main-single-iron"]
    assert "缝线" in prompts["full-detail-1-iron"]
    assert "逐字一致" in prompts["full-wash-1-iron"]
    assert "不要复制" in prompts["full-detail-1-iron"]
    assert "不要复制" in prompts["full-wash-1-iron"]


def test_multicolor_uncropped_uses_primary_uncropped_as_shape_reference(
        tmp_path, monkeypatch):
    source = tmp_path / "src"
    source.mkdir()
    _write_original(source / "red.jpg", (400, 300), (200, 30, 30))
    _write_original(source / "blue.jpg", (400, 300), (30, 60, 200))
    selection = select.Selection(
        main="", details=[], multi_color=True, primary_color="红色",
        colors=[select.ColorGroup("红色", "red.jpg"),
                select.ColorGroup("蓝色", "blue.jpg")], category="top")
    ref_dir = tmp_path / "refined"
    ref_dir.mkdir()
    ref_red = _write_original(ref_dir / "主图-红色-成品图.png", (120, 120))
    ref_blue = _write_original(ref_dir / "主图-蓝色-成品图.png", (120, 120))
    refined = RefineResult(assets=[
        RefinedAsset("main", "iron", ref_red, "red.jpg", "红色"),
        RefinedAsset("main", "iron", ref_blue, "blue.jpg", "蓝色"),
    ])
    tags: list[str] = []
    prompts: dict[str, str] = {}
    files: dict[str, list[str]] = {}
    shape_sizes: dict[str, tuple[int, int]] = {}

    def run_fn(work, prompt, _cfg):
        from pipeline.doubao import RunResult
        work = Path(work)
        tags.append(work.name)
        prompts[work.name] = prompt
        files[work.name] = sorted(p.name for p in (work / "in").iterdir())
        shape = work / "in" / "版型参考.jpg"
        if shape.is_file():
            with Image.open(shape) as img:
                shape_sizes[work.name] = img.size
        out = work / "out"
        out.mkdir(parents=True, exist_ok=True)
        target = out / "result.png"
        Image.new("RGB", (160, 120), (180, 180, 180)).save(target)
        return RunResult(ok=True, products=[target], error=None, elapsed_s=0.0, attempts=1)

    result, out_dir, _ = _generate(
        tmp_path, monkeypatch, selection, run_fn=run_fn, refined=refined)
    assert result.failures == []
    assert tags == ["full-main-红色-iron", "full-main-蓝色-iron"]
    red_tag, blue_tag = tags
    assert files[red_tag] == ["参考图.jpg", "成品参考.jpg"]
    assert files[blue_tag] == ["参考图.jpg", "成品参考.jpg", "版型参考.jpg"]
    assert "in/版型参考.jpg" in prompts[blue_tag]
    assert "红色" in prompts[blue_tag]
    assert "主推色" in prompts[blue_tag]
    assert shape_sizes[blue_tag] == (4000, 3000)


def test_brand_avoid_keeps_full_original_not_cropped_reference(tmp_path, monkeypatch):
    source = tmp_path / "src"
    source.mkdir()
    _write_original(source / "main.jpg", (400, 300))
    _write_original(source / "d1.jpg", (300, 400))
    seen: dict[str, object] = {}

    def run_fn(work, prompt, _cfg):
        from pipeline.doubao import RunResult
        work = Path(work)
        if work.name.startswith("full-detail"):
            seen["prompt"] = prompt
            with Image.open(work / "in" / "参考图.jpg") as img:
                seen["ref_size"] = img.size
        out = work / "out"
        out.mkdir(parents=True, exist_ok=True)
        target = out / "result.png"
        size = (120, 160) if work.name.startswith("full-detail") else (160, 120)
        Image.new("RGB", size, (180, 190, 200)).save(target)
        return RunResult(ok=True, products=[target], error=None, elapsed_s=0.0, attempts=1)

    selection = _selection(wash=())
    hit = BrandHit(file="d1.jpg", brand_id="prada", brand_name="PRADA")
    ref_detail = _write_original(tmp_path / "ref_detail.jpg", (120, 120))
    refined = RefineResult(assets=[
        RefinedAsset("detail", "iron", ref_detail, "d1.jpg", "", 1)])
    result, out_dir, _ = _generate(
        tmp_path, monkeypatch, selection, run_fn=run_fn,
        brand_avoid={"d1.jpg": hit}, refined=refined)
    assert result.failures == []
    assert seen["ref_size"] == (300, 400)
    prompt = str(seen["prompt"])
    assert "品牌标志避让" in prompt
    assert "in/成品参考.jpg" in prompt
    assert "不要复制它的裁切" in prompt
    assert (out_dir / "d1.jpg").is_file()


def test_daily_limit_propagates(tmp_path, monkeypatch):
    source = tmp_path / "src"
    source.mkdir()
    _write_original(source / "main.jpg", (400, 300))
    _fast_upscale(monkeypatch, [])
    monkeypatch.setattr(uncropped, "_anchor_color", lambda img, *a, **k: img)
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "seedream.md").write_text(_prompt_template(), encoding="utf-8")

    def run_fn(*_a, **_k):
        raise DailyLimitReached("上限")

    with pytest.raises(DailyLimitReached):
        uncropped.generate(
            source, select.Selection(main="main.jpg", details=[]),
            tmp_path / "out" / "uncropped", tmp_path / "work",
            SimpleNamespace(parallel_tasks=1), {}, run_fn=run_fn,
            variants=("iron",), prompts_root=prompts)


def test_verify_uncropped_checks_readable_and_4k(tmp_path):
    good = _write_original(tmp_path / "good.jpg", (4096, 3072))
    other_ratio = _write_original(tmp_path / "other.jpg", (4096, 4096))
    small = _write_original(tmp_path / "small.jpg", (1024, 768))
    broken = tmp_path / "broken.jpg"
    broken.write_bytes(b"broken")

    assert verify.verify_uncropped(good).passed is True
    assert verify.verify_uncropped(other_ratio).passed is True

    small_verdict = verify.verify_uncropped(small)
    assert small_verdict.passed is False
    assert "size" in small_verdict.failed

    broken_verdict = verify.verify_uncropped(broken)
    assert broken_verdict.passed is False
    assert "size" in broken_verdict.failed


def test_staging_lists_and_archives_uncropped_folder(tmp_path):
    selection = _selection()
    assert staging.UNCROPPED_SUBDIR in staging.VERSION_SUBDIRS
    names = staging.uncropped_names(selection)
    assert names == ["main.jpg", "d1.jpg", "w1.jpg"]

    staging_dir = tmp_path / "staging"
    for name in names:
        _write_original(staging_dir / staging.UNCROPPED_SUBDIR / name, (40, 30))
    # 其他旧成品目录也放一份，确保 archive_finals 仍会走既有路径
    for sub, name in (("refined", "主图-成品图.png"), ("refined", "白底图-成品图.png"),
                      ("refined", "规格图-成品图.jpg"),
                      ("layout", "细节图-1-成品图.jpg"),
                      ("detail3x4", "细节图-1-成品图.jpg"),
                      ("refined", "水洗标-1-成品图.jpg")):
        _write_original(staging_dir / sub / name, (40, 40))
    product_dir = tmp_path / "product"
    report = staging.archive_finals(
        staging_dir, product_dir, tmp_path / "backup", selection, {}, ("iron",))
    for name in names:
        dst = product_dir / "03_成图" / "00_新建文件夹" / name
        assert dst.is_file()
        assert dst.read_bytes() == (staging_dir / staging.UNCROPPED_SUBDIR / name).read_bytes()
        assert f"00_新建文件夹/{name}" in report.copied

    with_key = staging.final_targets_by_key(selection, ("iron",))
    assert "00_新建文件夹/main.jpg" in with_key["main"]
    assert "00_新建文件夹/d1.jpg" in with_key["detail:1"]
    assert "00_新建文件夹/w1.jpg" in with_key["wash:1"]
    assert "00_新建文件夹/main.jpg" in staging.required_finals(selection, ("iron",))


def test_orchestrator_stages_uncropped_and_deletes_partial_targets(tmp_path):
    work = tmp_path / "work"
    raw = []
    for name in ("main.jpg", "d1.jpg", "w1.jpg"):
        raw.append(_write_original(work / name, (40, 30)))
    result = RefineResult(assets=[
        RefinedAsset("uncropped", "iron", raw[0], "main.jpg"),
        RefinedAsset("uncropped", "iron", raw[1], "d1.jpg", "", 1),
        RefinedAsset("uncropped", "iron", raw[2], "w1.jpg", "", 1),
    ])
    vdir = tmp_path / "v1"
    orch = object.__new__(Orchestrator)
    orch.cfg = SimpleNamespace(variants=("iron",))
    selection = _selection()

    assets, issues = orch._stage_uncropped(result, vdir, selection)
    assert issues == []
    assert {a.path.name for a in assets} == {"main.jpg", "d1.jpg", "w1.jpg"}
    for name in ("main.jpg", "d1.jpg", "w1.jpg"):
        assert (vdir / "uncropped" / name).is_file()

    orch._delete_refined_products(vdir, selection, ["d1.jpg"])
    assert not (vdir / "uncropped" / "d1.jpg").exists()
    assert (vdir / "uncropped" / "main.jpg").is_file()
    assert (vdir / "uncropped" / "w1.jpg").is_file()


def test_stage_uncropped_reports_missing_without_duplicating_failure(tmp_path):
    vdir = tmp_path / "v1"
    raw_main = _write_original(tmp_path / "work" / "main.jpg", (40, 30))
    result = RefineResult(
        assets=[RefinedAsset("uncropped", "iron", raw_main, "main.jpg")],
        failures=[{"file": "d1.jpg", "variant": "iron", "reason": "生成失败"}])
    orch = object.__new__(Orchestrator)
    assets, issues = orch._stage_uncropped(result, vdir, _selection())
    assert len(assets) == 1
    assert [i["file"] for i in issues] == ["d1.jpg", "w1.jpg"]
    assert "原图比例成品缺失" in issues[1]["reason"]


def test_verify_checks_uncropped_asset_and_rerun_maps_original_name(tmp_path, monkeypatch):
    product = tmp_path / "product"
    source = product / "01_原始资料"
    _write_original(source / "main.jpg", (400, 300))
    out = tmp_path / "v1" / "uncropped" / "main.jpg"
    _write_original(out, (4096, 3072))
    selection = select.Selection(main="main.jpg", details=[])
    refined = RefineResult(assets=[
        RefinedAsset("uncropped", "iron", out, "main.jpg")])
    called = {}
    expected = Verdict(False, [MetricResult("ratio", 1.0, False, "比例不符")],
                       ["ratio"], [])

    def fake_verify(path):
        called["args"] = Path(path)
        return expected

    monkeypatch.setattr(verify, "verify_uncropped", fake_verify)
    orch = object.__new__(Orchestrator)
    orch.cfg = SimpleNamespace(input_dir="01_原始资料", verify={}, variants=("iron",))
    orch.deps = SimpleNamespace(
        verify_main_fn=lambda *a: expected,
        verify_detail_fn=lambda *a: expected,
        visual_verify_fn=lambda *a: {
            f"main.jpg{uncropped_suffix()}": "颜色偏黄"})
    results = orch._verify(product, selection, refined, tmp_path / "v1", 1)
    assert called["args"] == out
    assert len(results) == 1
    name, verdict = results[0]
    assert name == f"main.jpg{uncropped_suffix()}"
    assert verdict.passed is False
    assert verdict.failed[0] == "visual"
    from pipeline.orchestrator import _issue_base_name
    assert _issue_base_name(name) == "main.jpg"


def uncropped_suffix():
    from pipeline.orchestrator import UNCROPPED_SUFFIX
    return UNCROPPED_SUFFIX


def test_review_auto_archives_uncropped_folder_when_dependency_present(tmp_path):
    product = tmp_path / "20261209" / "p1"
    product.mkdir(parents=True)
    _write_original(product / "main.jpg", (400, 300))
    _write_original(product / "d1.jpg", (300, 400))
    _write_original(product / "w1.jpg", (200, 400))
    vdir = tmp_path / "staging" / "20261209" / "p1" / "v1"
    _write_original(vdir / "refined" / "主图-成品图.png", (40, 40))
    _write_original(vdir / "refined" / "白底图-成品图.png", (40, 40))
    _write_original(vdir / "refined" / "规格图-成品图.jpg", (40, 40))
    _write_original(vdir / "refined" / "水洗标-1-成品图.jpg", (40, 40))
    _write_original(vdir / "layout" / "细节图-1-成品图.jpg", (40, 40))
    _write_original(vdir / "detail3x4" / "细节图-1-成品图.jpg", (30, 40))
    for name in ("main.jpg", "d1.jpg", "w1.jpg"):
        _write_original(vdir / "uncropped" / name, (30, 40))
    selection = _selection()
    store = Store(tmp_path / "db.sqlite")
    store.init()
    store.upsert_task(Task("t1", product.name, str(product), state.VERIFYING, 1,
                           "fp", 0.0))
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": selection.__dict__}), 1.0)
    cfg = SimpleNamespace(
        staging_root=tmp_path / "staging", input_dir="", variants=("iron",),
        review=SimpleNamespace(auto_archive=True, enabled=False, base_url="",
                               token_hours=72, host="127.0.0.1",
                               tunnel_enabled=False),
        console=SimpleNamespace(enabled=False))

    def archive_finals(staging_dir, product_dir, backup_dir, sel, chosen):
        return staging.archive_finals(staging_dir, product_dir, backup_dir,
                                      sel, chosen, cfg.variants)

    cards: list[dict] = []
    deps = SimpleNamespace(
        archive_finals_fn=archive_finals,
        notify_fn=lambda card: cards.append(card) or "msg_1",
        send_text_fn=lambda text: "ok",
        uncropped_fn=lambda *a, **k: RefineResult())
    orch = Orchestrator(cfg, store, deps, rules_fp="x", clock=lambda: 1000.0)

    orch._review(store.get_task("t1"), selection, [], vdir, 1000.0)

    assert store.get_task("t1").status == state.ARCHIVED
    for name in ("main.jpg", "d1.jpg", "w1.jpg"):
        dst = product / "03_成图" / "00_新建文件夹" / name
        assert dst.is_file()
        assert dst.read_bytes() == (vdir / "uncropped" / name).read_bytes()
    assert len(cards) == 1
