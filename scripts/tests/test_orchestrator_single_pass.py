import json
from dataclasses import asdict
from datetime import time as TimeOfDay
from pathlib import Path
from types import SimpleNamespace
from PIL import Image
import pytest
from pipeline import single_pass, staging, state
from pipeline.brands import BrandHit
from pipeline.orchestrator import Orchestrator, _read_failures
from pipeline.refine import RefineResult, RefinedAsset
from pipeline.select import ColorGroup, Selection
from pipeline.store import Store, Task


def _cfg(tmp_path, auto_archive=False):
    return SimpleNamespace(
        staging_root=tmp_path / "staging", input_dir="", variants=("iron",),
        run_window=(TimeOfDay(0, 0), TimeOfDay(23, 59)),
        review=SimpleNamespace(auto_archive=auto_archive, enabled=False, base_url="",
                               token_hours=72, host="127.0.0.1", tunnel_enabled=False),
        console=SimpleNamespace(enabled=False),
        feishu=SimpleNamespace(callbacks=False))


def _task(tmp_path, product="p1", status=state.QUEUED):
    product_dir = tmp_path / "20261209" / product
    product_dir.mkdir(parents=True)
    store = Store(tmp_path / "db.sqlite"); store.init()
    store.upsert_task(Task("t1", product, str(product_dir), status, 1, "fp", 0.0))
    return store, product_dir


def test_read_failures_includes_attempt_history(tmp_path):
    vdir = tmp_path / "v"
    vdir.mkdir()
    (vdir / "failures.json").write_text(json.dumps([{
        "file": "m.jpg", "variant": "iron", "key": "main", "stage": "generate",
        "reason": "袖口复制", "attempts": 4,
        "attempt_reasons": ["整体亮度：均值 20.0", "背景有涂抹色块", "袖口复制"]}],
        ensure_ascii=False), encoding="utf-8")

    got = _read_failures(vdir)

    assert len(got) == 1
    for part in ("m.jpg", "袖口复制", "整体亮度：均值 20.0", "背景有涂抹色块"):
        assert part in got[0]


def test_process_uses_single_generate_entry_with_brand_avoid(tmp_path):
    store, product_dir = _task(tmp_path)
    hit = BrandHit(file="d.jpg", brand_id="b", brand_name="B", boxes=())
    seen = {}
    def generate_fn(product_dir, selection, version, **kw):
        seen.update(kw)
        vdir = tmp_path / "staging/20261209/p1/v1"
        (vdir / "refined").mkdir(parents=True, exist_ok=True)
        (vdir / single_pass.MARKER).write_text("1", encoding="utf-8")
        return RefineResult(assets=[RefinedAsset("main", "iron",
                                                 vdir / "refined/m.png", "m.jpg")],
                            verdicts=[])
    deps = SimpleNamespace(
        select_fn=lambda pd, v: Selection("m.jpg", ["d.jpg"], category="top",
                                          material="cotton"),
        brand_fn=lambda pd, s, v: {"d.jpg": hit},
        generate_fn=generate_fn,
        layout_fn=lambda refined, out_dir, category, material: [],
        size_fn=None,
        archive_finals_fn=None,
        notify_fn=lambda card: "m",
        send_text_fn=lambda text: "ok")
    cards = []
    deps.notify_fn = lambda card: cards.append(card) or "m"
    orch = Orchestrator(_cfg(tmp_path), store, deps, rules_fp="x", clock=lambda: 0.0)

    orch.run_cycle(0.0)

    assert seen["brand_avoid"] == {"d.jpg": hit}
    assert "only" in seen and "reuse" in seen and "progress" in seen
    task = store.get_task("t1")
    assert task.status == state.AWAITING_REVIEW
    assert len(cards) == 1


def test_zero_usable_assets_fails_product_without_review_card(tmp_path):
    store, product_dir = _task(tmp_path)
    cards = []
    deps = SimpleNamespace(
        select_fn=lambda pd, v: Selection("m.jpg", [], category="top", material="cotton"),
        generate_fn=lambda *a, **k: RefineResult(failures=[{
            "file": "m.jpg", "variant": "iron", "key": "main",
            "stage": "generate", "reason": "一只衣袖变成两只", "attempts": 4}]),
        layout_fn=lambda *a: [], size_fn=None, notify_fn=lambda card: cards.append(card) or "m",
        send_text_fn=lambda text: "ok")
    orch = Orchestrator(_cfg(tmp_path), store, deps, rules_fp="x", clock=lambda: 0.0)

    orch.run_cycle(0.0)

    task = store.get_task("t1")
    assert task.status == state.FAILED
    assert cards == []
    reason = json.loads(store.list_events("t1")[-1].payload)["reason"]
    assert "全部图片生成失败" in reason and "一只衣袖变成两只" in reason


def test_old_staging_without_marker_forces_full_rerun(tmp_path):
    store, product_dir = _task(tmp_path)
    vdir = tmp_path / "staging/20261209/p1/v1"
    (vdir / "refined").mkdir(parents=True)
    stale = vdir / "refined/主图-成品图.png"; stale.write_bytes(b"old")
    store.append_event("t1", "resume_request", json.dumps({"version": 1}), 0.0)
    seen = {}
    def generate_fn(product_dir, selection, version, **kw):
        seen.update(kw)
        seen["stale_exists"] = stale.exists()
        (vdir / single_pass.MARKER).write_text("1", encoding="utf-8")
        return RefineResult(assets=[RefinedAsset("main", "iron",
                                                 vdir / "refined/m.png", "m.jpg")])
    deps = SimpleNamespace(
        select_fn=lambda pd, v: Selection("m.jpg", [], category="top", material="cotton"),
        generate_fn=generate_fn, layout_fn=lambda *a: [], size_fn=None,
        notify_fn=lambda card: "m", send_text_fn=lambda text: "ok")
    orch = Orchestrator(_cfg(tmp_path), store, deps, rules_fp="x", clock=lambda: 0.0)

    orch.run_cycle(0.0)

    assert seen["reuse"] is False and seen["only"] is None
    assert seen["stale_exists"] is False


def test_partial_failures_archive_skips_failed_targets_and_reports(tmp_path):
    store, product_dir = _task(tmp_path, status=state.VERIFYING)
    vdir = tmp_path / "staging/20261209/p1/v1"
    for rel in ("refined/主图-成品图.png", "refined/白底图-成品图.png",
                "refined/规格图-成品图.jpg", "refined/main3x4/主图-成品图.png",
                "uncropped/main.png"):
        p = vdir / rel; p.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGBA" if p.suffix == ".png" else "RGB", (120, 120), "white").save(p)
    (vdir / "failures.json").write_text(json.dumps([{
        "file": "d.jpg", "variant": "iron", "key": "detail:1",
        "stage": "generate", "reason": "袖口复制", "attempts": 4}], ensure_ascii=False),
        encoding="utf-8")
    sel = Selection(main="main.jpg", details=["d.jpg"])
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": sel.__dict__}), 0.0)
    cards = []
    deps = SimpleNamespace(
        archive_finals_fn=lambda sd, pd, bd, s, chosen: staging.archive_finals(
            sd, pd, bd, s, chosen, ("iron",)),
        notify_fn=lambda card: cards.append(card) or "m", send_text_fn=lambda text: "ok")
    orch = Orchestrator(_cfg(tmp_path, auto_archive=True), store, deps, rules_fp="x",
                        clock=lambda: 0.0)

    orch._review(store.get_task("t1"), sel, [], vdir, 0.0)

    assert store.get_task("t1").status == state.ARCHIVED
    assert (product_dir / "03_成图/主图/01_主图.png").is_file()
    assert not (product_dir / "03_成图/细节图/01_细节图.jpg").exists()
    assert (product_dir / "03_成图/00_新建文件夹/main.png").is_file()
    report = json.loads((vdir / "report.json").read_text(encoding="utf-8"))
    assert report["incomplete"] is True
    assert any("袖口复制" in f for f in report["failures"])
    body = cards[0]["elements"][0]["text"]["content"]
    assert "成品不完整：本次有 1 张图未通过或未生成" in body


def test_crop_failure_archives_only_uncropped(tmp_path):
    store, product_dir = _task(tmp_path, status=state.VERIFYING)
    vdir = tmp_path / "staging/20261209/p1/v1"
    p = vdir / "uncropped/main.png"; p.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (120, 120), "white").save(p)
    (vdir / "failures.json").write_text(json.dumps([{
        "file": "main.jpg", "variant": "iron", "key": "main",
        "stage": "crop", "reason": "裁切规划失败：bad", "attempts": 1}],
        ensure_ascii=False), encoding="utf-8")
    sel = Selection(main="main.jpg", details=[])
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": sel.__dict__}), 0.0)
    cards = []
    deps = SimpleNamespace(
        archive_finals_fn=lambda sd, pd, bd, s, chosen: staging.archive_finals(
            sd, pd, bd, s, chosen, ("iron",)),
        notify_fn=lambda card: cards.append(card) or "m", send_text_fn=lambda text: "ok")
    orch = Orchestrator(_cfg(tmp_path, auto_archive=True), store, deps, rules_fp="x",
                        clock=lambda: 0.0)

    orch._review(store.get_task("t1"), sel, [], vdir, 0.0)

    assert store.get_task("t1").status == state.AWAITING_REVIEW
    assert not (product_dir / "03_成图/00_新建文件夹/main.png").exists()
    assert not (product_dir / "03_成图/主图/01_主图.png").exists()
    kinds = [e.kind for e in store.list_events("t1")]
    assert "auto_archive_failed" in kinds and "auto_archived" not in kinds
    report = json.loads((vdir / "report.json").read_text(encoding="utf-8"))
    assert report["incomplete"] is True
    body = cards[0]["elements"][0]["text"]["content"]
    assert "成品不完整" in body and "未自动归档" in body


def test_non_primary_color_failure_skips_combo_auto_archive(tmp_path):
    store, product_dir = _task(tmp_path, status=state.VERIFYING)
    vdir = tmp_path / "staging/20261209/p1/v1"
    for rel in ("refined/主图-红色-成品图.png",
                "refined/main3x4/主图-红色-成品图.png",
                "refined/白底图-成品图.png",
                "refined/规格图-红色-成品图.jpg",
                "uncropped/red.png"):
        p = vdir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGBA" if p.suffix == ".png" else "RGB", (120, 120), "white").save(p)
    (vdir / "failures.json").write_text(json.dumps([{
        "file": "blue.jpg", "variant": "iron", "key": "main:蓝色",
        "stage": "generate", "reason": "袖口复制", "attempts": 4}], ensure_ascii=False),
        encoding="utf-8")
    sel = Selection(main="", details=[], multi_color=True, primary_color="红色",
                    colors=[ColorGroup("红色", "red.jpg"), ColorGroup("蓝色", "blue.jpg")])
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": asdict(sel)}), 0.0)
    deps = SimpleNamespace(
        archive_finals_fn=lambda sd, pd, bd, s, chosen: staging.archive_finals(
            sd, pd, bd, s, chosen, ("iron",)),
        notify_fn=lambda card: "m", send_text_fn=lambda text: "ok")
    orch = Orchestrator(_cfg(tmp_path, auto_archive=True), store, deps, rules_fp="x",
                        clock=lambda: 0.0)

    orch._review(store.get_task("t1"), sel, [], vdir, 0.0)

    assert store.get_task("t1").status == state.ARCHIVED
    assert (product_dir / "03_成图/主图/02_红色.png").is_file()
    assert not (product_dir / "03_成图/主图/01_组合图.png").exists()


def test_uncropped_failure_auto_archive_skips_uncropped(tmp_path):
    store, product_dir = _task(tmp_path, status=state.VERIFYING)
    vdir = tmp_path / "staging/20261209/p1/v1"
    for rel in ("refined/主图-成品图.png",
                "refined/main3x4/主图-成品图.png",
                "refined/白底图-成品图.png",
                "refined/规格图-成品图.jpg"):
        p = vdir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGBA" if p.suffix == ".png" else "RGB", (120, 120), "white").save(p)
    (vdir / "failures.json").write_text(json.dumps([{
        "file": "main.jpg", "variant": "iron", "key": "main", "stage": "crop",
        "reason": "原比例超分校验失败：bad", "attempts": 1,
        "uncropped_failed": True}], ensure_ascii=False), encoding="utf-8")
    sel = Selection(main="main.jpg", details=[])
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": sel.__dict__}), 0.0)
    deps = SimpleNamespace(
        archive_finals_fn=lambda sd, pd, bd, s, chosen: staging.archive_finals(
            sd, pd, bd, s, chosen, ("iron",)),
        notify_fn=lambda card: "m", send_text_fn=lambda text: "ok")
    orch = Orchestrator(_cfg(tmp_path, auto_archive=True), store, deps, rules_fp="x",
                        clock=lambda: 0.0)

    orch._review(store.get_task("t1"), sel, [], vdir, 0.0)

    assert store.get_task("t1").status == state.ARCHIVED
    assert (product_dir / "03_成图/主图/01_主图.png").is_file()
    assert not (product_dir / "03_成图/00_新建文件夹/main.png").exists()
