"""细节图品牌标志避让：Seedream 提示词、参考图取景、编排器传参与视觉自检。"""

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image, ImageDraw

from pipeline import brands, refine, seedream, visual_verify
from pipeline.brands import BrandHit
from pipeline.doubao import RunResult
from pipeline.orchestrator import Orchestrator
from pipeline.select import Selection
from pipeline.store import Store, Task
from pipeline import deps as deps_mod
from pipeline.config import Config, DoubaoConfig, FeishuConfig, ReferenceConfig
from pipeline.doubao import DailyLimit
from pipeline.orchestrator import build_deps
from pipeline.refine import RefinedAsset, RefineResult


ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = (ROOT / "assets" / "prompts" / "seedream.md").read_text(encoding="utf-8")


def _red_pixels(path: Path) -> int:
    with Image.open(path) as img:
        arr = np.asarray(img.convert("RGB"))
    mask = (arr[:, :, 0] > 170) & (arr[:, :, 1] < 90) & (arr[:, :, 2] < 90)
    return int(mask.sum())


def _detail_with_logo(path: Path, size=(240, 240), logo=True) -> Path:
    img = Image.new("RGB", size, (150, 175, 205))
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 0, size[0] - 1, 20), fill=(40, 80, 140))
    if logo:
        x, y = int(size[0] * 0.35), int(size[1] * 0.35)
        w, h = int(size[0] * 0.3), int(size[1] * 0.3)
        draw.rectangle((x, y, x + w - 1, y + h - 1), fill=(230, 20, 20))
    img.save(path, "JPEG", quality=95)
    return path


def _prompts(tmp_path: Path) -> Path:
    prompts = tmp_path / "prompts"
    prompts.mkdir(exist_ok=True)
    (prompts / "seedream.md").write_text(
        "{{part}}\n{{background}}\n{{iron}}\n{{detail}}\n"
        "<!-- wash:begin -->\n<!-- wash:end -->", encoding="utf-8")
    return prompts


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
    # 正常细节图仍保留原提示词里的纽扣保真要求
    assert "纽扣" in normal
    assert "不裁切袖口、领口、下摆或纹理" in cropped

    prompt_only = seedream.build_prompt(TEMPLATE, part="细节图", kind="detail",
                                        has_background=True, iron=True,
                                        brand_avoid="prompt")
    assert "品牌标志避让" in prompt_only
    assert "通过移动或放大构图" in prompt_only
    for prompt in (cropped, prompt_only):
        assert "拉链头/拉片" in prompt
        assert "拉链外侧挡布" in prompt
        assert "不替换成素面" in prompt
        assert "成品画面任何位置都不得出现任何品牌标志" not in prompt


def test_prepare_detail_reference_avoid_boxes_removes_logo_area(tmp_path):
    src = _detail_with_logo(tmp_path / "d.jpg")
    assert _red_pixels(src) > 100

    ref = refine._prepare_detail_reference(
        src, tmp_path / "work", "detail-1-iron",
        avoid_boxes=[(0.35, 0.35, 0.3, 0.3)])

    assert ref != src
    with Image.open(ref) as img:
        assert img.width == img.height
        assert img.width <= 240
    assert _red_pixels(ref) == 0


def test_prepare_detail_reference_avoid_boxes_handles_landscape(tmp_path):
    src = _detail_with_logo(tmp_path / "d.jpg", size=(400, 240))
    ref = refine._prepare_detail_reference(
        src, tmp_path / "work", "detail-1-iron",
        avoid_boxes=[(0.35, 0.35, 0.3, 0.3)])
    with Image.open(ref) as img:
        assert img.width == img.height
    assert _red_pixels(ref) == 0


def _fake_pair_factory(captured: list[dict]):
    def fake_pair(original, work_dir, prompt, cfg, run_fn, tag, max_edge=4000,
                  rotate=0.0):
        ref = Path(original)
        captured.append({
            "tag": tag, "ref": ref, "prompt": prompt,
            "ref_red": _red_pixels(ref) if ref.is_file() else -1,
        })
        base = Path(work_dir) / "seedream" / tag / "out"
        base.mkdir(parents=True, exist_ok=True)
        square = Image.new("RGB", (40, 40), (239, 239, 239))
        ImageDraw.Draw(square).rectangle((10, 5, 30, 35), fill=(60, 120, 190))
        tall = Image.new("RGB", (30, 40), (239, 239, 239))
        ImageDraw.Draw(tall).rectangle((3, 4, 27, 36), fill=(60, 120, 190))
        sp, tp = base / "square.jpg", base / "tall.jpg"
        square.save(sp, "JPEG", quality=95)
        tall.save(tp, "JPEG", quality=95)
        return sp, tp
    return fake_pair


def test_refine_detail_with_brand_hit_adjusts_only_matched_image(tmp_path, monkeypatch):
    _detail_with_logo(tmp_path / "细节1.jpg")
    _detail_with_logo(tmp_path / "细节2.jpg", logo=False)
    captured: list[dict] = []
    monkeypatch.setattr(refine, "DETAIL_SIZE", (40, 40))
    monkeypatch.setattr(refine, "DETAIL_3X4_SIZE", (30, 40))
    monkeypatch.setattr(refine, "_anchor_color", lambda img, *a, **k: img)
    monkeypatch.setattr(refine.seedream, "generate_detail_pair",
                        _fake_pair_factory(captured))
    cfg = SimpleNamespace(work_max_edge=2000, parallel_tasks=1)
    selection = Selection(main="", details=["细节1.jpg", "细节2.jpg"],
                          has_background={"细节1.jpg": True, "细节2.jpg": True})
    hit = BrandHit(file="细节1.jpg", brand_id="prada", brand_name="PRADA",
                   boxes=((0.35, 0.35, 0.3, 0.3),))

    result = refine.refine_product(
        tmp_path, selection, tmp_path / "work", cfg, {},
        run_fn=lambda *_a, **_k: None, variants=("iron",),
        prompts_root=_prompts(tmp_path), detail_bg="#EFEFEF",
        brand_avoid={"细节1.jpg": hit})

    assert result.failures == []
    by_tag = {item["tag"]: item for item in captured}
    hit_call, plain_call = by_tag["detail-1-iron"], by_tag["detail-2-iron"]
    assert hit_call["ref_red"] == 0
    assert "品牌标志避让" in hit_call["prompt"]
    assert plain_call["ref"].resolve() == (tmp_path / "细节2.jpg").resolve()
    assert "品牌标志避让" not in plain_call["prompt"]
    assert "品牌标志避让" not in plain_call["prompt"].split("## 细节保真")[0]

    hit_assets = [a for a in result.assets if a.original == "细节1.jpg"]
    plain_assets = [a for a in result.assets if a.original == "细节2.jpg"]
    assert {a.kind for a in hit_assets} == {"detail", "detail3x4"}
    assert all(a.brand_avoid for a in hit_assets)
    assert all(not a.brand_avoid for a in plain_assets)


def test_refine_detail_brand_hit_without_boxes_uses_prompt_only(tmp_path, monkeypatch):
    src = _detail_with_logo(tmp_path / "细节1.jpg")
    captured: list[dict] = []
    monkeypatch.setattr(refine, "DETAIL_SIZE", (40, 40))
    monkeypatch.setattr(refine, "DETAIL_3X4_SIZE", (30, 40))
    monkeypatch.setattr(refine, "_anchor_color", lambda img, *a, **k: img)
    monkeypatch.setattr(refine.seedream, "generate_detail_pair",
                        _fake_pair_factory(captured))
    cfg = SimpleNamespace(work_max_edge=2000, parallel_tasks=1)
    selection = Selection(main="", details=["细节1.jpg"],
                          has_background={"细节1.jpg": True})
    hit = BrandHit(file="细节1.jpg", brand_id="prada", brand_name="PRADA")

    result = refine.refine_product(
        tmp_path, selection, tmp_path / "work", cfg, {},
        run_fn=lambda *_a, **_k: None, variants=("iron",),
        prompts_root=_prompts(tmp_path), brand_avoid={"细节1.jpg": hit})

    assert result.failures == []
    assert captured[0]["ref"].resolve() == src.resolve()
    assert "通过移动或放大构图" in captured[0]["prompt"]
    assert all(a.brand_avoid for a in result.assets)


def test_faith_local_detail_with_brand_hit_crops_logo(tmp_path, monkeypatch):
    _detail_with_logo(tmp_path / "细节1.jpg")
    monkeypatch.setattr(refine, "DETAIL_SIZE", (40, 40))
    monkeypatch.setattr(refine, "DETAIL_3X4_SIZE", (30, 40))

    def fail_pair(*a, **k):
        raise AssertionError("faith 无背景细节图不应调用 Seedream")

    monkeypatch.setattr(refine.seedream, "generate_detail_pair", fail_pair)
    cfg = SimpleNamespace(work_max_edge=2000, parallel_tasks=1)
    selection = Selection(main="", details=["细节1.jpg"],
                          has_background={"细节1.jpg": False})
    hit = BrandHit(file="细节1.jpg", brand_id="prada", brand_name="PRADA",
                   boxes=((0.35, 0.35, 0.3, 0.3),))

    result = refine.refine_product(
        tmp_path, selection, tmp_path / "work", cfg, {},
        run_fn=lambda *_a, **_k: None, variants=("faith",),
        prompts_root=_prompts(tmp_path), brand_avoid={"细节1.jpg": hit})

    assert result.failures == []
    assert {a.kind for a in result.assets} == {"detail", "detail3x4"}
    assert all(a.brand_avoid for a in result.assets)
    for asset in result.assets:
        assert _red_pixels(asset.path) == 0


def test_orchestrator_runs_brand_check_before_refine_and_passes_hits(tmp_path):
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

    def refine_fn(*args, **kwargs):
        calls.append(("refine", kwargs.get("brand_avoid")))
        raise RuntimeError("stop-after-brand")

    deps = SimpleNamespace(
        send_text_fn=lambda *a: "",
        brand_fn=brand_fn,
        select_fn=lambda product_dir, version: Selection(
            "主图.jpg", ["细节1.jpg"], category="shirt"),
        refine_fn=refine_fn, layout_fn=lambda *a: [], verify_main_fn=lambda *a: None)

    orch = Orchestrator(cfg, store, deps, rules_fp="x", clock=lambda: 0.0)
    with pytest.raises(RuntimeError, match="stop-after-brand"):
        orch._process("t1", 0.0)

    assert [item[0] for item in calls] == ["brand", "refine"]
    assert calls[1][1] == {"细节1.jpg": hit}
    events = orch._events("t1", "brand_detected")
    assert len(events) == 1
    assert events[0]["brands"]["细节1.jpg"]["brand_id"] == "prada"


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


def test_deps_visual_verify_marks_brand_avoid_entries(tmp_path, monkeypatch):
    from datetime import time as _time
    product = tmp_path / "watch" / "2026-12-19" / "p1"
    source = product / "01_原始资料"
    source.mkdir(parents=True)
    Image.new("RGB", (64, 64), (230, 230, 230)).save(source / "细节1.jpg")
    gen = tmp_path / "gen_detail.jpg"
    Image.new("RGB", (64, 64), (200, 210, 200)).save(gen)
    refined = RefineResult(assets=[
        RefinedAsset(kind="detail", variant="iron", path=gen,
                     original="细节1.jpg", brand_avoid=True)])
    selection = Selection(main="", details=["细节1.jpg"], category="top")
    doubao = DoubaoConfig(cli="doubao.cmd", timeout_seconds=60, occupied_retries=0,
                          occupied_retry_delay=0, kill_gui=False, kill_image="",
                          work_max_edge=2000, daily_task_limit=10)
    cfg = Config(
        watch_root=tmp_path / "watch", staging_root=tmp_path / "staging",
        settle_seconds=0, run_window=(_time(19, 0), _time(8, 0)),
        doubao=doubao,
        feishu=FeishuConfig(chat_id="", review_timeout_hours=12, expire_hours=24,
                            lark_cli="lark"),
        verify={"visual_check": True},
        reference=ReferenceConfig(enabled=False, max_images=2,
                                  archive_root=tmp_path / "ref"),
        input_dir="01_原始资料", variants=("iron",),
        prompts_root=tmp_path / "prompts")
    limit = DailyLimit(tmp_path / "daily.json", limit=5, day_fn=lambda now: "20261219")
    deps = build_deps(cfg, limit=limit)
    captured = {}

    def fake_exec(cmd, cwd, timeout, on_occupied, stdin_text=None, limit=None):
        captured["prompt"] = stdin_text
        return 0, json.dumps({"results": [
            {"file": "细节1.jpg", "passed": True, "issues": []}]}, ensure_ascii=False)

    monkeypatch.setattr(deps_mod, "_exec_doubao", fake_exec)

    failures = deps.visual_verify_fn(product, selection, refined,
                                     tmp_path / "vdir" / "visual_check", 1)

    assert failures == {}
    assert "品牌标志避让" in captured["prompt"]
