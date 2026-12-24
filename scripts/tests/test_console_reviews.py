"""控制台逐图审核列表：默认列最近 24 小时的款，也能按日期翻历史批次。"""

import json
import time
from datetime import datetime
from types import SimpleNamespace

from pipeline import state
from pipeline.console_server import ConsoleServer
from urllib.parse import quote, unquote

from pipeline.review_dashboard import resolve_review_target, resolve_token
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


def _add_archived(db, tmp_path, task_id: str, *, updated_at: float,
                  review_round: int = 1, decision: str | None = None,
                  decided_at: float | None = None) -> None:
    from PIL import Image

    product = tmp_path / task_id
    finals = product / "03_成图" / "主图"
    finals.mkdir(parents=True)
    Image.new("RGB", (8, 8), "white").save(finals / "01_主图.png")
    (product / ".status").write_text("archived", encoding="utf-8")
    store = Store(db)
    try:
        store.upsert_task(Task(task_id, task_id, str(product), state.ARCHIVED, 1,
                               "fp", updated_at, review_round=review_round))
        if decision is not None:
            store.put_decision(task_id, 1, decision, "dashboard",
                               decided_at if decided_at is not None else time.time(),
                               review_round=review_round)
    finally:
        store.close()


def test_reviewed_archived_task_appears_in_history_and_is_reviewable_again(tmp_path):
    """已审核完成的款不再从面板消失：进入审核历史，并支持再次审核。"""
    server, db = _make(tmp_path)
    server.clock = lambda: _at(2026, 12, 12, 12)
    _add_archived(
        db, tmp_path, "done",
        updated_at=_at(2026, 12, 9, 9),  # 成品归档较早，但审核发生在今天
        decision="approve_selected",
        decided_at=datetime(2026, 12, 12, 10).timestamp(),
    )

    data = server.reviews()

    assert data["items"] == []
    assert [item["task_id"] for item in data["history"]] == ["done"]
    item = data["history"][0]
    assert item["product"] == "done"
    assert item["decision_label"] == "已通过"
    assert item["round"] == 1
    assert item["url"] == "/r/done?round=1"
    assert data["days"] == [{"date": "2026-12-12", "count": 1}]

    again = server.review_again("done")

    assert again["round"] == 2
    assert again["url"] == "/r/done"
    store = Store(db)
    try:
        task = store.get_task("done")
        assert task.review_round == 2
        assert store.get_decision("done", 1, review_round=2) is None
        ident = unquote(again["url"].rsplit("/r/", 1)[1])
        resolved, payload, error = resolve_review_target(store, ident)
    finally:
        store.close()
    assert error == ""
    assert resolved is not None and resolved.task_id == "done"
    assert payload["round"] == 2

    # 重复点击「再次审核」应复用已开启的新轮次，不无限累加轮次
    repeat = server.review_again("done")
    assert repeat["round"] == 2 and repeat["url"] == again["url"]


def test_archived_task_without_decision_stays_pending_not_history(tmp_path):
    server, db = _make(tmp_path)
    now = time.time() - time.timezone
    _add_archived(db, tmp_path, "todo", updated_at=now, decision=None)

    data = server.reviews()

    assert [item["task_id"] for item in data["items"]] == ["todo"]
    assert data["history"] == []


def test_review_again_requires_archived_completed_task(tmp_path):
    server, db = _make(tmp_path)
    now = time.time() - time.timezone
    _add(db, "pending", state.AWAITING_REVIEW, now)

    try:
        server.review_again("pending")
    except ValueError:
        pass
    else:
        raise AssertionError("未完成的款不应进入再次审核")


def test_console_js_renders_review_history_with_again_action():
    """审核面板前端：渲染审核历史分组，并提供查看/再次审核入口。"""
    from pathlib import Path

    js = (Path(__file__).resolve().parents[1] / "pipeline" / "static" /
          "console.js").read_text(encoding="utf-8")
    assert "renderReviewHistory" in js
    assert "审核历史" in js
    assert "rv-again" in js
    assert "/review-again" in js


def test_reject_submission_stays_in_history_while_task_is_requeued(tmp_path):
    """提交打回后任务转排队/重做，审核记录仍保留在历史里（返回列表不再消失）。"""
    server, db = _make(tmp_path)
    server.clock = lambda: _at(2026, 12, 12, 12)
    _add(db, "requeued", state.QUEUED, _at(2026, 12, 12, 11), review_round=3)
    store = Store(db)
    try:
        store.put_decision("requeued", 1, "reject_items", "dashboard",
                           datetime(2026, 12, 12, 10).timestamp(), review_round=3)
    finally:
        store.close()

    data = server.reviews()

    assert data["items"] == []
    assert [item["task_id"] for item in data["history"]] == ["requeued"]
    item = data["history"][0]
    assert item["decision_label"] == "已打回"
    assert item["status_label"] == "排队中"
    assert item["round"] == 3
    assert item["can_reopen"] is False
    assert item["url"] == "/r/requeued?round=3"
    assert "token" not in item["url"]
    assert data["days"] == [{"date": "2026-12-12", "count": 1}]


def test_history_keeps_old_round_while_new_round_is_pending(tmp_path):
    """打回重做后进入下一轮审核：旧轮次记录仍在历史中，新轮次出现在待审核。"""
    server, db = _make(tmp_path)
    server.clock = lambda: _at(2026, 12, 12, 12)
    _add(db, "redo", state.AWAITING_REVIEW, _at(2026, 12, 12, 11), review_round=4)
    store = Store(db)
    try:
        store.put_decision("redo", 1, "reject_items", "dashboard",
                           datetime(2026, 12, 12, 10).timestamp(), review_round=3)
    finally:
        store.close()

    data = server.reviews()

    assert [item["task_id"] for item in data["items"]] == ["redo"]
    history = data["history"]
    assert [(item["task_id"], item["round"], item["can_reopen"]) for item in history] == [
        ("redo", 3, False)]
    # 同一款在日期下拉中只按款计数一次
    assert data["days"] == [{"date": "2026-12-12", "count": 1}]


def test_console_js_keeps_iframe_panel_and_history_status_consistent():
    """提交后在 iframe 打开状态刷新列表，不能把空状态同时露在 iframe 上方。"""
    from pathlib import Path

    js = (Path(__file__).resolve().parents[1] / "pipeline" / "static" /
          "console.js").read_text(encoding="utf-8")
    assert "const frameOpen = !document.getElementById(\"review-frame-wrap\").hidden;" in js
    assert "list.hidden = frameOpen;" in js
    assert "empty.hidden = frameOpen || items.length + history.length > 0;" in js
    assert "it.can_reopen" in js


def test_fixed_review_url_uses_product_name_and_current_round(tmp_path):
    """审核页固定地址 /r/<款名> 不带 token：默认打开当前轮次，可查历史轮次。"""
    from dataclasses import asdict

    from pipeline.select import Selection

    server, db = _make(tmp_path)
    server.cfg.variants = ["iron"]
    now = time.time() - time.timezone
    tid = "商品素材库_拉达双面穿羽绒外套"
    product = "拉达双面穿羽绒外套"
    store = Store(db)
    try:
        store.upsert_task(Task(tid, product, "dir", state.AWAITING_REVIEW, 1, "fp", now,
                               review_round=2))
        store.put_selection(
            "selected", tid, 1,
            asdict(Selection("a.png", [], category="top", material="cotton")), now)
    finally:
        store.close()

    items = server.reviews()["items"]
    assert items[0]["url"] == f"/r/{quote(product, safe='')}"
    assert "token" not in items[0]["url"]

    body, error = server.review_page(product)
    assert error == "" and body is not None

    manifest, error = server.review_manifest(product)
    assert error == "" and manifest["round"] == 2 and manifest["product"] == product

    old, error = server.review_manifest(product, round_no=1)
    assert error == "" and old["round"] == 1 and old["can_submit"] is False


def test_resolve_review_target_accepts_legacy_token(tmp_path):
    """旧版已发出的 /r/<一次性token> 链接仍然能解析到对应任务。"""
    _server, db = _make(tmp_path)
    store = Store(db)
    try:
        store.upsert_task(Task("t1", "p1", "dir", state.AWAITING_REVIEW, 1, "fp", 0.0,
                               review_round=1))
        store.append_event("t1", "review_link", json.dumps({
            "version": 1, "round": 1, "token": "old-token",
            "expires_at": time.time() + 3600}), 0.0)
        task, payload, error = resolve_review_target(store, "old-token")
    finally:
        store.close()
    assert error == "" and task.task_id == "t1" and payload["round"] == 1
