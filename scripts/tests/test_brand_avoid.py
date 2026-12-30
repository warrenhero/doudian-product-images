"""细节图品牌标志避让：Seedream 提示词、参考图取景、编排器传参与视觉自检。"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline import seedream, visual_verify
from pipeline.brands import BrandHit
from pipeline.orchestrator import Orchestrator
from pipeline.refine import RefineResult
from pipeline.select import Selection
from pipeline.store import Store, Task


ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = (ROOT / "assets" / "prompts" / "seedream.md").read_text(encoding="utf-8")




def test_seedream_prompt_adds_brand_avoid_override_only_when_requested():
    normal = seedream.build_prompt(TEMPLATE, part="细节图", kind="detail",
                                   has_background=True, iron=True)
    assert "品牌标志避让" not in normal

    cropped = seedream.build_prompt(TEMPLATE, part="细节图", kind="detail",
                                    has_background=True, iron=True, brand_avoid="crop")
    assert "品牌标志避让" in cropped
    assert "最高优先级" in cropped
    assert "不得出现任何品牌标志" in cropped
    assert "不要补画" in cropped
    assert "不裁切、不放大、不移动构图" in cropped
    # 正常细节图仍保留原提示词里的纽扣保真要求
    assert "纽扣" in normal

    prompt_only = seedream.build_prompt(TEMPLATE, part="细节图", kind="detail",
                                        has_background=True, iron=True,
                                        brand_avoid="prompt")
    assert "品牌标志避让" in prompt_only
    for prompt in (cropped, prompt_only):
        assert "拉头、拉片" in prompt
        assert "拉链外侧挡布" in prompt
        assert "不替换成素面" in prompt
        assert "成品画面任何位置都不得出现任何品牌标志" not in prompt




def test_orchestrator_runs_brand_check_before_generate_and_passes_hits(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    store.init()
    product = tmp_path / "p1"
    product.mkdir()
    store.upsert_task(Task("t1", "p1", str(product), "queued", 1, "fp", 0.0))
    cfg = SimpleNamespace(
        staging_root=tmp_path / "staging", input_dir="", variants=("iron",),
        review=SimpleNamespace(enabled=False, auto_archive=False),
        feishu=SimpleNamespace(callbacks=False))
    calls: list[tuple] = []
    hit = BrandHit(file="细节1.jpg", brand_id="prada", brand_name="PRADA",
                   boxes=((0.1, 0.2, 0.3, 0.4),))

    def brand_fn(product_dir, selection, version):
        calls.append(("brand", version))
        return {"细节1.jpg": hit}

    def generate_fn(*args, **kwargs):
        calls.append(("generate", kwargs.get("brand_avoid")))
        raise RuntimeError("stop-after-brand")

    deps = SimpleNamespace(
        send_text_fn=lambda *a: "",
        brand_fn=brand_fn,
        select_fn=lambda product_dir, version: Selection(
            "主图.jpg", ["细节1.jpg"], category="shirt"),
        generate_fn=generate_fn, layout_fn=lambda *a: [])

    orch = Orchestrator(cfg, store, deps, rules_fp="x", clock=lambda: 0.0)
    with pytest.raises(RuntimeError, match="stop-after-brand"):
        orch._process("t1", 0.0)

    assert [item[0] for item in calls] == ["brand", "generate"]
    assert calls[1][1] == {"细节1.jpg": hit}
    events = orch._events("t1", "brand_detected")
    assert len(events) == 1
    assert events[0]["brands"]["细节1.jpg"]["brand_id"] == "prada"


def test_cached_selection_enters_running_before_slow_brand_check(tmp_path):
    """续跑/重试已有选图时，耗时的品牌识别期间任务必须已是运行态，而非仍在排队。"""
    from dataclasses import asdict
    from pipeline import state

    store = Store(tmp_path / "db.sqlite")
    store.init()
    product = tmp_path / "p1"
    product.mkdir()
    store.upsert_task(Task("t1", "p1", str(product), state.QUEUED, 1, "fp", 0.0))
    selection = Selection("主图.jpg", ["细节1.jpg"], category="shirt")
    store.put_selection("selected", "t1", 1, asdict(selection), 0.0)
    seen: list[str] = []

    def brand_fn(product_dir, selection, version):
        seen.append(store.get_task("t1").status)
        raise RuntimeError("stop-in-brand")

    cfg = SimpleNamespace(
        staging_root=tmp_path / "staging", input_dir="", variants=("iron",),
        review=SimpleNamespace(enabled=False, auto_archive=False),
        feishu=SimpleNamespace(callbacks=False))
    deps = SimpleNamespace(
        send_text_fn=lambda *a: "", brand_fn=brand_fn,
        select_fn=lambda *a: pytest.fail("已有缓存选图不应重新选图"),
        generate_fn=lambda *a, **k: pytest.fail("品牌识别失败不应进入生图"),
        layout_fn=lambda *a: [])
    orch = Orchestrator(cfg, store, deps, rules_fp="x", clock=lambda: 0.0)

    with pytest.raises(RuntimeError, match="stop-in-brand"):
        orch._process("t1", 0.0)

    assert seen == [state.REFINING]


def test_visual_check_prompt_mentions_brand_avoid_exception():
    template = (ROOT / "assets" / "prompts" / "visual_check.md").read_text(encoding="utf-8")
    assert "品牌标志避让" in template

    prompt = visual_verify.build_prompt(
        template, "top",
        [{"file": "细节1.jpg", "kind": "细节图", "original": "in/1.jpg",
          "generated": "in/2.jpg", "brand_avoid": True}])
    assert "品牌标志避让" in prompt
    assert "拉链头/拉片上的原有图案" in prompt
    assert "必须逐字使用上面列出的原图文件名" in prompt or "file" in prompt




def test_build_jobs_emblem_keeps_preserve_flag_without_crop_obstacles():
    from pipeline import brands, single_pass
    from pipeline.select import Selection

    emblem = BrandHit(
        file="d.jpg", brand_id=brands.UNLISTED_BRAND_ID,
        brand_name=brands.UNLISTED_BRAND.name,
        boxes=((0.4, 0.4, 0.2, 0.2),),
        crops={"crop_1x1": (0.1, 0.1, 0.5, 0.5)})
    configured = BrandHit(
        file="b.jpg", brand_id="prada", brand_name="PRADA",
        boxes=((0.1, 0.1, 0.2, 0.2),),
        crops={"crop_1x1": (0.4, 0.1, 0.5, 0.5)})
    sel = Selection(main="", details=["d.jpg", "b.jpg"], category="top")
    jobs = single_pass._build_jobs(
        sel, ("iron",), Path("src"), Path("vdir"),
        {"d.jpg": emblem, "b.jpg": configured})
    by_name = {job.name: job for job in jobs if job.kind == "detail"}
    assert by_name["d.jpg"].brand_avoid is True
    assert by_name["d.jpg"].brand_boxes == ()
    assert by_name["d.jpg"].brand_crops == {}
    assert by_name["b.jpg"].brand_boxes == configured.boxes
    assert by_name["b.jpg"].brand_crops == configured.crops


def test_preplanned_brand_crops_used_only_as_detail_fallback():
    from pipeline import crop_plan, single_pass
    hit = BrandHit(
        file="a.jpg", brand_id="prada", brand_name="PRADA",
        boxes=((0.8, 0.1, 0.1, 0.1),),
        crops={"crop_1x1": (0.1, 0.1, 0.6, 0.8), "crop_3x4": (0.2, 0.1, 0.5, 0.6)})
    detail = single_pass._Job(
        kind="detail", label="细节图", variant="iron", name="a.jpg",
        key="detail:1", stem="细节图-1-熨烫", original=Path("a.jpg"),
        brand_avoid=True, brand_boxes=hit.boxes, brand_crops=dict(hit.crops))
    fixed = single_pass._preplanned_brand_crops(detail, (3000, 2000))
    assert set(fixed) == {crop_plan.CROP_1X1, crop_plan.CROP_3X4}
    for key, ratio in ((crop_plan.CROP_1X1, 1.0), (crop_plan.CROP_3X4, 0.75)):
        box = fixed[key]
        assert (box.w * 3000) / (box.h * 2000) == pytest.approx(ratio, abs=0.01)

    main = single_pass._Job(
        kind="main", label="主图", variant="iron", name="a.jpg", key="main",
        stem="主图-熨烫", original=Path("a.jpg"), brand_crops=dict(hit.crops))
    assert single_pass._preplanned_brand_crops(main, (3000, 2000)) is None
    no_crops = single_pass._Job(
        kind="detail", label="细节图", variant="iron", name="a.jpg",
        key="detail:1", stem="细节图-1-熨烫", original=Path("a.jpg"))
    assert single_pass._preplanned_brand_crops(no_crops, (3000, 2000)) is None
