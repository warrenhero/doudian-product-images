"""打回原因：按品类汇总，未标注的归入「未标注」。"""

import json

from pipeline.review_dashboard import UNLABELED_REASON, reason_stats
from pipeline.store import Store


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


def test_reason_stats_skips_legacy_detail_pixel_and_pair_failures(tmp_path):
    """旧版原生像素数/双画幅配对校验属于历史正常现象，不再计入最近打回原因。"""
    store = _store(tmp_path)
    issues = [
        {"file": "a", "reason": "细节图生成失败：细节图 1:1 成品比例/像素不符："
                                "1536×1536（比例 1.000，要求 1200×1200，比例 1.000）"},
        {"file": "b", "reason": "细节图生成失败：Seedream 未同时产出 1:1 与 3:4 两张细节图成品"
                                "（缺少 1:1、3:4，收到：参考图_1x1.jpg(1536×1536)、"
                                "参考图_3x4.jpg(1330×1773)）"},
        {"file": "c", "reason": "颜色偏黄"},
    ]
    store.append_event("t1", "verify_failed", json.dumps({
        "category": "top", "issues": issues}, ensure_ascii=False), 0.0)

    assert reason_stats(store, "top") == [{"reason": "颜色偏黄", "count": 1}]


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

