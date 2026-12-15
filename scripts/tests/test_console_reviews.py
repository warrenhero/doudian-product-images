"""控制台逐图审核列表：默认列最近 24 小时的款，也能按日期翻历史批次。"""

import json
import time
from datetime import datetime
from types import SimpleNamespace

from pipeline import state
from pipeline.console_server import ConsoleServer
from pipeline.review_dashboard import resolve_token
from pipeline.store import Store, Task


def _make(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    cfg = SimpleNamespace(
        watch_root=tmp_path / "watch", input_dir="01_原始资料", settle_seconds=0,
        staging_root=staging,
        console=SimpleNamespace(host="127.0.0.1", token="", token_required=False),
        review=SimpleNamespace(enabled=True, token_hours=72, base_url="", host="127.0.0.1"),
    )
    db = tmp_path / "db.sqlite"
    store = Store(db)
    try:
        store.init()
    finally:
        store.close()
    return ConsoleServer(cfg, db, deps=None), db


def _add(db, task_id: str, status: str, at: float, review_round: int = 0) -> None:
    store = Store(db)
    try:
        store.upsert_task(Task(task_id, task_id, "dir", status, 1, "fp", at,
                               review_round=review_round))
    finally:
        store.close()


def test_only_tasks_touched_in_last_24h_are_listed(tmp_path):
    """默认窗口是最近 24 小时：24 小时内动过的在列表里，更早的不再堆在首屏。"""
    server, db = _make(tmp_path)
    now = time.time() - time.timezone
    _add(db, "recent", state.AWAITING_REVIEW, now - 60)
    _add(db, "old", state.AWAITING_REVIEW, now - 25 * 3600)

    items = server.reviews()["items"]

    assert [item["task_id"] for item in items] == ["recent"]


def _at(year: int, month: int, day: int, hour: int = 10) -> float:
    """本地某天某点，转成 local_now 口径（与 Orchestrator/控制台一致）。"""
    return datetime(year, month, day, hour).timestamp() - time.timezone


def test_day_param_selects_that_batch(tmp_path):
    """传入日期时只看那一天：历史批次按需要翻出来，而不是永远看不到。"""
    server, db = _make(tmp_path)
    server.clock = lambda: _at(2026, 12, 12)
    _add(db, "yesterday", state.AWAITING_REVIEW, _at(2026, 12, 11, 9))
    _add(db, "today", state.AWAITING_REVIEW, _at(2026, 12, 12, 9))

    assert [item["task_id"] for item in server.reviews()["items"]] == ["today"]
    assert [item["task_id"] for item in server.reviews("2026-12-11")["items"]] == [
        "yesterday"]


def test_days_lists_batches_with_counts(tmp_path):
    """日期下拉的候选：每个有未决策款的日期一条，带款数，新的在前。"""
    server, db = _make(tmp_path)
    server.clock = lambda: _at(2026, 12, 12)
    _add(db, "a", state.AWAITING_REVIEW, _at(2026, 12, 11, 9))
    _add(db, "b", state.AWAITING_REVIEW, _at(2026, 12, 11, 15))
    _add(db, "c", state.AWAITING_REVIEW, _at(2026, 12, 10, 15))

    days = server.reviews()["days"]

    assert days == [{"date": "2026-12-11", "count": 2},
                    {"date": "2026-12-10", "count": 1}]


def test_bad_day_is_rejected(tmp_path):
    """日期格式不对要报错，不能被当成某个奇怪的时间窗口。"""
    server, _db = _make(tmp_path)

    try:
        server.reviews("2026/12/12")
    except ValueError:
        return
    raise AssertionError("非法日期应被拒绝")


def test_old_task_keeps_its_review_link(tmp_path):
    """不在列表里的旧款，已发出去的审核链接仍然有效，不会被这次改动误伤。"""
    server, db = _make(tmp_path)
    now = time.time() - time.timezone
    _add(db, "yesterday", state.AWAITING_REVIEW, now - 26 * 3600)
    store = Store(db)
    try:
        store.append_event("yesterday", "review_link", json.dumps({
            "version": 1, "round": 1, "token": "keep-me",
            "expires_at": time.time() + 3600}), now)
    finally:
        store.close()

    items = server.reviews()["items"]
    store = Store(db)
    try:
        task, _payload, error = resolve_token(store, "keep-me")
    finally:
        store.close()

    assert items == []
    assert error == "" and task.task_id == "yesterday"


def _blocked(db) -> None:
    """一款被阻塞：重跑用尽仍未通过，本轮带 review_link。"""
    now = time.time() - time.timezone
    _add(db, "b1", state.AWAITING_REVIEW, now, review_round=1)  # 发待处理卡时轮次已落盘
    store = Store(db)
    try:
        store.append_event("b1", "review_link", json.dumps({
            "version": 1, "round": 1, "token": "b1-token",
            "expires_at": time.time() + 3600}), now)
        store.append_event("b1", "blocked", json.dumps({
            "version": 1, "failures": ["a.png：构图"],
            "issues": [{"file": "a.png", "reason": "构图"}]}), now)
    finally:
        store.close()


def test_blocked_task_offers_retry_and_manual(tmp_path):
    """自动重跑用尽的款在列表里标记 pending，控制台据此显示「继续重跑 / 人工接手」。"""
    server, db = _make(tmp_path)
    _blocked(db)

    items = server.reviews()["items"]

    assert [(item["task_id"], item["pending"], item["auto_archived"]) for item in items] == [
        ("b1", True, False)]


def test_passed_task_is_not_pending(tmp_path):
    """验收一次就通过、只等人工确认的款不算 pending：重跑会把合格的图白做一遍。"""
    server, db = _make(tmp_path)
    now = time.time() - time.timezone
    _add(db, "ok", state.AWAITING_REVIEW, now)

    items = server.reviews()["items"]

    assert [(item["task_id"], item["pending"]) for item in items] == [("ok", False)]


def test_review_decision_retry_requeues_blocked_task(tmp_path):
    """控制台「继续重跑」：款回到队列，重试次数清零，只重跑未通过的图。"""
    server, db = _make(tmp_path)
    _blocked(db)
    server.deps = SimpleNamespace(send_text_fn=lambda text: "ok")

    result = server.review_decision("b1", "retry")

    assert result["ok"] is True
    store = Store(db)
    try:
        assert store.get_task("b1").status == state.QUEUED
        assert any(e.kind == "retry_reset" for e in store.list_events("b1"))
    finally:
        store.close()


def test_review_decision_manual_hands_off(tmp_path):
    """控制台「人工接手」：款转 manual_required，不再自动处理。"""
    server, db = _make(tmp_path)
    _blocked(db)
    server.deps = SimpleNamespace(send_text_fn=lambda text: "ok")

    server.review_decision("b1", "manual")

    store = Store(db)
    try:
        assert store.get_task("b1").status == state.MANUAL_REQUIRED
        assert any(e.kind == "manual" for e in store.list_events("b1"))
    finally:
        store.close()


def test_review_decision_rejects_decided_or_unknown(tmp_path):
    """本轮已有决策或动作未知时拒绝，不留下半截状态。"""
    server, db = _make(tmp_path)
    _blocked(db)
    server.deps = SimpleNamespace(send_text_fn=lambda text: "ok")

    try:
        server.review_decision("b1", "whatever")
    except ValueError:
        pass
    else:
        raise AssertionError("未知动作应被拒绝")

    store = Store(db)
    try:
        store.put_decision("b1", 1, "approve", "someone", time.time(), review_round=1)
    finally:
        store.close()
    try:
        server.review_decision("b1", "retry")
    except ValueError:
        pass
    else:
        raise AssertionError("已决策的轮次应被拒绝")
    store = Store(db)
    try:
        assert store.get_task("b1").status == state.AWAITING_REVIEW
    finally:
        store.close()


def test_review_decision_rejects_task_that_was_never_blocked(tmp_path):
    """没被阻塞过的款（验收通过待确认）不允许「继续重跑」，否则合格的图会被白做一遍。"""
    server, db = _make(tmp_path)
    now = time.time() - time.timezone
    _add(db, "ok", state.AWAITING_REVIEW, now, review_round=1)
    server.deps = SimpleNamespace(send_text_fn=lambda text: "ok")

    for action in ("retry", "manual"):
        try:
            server.review_decision("ok", action)
        except ValueError:
            continue
        raise AssertionError(f"未被阻塞的款不应允许 {action}")

    store = Store(db)
    try:
        assert store.get_task("ok").status == state.AWAITING_REVIEW
        assert store.list_events("ok") == []
    finally:
        store.close()
