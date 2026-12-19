"""尺码图进入审核看板：展示原图与两种画幅，打回只重做尺码图。"""

import json
from dataclasses import asdict
from urllib.parse import unquote
from types import SimpleNamespace

from PIL import Image

from pipeline import refine, state
from pipeline.callbacks import CardAction
from pipeline.orchestrator import Orchestrator, batch_of
from pipeline.review_dashboard import build_manifest, media_path
from pipeline.select import Selection
from pipeline.store import Store, Task


def _img(path, color=(240, 240, 240)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (80, 80), color).save(path)
    return path


def _cfg(tmp_path):
    return SimpleNamespace(
        staging_root=tmp_path / "staging", input_dir="", variants=("iron",),
        review=SimpleNamespace(auto_archive=False, enabled=False),
        console=SimpleNamespace(enabled=False))


def _selection():
    return Selection("main.jpg", details=["d.jpg"],
                     purposes={"size.jpg": "model_size"})


def _vdir(tmp_path):
    return tmp_path / "staging" / "20261219" / "p1" / "v1"


def test_manifest_includes_size_card_and_media_route(tmp_path):
    product = tmp_path / "20261219" / "p1"
    _img(product / "size.jpg")
    vdir = _vdir(tmp_path)
    _img(vdir / "size" / "尺码图.jpg")
    _img(vdir / "size" / "尺码图_方图.jpg")
    store = Store(tmp_path / "db.sqlite")
    store.init()
    store.upsert_task(Task("t1", "p1", str(product), state.ARCHIVED, 1, "fp", 0.0,
                           review_round=1))
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": asdict(_selection())}), 1.0)
    try:
        data = build_manifest(_cfg(tmp_path), store, store.get_task("t1"),
                              {"token": "tok", "round": 1})
        media = media_path(_cfg(tmp_path), store.get_task("t1"), "size", "尺码图.jpg")
    finally:
        store.close()

    card = next(c for c in data["groups"] if c["kind"] == "size")
    assert card["key"] == "size" and card["selectable"] is False
    assert card["subtitle"] == "size.jpg"
    assert card["original"]["thumb"].startswith("/media/tok/original/size.jpg")
    assert [it["label"] for it in card["items"]] == ["尺码图 1:1", "尺码图 3:4"]
    urls = [unquote(it["refined"]["thumb"].split("?")[0]) for it in card["items"]]
    assert urls == ["/media/tok/size/尺码图_方图.jpg", "/media/tok/size/尺码图.jpg"]
    assert media == vdir / "size" / "尺码图.jpg"


def test_manifest_omits_size_card_without_size_source(tmp_path):
    product = tmp_path / "20261219" / "p1"
    product.mkdir(parents=True)
    store = Store(tmp_path / "db.sqlite")
    store.init()
    store.upsert_task(Task("t1", "p1", str(product), state.AWAITING_REVIEW, 1, "fp", 0.0,
                           review_round=1))
    selection = Selection("main.jpg", details=["d.jpg"])
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": asdict(selection)}), 1.0)
    try:
        data = build_manifest(_cfg(tmp_path), store, store.get_task("t1"),
                              {"token": "tok", "round": 1})
    finally:
        store.close()
    assert not [c for c in data["groups"] if c["kind"] == "size"]


def _orch(tmp_path):
    product = tmp_path / "20261219" / "p1"
    _img(product / "size.jpg")
    _img(product / "03_成图" / "模特尺码图" / "尺码图.jpg")
    _img(product / "03_成图" / "模特尺码图3x4" / "尺码图.jpg")
    _img(product / "03_成图" / "主图" / "01_主图.png")
    vdir = _vdir(tmp_path)
    _img(vdir / "size" / "尺码图.jpg")
    _img(vdir / "size" / "尺码图_方图.jpg")
    (vdir / "size" / ".reuse.json").write_text(
        json.dumps({"signature": "old", "outputs": ["尺码图.jpg"]}), encoding="utf-8")
    store = Store(tmp_path / "db.sqlite")
    store.init()
    store.upsert_task(Task("t1", "p1", str(product), state.ARCHIVED, 1, "fp", 0.0,
                           review_round=1))
    selection = _selection()
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": asdict(selection)}), 1.0)
    calls = []

    def size_fn(product_dir, sel, out_dir):
        calls.append(1)
        out_dir.mkdir(parents=True, exist_ok=True)
        for name in ("尺码图.jpg", "尺码图_方图.jpg"):
            Image.new("RGB", (50, 50), (250, 250, 250)).save(out_dir / name)
        return [out_dir / "尺码图.jpg", out_dir / "尺码图_方图.jpg"]

    deps = SimpleNamespace(size_fn=size_fn, send_text_fn=lambda text: "ok")
    orch = Orchestrator(_cfg(tmp_path), store, deps, rules_fp="x", clock=lambda: 2000.0)
    return orch, store, product, vdir, selection, calls


def test_reject_size_only_reruns_size_chart(tmp_path):
    """尺码图标不合格：移出已归档成品、清复用标记，只重做尺码图不重做商品图。"""
    orch, store, product, vdir, selection, calls = _orch(tmp_path)

    action = CardAction("t1", 1, "reject_items", "tester", 2000.0,
                        {"rejections": {"size": "尺码数字识别错了"}}, 1)
    orch._on_reject_items(action)

    assert store.get_task("t1").status == state.QUEUED
    dropped = product / "04_存档" / "不合格" / f"{batch_of(1)}-r1"
    assert (dropped / "模特尺码图" / "尺码图.jpg").is_file()
    assert (dropped / "模特尺码图3x4" / "尺码图.jpg").is_file()
    assert not (product / "03_成图" / "模特尺码图" / "尺码图.jpg").exists()
    assert (product / "03_成图" / "主图" / "01_主图.png").is_file()
    assert not (vdir / "size" / ".reuse.json").exists()
    event = [e for e in store.list_events("t1") if e.kind == "reject_items"][-1]
    assert json.loads(event.payload)["issues"] == [
        {"file": "size", "reason": "尺码数字识别错了"}]
    assert orch._rerun_scope("t1", 1, selection) == ([], None)

    outputs, error = orch._run_size("t1", product, selection, vdir, 2000.0)
    assert error == "" and len(outputs) == 2 and len(calls) == 1
    orch._run_size("t1", product, selection, vdir, 3000.0)
    assert len(calls) == 1  # 新结果重新写入复用标记，后续不再重复调用
    store.close()


def test_rerun_scope_combines_product_issue_and_ignores_size_feedback(tmp_path):
    orch, store, _product, _vdir, selection, _calls = _orch(tmp_path)
    store.append_event("t1", "reject_items", json.dumps({
        "version": 1, "issues": [
            {"file": "d.jpg", "reason": "颜色偏黄"},
            {"file": "size", "reason": "尺码数字识别错"}]}), 2.0)

    names, feedback = orch._rerun_scope("t1", 1, selection)

    assert names == ["d.jpg"]
    assert feedback == "d.jpg：颜色偏黄"
    store.close()


def test_refine_with_empty_scope_keeps_all_existing_assets(tmp_path, monkeypatch):
    """only=[] 时保持全部已有成品，不调用 Seedream，也不丢细节图。"""
    work = tmp_path / "work"
    refined = work / "refined"
    refined.mkdir(parents=True)
    Image.new("RGB", (8, 8), (200, 200, 200)).save(refined / "主图-成品图.png")
    Image.new("RGB", (8, 8), (180, 180, 180)).save(refined / "细节图-1-成品图.jpg")
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "seedream.md").write_text(
        "{{part}} {{color}} {{background}} {{iron}}", encoding="utf-8")

    def no_call(*_args, **_kwargs):
        raise AssertionError("only=[] 不应调用 Seedream")

    monkeypatch.setattr(refine.seedream, "generate", no_call)
    selection = Selection("main.jpg", details=["d.jpg"],
                          has_background={"d.jpg": True})
    cfg = SimpleNamespace(work_max_edge=2000, parallel_tasks=1)
    result = refine.refine_product(
        tmp_path, selection, work, cfg, {}, run_fn=lambda *_a, **_k: None,
        variants=("iron",), only=[], prompts_root=prompts)

    assert result.failures == []
    names = {a.path.name for a in result.assets}
    assert f"主图-成品图.png" in names and f"细节图-1-成品图.jpg" in names
