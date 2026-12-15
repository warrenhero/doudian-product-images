"""打回原因：按品类汇总，飞书一键打回记「未标注」。"""

import json
from types import SimpleNamespace

from pipeline import state
from pipeline.callbacks import CardAction
from pipeline.orchestrator import Orchestrator
from pipeline.review_dashboard import UNLABELED_REASON, reason_stats
from pipeline.select import Selection
from pipeline.store import Store, Task


def _store(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    store.init()
    return store


def test_reason_stats_counts_and_skips_unlabeled(tmp_path):
    store = _store(tmp_path)
    for at, issues in enumerate([
        [{"file": "a", "reason": "褶皱没熨平"}],
        [{"file": "b", "reason": "褶皱没熨平"}],
        [{"file": "c", "reason": "颜色偏黄"}],
        [{"file": "d", "reason": "颜色偏黄"}],
        [{"file": "e", "reason": "背景有脏点"}],
        [{"file": "f", "reason": UNLABELED_REASON}],
        [{"file": "g", "reason": ""}],
    ]):
        store.append_event("t1", "reject_items",
                           json.dumps({"category": "top", "issues": issues}), float(at))

    assert reason_stats(store, "top") == [
        {"reason": "颜色偏黄", "count": 2},
        {"reason": "褶皱没熨平", "count": 2},
        {"reason": "背景有脏点", "count": 1},
    ]


def test_reason_stats_filters_by_category(tmp_path):
    store = _store(tmp_path)
    store.append_event("t1", "reject_items", json.dumps({
        "category": "top", "issues": [{"file": "a", "reason": "领口塌陷"}]}), 0.0)
    store.append_event("t2", "rejected", json.dumps({
        "category": "pants", "issues": [{"file": "b", "reason": "裤线不直"}]}), 1.0)

    assert reason_stats(store, "top") == [{"reason": "领口塌陷", "count": 1}]
    assert reason_stats(store, "pants") == [{"reason": "裤线不直", "count": 1}]
    assert reason_stats(store, "dress") == []
    assert {item["reason"] for item in reason_stats(store)} == {"领口塌陷", "裤线不直"}


def test_reason_stats_only_looks_at_recent_events(tmp_path):
    store = _store(tmp_path)
    store.append_event("t1", "reject_items", json.dumps({
        "category": "top", "issues": [{"file": "a", "reason": "旧问题"}]}), 0.0)
    for at in range(1, 55):
        store.append_event("t1", "reject_items", json.dumps({
            "category": "top", "issues": [{"file": "b", "reason": "新问题"}]}), float(at))

    reasons = [item["reason"] for item in reason_stats(store, "top")]

    assert reasons == ["新问题"]


def test_feishu_reject_records_unlabeled_reason_and_category(tmp_path, monkeypatch):
    store = _store(tmp_path)
    cfg = SimpleNamespace(staging_root=tmp_path / "staging", variants=("iron",))
    orch = Orchestrator(cfg, store, deps=None, rules_fp="x", clock=lambda: 9.0)
    store.upsert_task(Task("t1", "p1", "dir", state.AWAITING_REVIEW, 1, "fp", 0.0,
                           review_round=1))
    selection = Selection(main="a.jpg", details=["b.jpg"], category="knit")

    monkeypatch.setattr(orch, "_pending_task", lambda action: store.get_task("t1"))
    monkeypatch.setattr(orch, "_load_selection", lambda *a, **k: selection)
    monkeypatch.setattr(orch, "_move_rejected_finals", lambda *a, **k: [])
    monkeypatch.setattr(orch, "_preserve_rejected", lambda *a, **k: None)
    monkeypatch.setattr(orch, "_version_dir", lambda *a, **k: tmp_path)
    monkeypatch.setattr(orch, "_move", lambda *a, **k: None)
    monkeypatch.setattr(orch, "_text_safe", lambda *a, **k: None)
    store.new_version = lambda *a, **k: 2

    orch._on_reject(CardAction("t1", 1, "reject", "bot", 1.0, {}, 1))

    event = [e for e in store.list_events("t1") if e.kind == "rejected"][-1]
    payload = json.loads(event.payload)
    assert {issue["reason"] for issue in payload["issues"]} == {UNLABELED_REASON}
    assert payload["category"] == "top"
