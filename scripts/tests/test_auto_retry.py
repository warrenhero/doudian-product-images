"""失败自动重试：有上限、有退避、可熔断，且识别代码类不可重试错误。"""

import json
from datetime import time as TimeOfDay
from types import SimpleNamespace

from pipeline import state
from pipeline.orchestrator import (AUTO_RETRY_DELAYS, AUTO_RETRY_LIMIT, FAIL_PAUSE,
                                   FAIL_PAUSE_AUTO_RESUMES, FAIL_PAUSE_COOLDOWN,
                                   Orchestrator)
from pipeline.select import Selection
from pipeline.store import Store, Task

NIGHT = 21 * 3600  # 窗口 19:00–08:00 内


def _orch(tmp_path, *, auto: bool = True, clock=lambda: NIGHT,
          run_window=(TimeOfDay(19, 0), TimeOfDay(8, 0))):
    store = Store(tmp_path / "db.sqlite")
    store.init()
    (tmp_path / "staging").mkdir(exist_ok=True)
    texts: list[str] = []
    cfg = SimpleNamespace(
        run_window=run_window,
        staging_root=tmp_path / "staging",
        service=SimpleNamespace(auto_enabled=auto, run_window=run_window),
    )
    deps = SimpleNamespace(send_text_fn=texts.append)
    return Orchestrator(cfg, store, deps, rules_fp="x", clock=clock), store, texts


def _task(store, tid: str, *, status: str = state.QUEUED, at: float = NIGHT,
          version: int = 1) -> None:
    store.upsert_task(Task(tid, tid, f"dir-{tid}", status, version, "fp", at))


def test_auto_retry_requeues_failed_task_after_backoff(tmp_path):
    """自动处理开启时，临时异常失败后退避重试，并续跑已完成的图。"""
    orch, store, texts = _orch(tmp_path)
    _task(store, "t1")
    calls: list[float] = []

    def process(tid, now):
        calls.append(now)
        if len(calls) == 1:
            raise RuntimeError("豆包超时")

    orch._process = process
    assert orch.run_cycle(NIGHT) == "t1"
    assert store.get_task("t1").status == state.FAILED
    assert len(texts) == 1 and "自动重试" in texts[0]

    assert orch.run_cycle(NIGHT + AUTO_RETRY_DELAYS[0] - 1) == ""
    assert store.get_task("t1").status == state.FAILED

    t_retry = NIGHT + AUTO_RETRY_DELAYS[0]
    assert orch.run_cycle(t_retry) == "t1"
    assert calls == [NIGHT, t_retry]
    kinds = [e.kind for e in store.list_events("t1")]
    assert kinds.count("auto_retry") == 1
    assert "resume_request" in kinds


def test_auto_retry_stops_after_limit_and_notifies_final_failure(tmp_path):
    """自动重试有上限；最后一次失败才发最终失败通知，之后不再自动重排队。"""
    orch, store, texts = _orch(tmp_path)
    _task(store, "t1")

    def process(tid, now):
        raise RuntimeError("豆包持续失败")

    orch._process = process
    t = NIGHT
    assert orch.run_cycle(t) == "t1"  # 第 1 次失败
    assert len(texts) == 1  # 首次失败提示将自动重试

    for attempt in range(AUTO_RETRY_LIMIT):
        t += AUTO_RETRY_DELAYS[min(attempt, len(AUTO_RETRY_DELAYS) - 1)]
        assert orch.run_cycle(t) == "t1"

    kinds = [e.kind for e in store.list_events("t1")]
    assert kinds.count("auto_retry") == AUTO_RETRY_LIMIT
    assert store.get_task("t1").status == state.FAILED
    # 首次失败一条 + 用尽后的最终失败一条
    assert len(texts) == 2 and "处理失败" in texts[-1]

    assert orch.run_cycle(t + 24 * 3600) == ""
    kinds = [e.kind for e in store.list_events("t1")]
    assert kinds.count("auto_retry") == AUTO_RETRY_LIMIT


def test_non_retryable_programming_error_is_not_auto_retried(tmp_path):
    """NameError 等代码缺陷重试也不会好：直接失败并通知，不自动重试。"""
    orch, store, texts = _orch(tmp_path)
    _task(store, "t1")

    def process(tid, now):
        raise NameError("name 'parse_selection' is not defined")

    orch._process = process
    assert orch.run_cycle(NIGHT) == "t1"
    assert store.get_task("t1").status == state.FAILED
    assert len(texts) == 1 and "NameError" in texts[0]

    assert orch.run_cycle(NIGHT + 24 * 3600) == ""
    kinds = [e.kind for e in store.list_events("t1")]
    assert "auto_retry" not in kinds


def test_existing_failed_task_requeued_when_auto_enabled(tmp_path):
    """开启自动处理后，之前遗留的失败款也自动回到队列重跑。"""
    orch, store, _texts = _orch(tmp_path, auto=True)
    _task(store, "t1", status=state.FAILED, at=NIGHT - 3600)
    store.append_event("t1", "failed", '{"reason": "RuntimeError: boom", "version": 1}',
                       NIGHT - 3600)
    calls = []
    orch._process = lambda tid, now: calls.append(tid)

    assert orch.run_cycle(NIGHT) == "t1"
    assert calls == ["t1"]
    assert store.get_task("t1").status == state.QUEUED
    kinds = [e.kind for e in store.list_events("t1")]
    assert kinds.count("auto_retry") == 1


def test_failed_task_stays_failed_when_auto_disabled(tmp_path):
    """自动处理关闭时保持原行为：失败款不自动重排队，等人工重试。"""
    orch, store, texts = _orch(tmp_path, auto=False)
    _task(store, "t1")
    orch._process = lambda tid, now: (_ for _ in ()).throw(RuntimeError("boom"))

    orch.run_cycle(NIGHT)
    assert store.get_task("t1").status == state.FAILED
    assert len(texts) == 1 and "自动重试" not in texts[0]
    assert orch.run_cycle(NIGHT + 3600) == ""
    assert store.get_task("t1").status == state.FAILED


def test_manual_retry_resets_auto_retry_budget(tmp_path):
    """人工点过重试后，自动重试次数重新计算。"""
    orch, store, _texts = _orch(tmp_path)
    _task(store, "t1", status=state.FAILED)
    store.append_event("t1", "failed", '{"reason": "RuntimeError: boom", "version": 1}',
                       NIGHT - 3600)
    for n in range(AUTO_RETRY_LIMIT):
        store.append_event("t1", "auto_retry", f'{{"version": 1, "attempt": {n + 1}}}',
                           NIGHT - 3000)
    assert orch.run_cycle(NIGHT) == ""  # 自动额度已用尽

    orch.requeue("t1", NIGHT)
    _task(store, "t1", status=state.FAILED, at=NIGHT)
    store.append_event("t1", "failed", '{"reason": "RuntimeError: boom", "version": 1}',
                       NIGHT)
    calls = []
    orch._process = lambda tid, now: calls.append(tid)
    assert orch.run_cycle(NIGHT + AUTO_RETRY_DELAYS[0]) == "t1"
    assert calls == ["t1"]


def test_auto_pause_auto_resumes_after_cooldown(tmp_path):
    """自动模式下连续失败触发的队列暂停有冷却时间，到点自动恢复而不是永久粘住。"""
    orch, store, texts = _orch(tmp_path)
    now = NIGHT
    for index in range(FAIL_PAUSE):
        _task(store, f"t{index}", status=state.FAILED, at=now)
        store.append_event(f"t{index}", "failed",
                           '{"reason": "NameError: x", "version": 1}', now)

    assert not orch.run_cycle(now)  # 触发暂停检查
    assert orch._is_paused()
    assert any("自动恢复" in text for text in texts)

    assert orch.run_cycle(now + FAIL_PAUSE_COOLDOWN - 1) == ""
    assert orch._is_paused()

    assert orch.run_cycle(now + FAIL_PAUSE_COOLDOWN) == ""
    assert not orch._is_paused()
    resumed = [e for e in store.list_events("__queue__") if e.kind == "resumed"]
    assert len(resumed) == 1 and '"auto": true' in resumed[0].payload


def test_auto_pause_keeps_sticky_when_auto_disabled(tmp_path):
    """自动处理关闭时仍沿用原逻辑：暂停后必须人工恢复。"""
    orch, store, _texts = _orch(tmp_path, auto=False)
    now = NIGHT
    for index in range(FAIL_PAUSE):
        _task(store, f"t{index}", status=state.FAILED, at=now)
        store.append_event(f"t{index}", "failed",
                           '{"reason": "RuntimeError: x", "version": 1}', now)

    orch.run_cycle(now)
    assert orch._is_paused()
    assert orch.run_cycle(now + FAIL_PAUSE_COOLDOWN * 2) == ""
    assert orch._is_paused()


def test_auto_resume_limit_per_day_and_recovers_next_day(tmp_path):
    """同一天自动恢复次数有限；跨到次日会重新允许自动恢复，不会永久卡死。"""
    orch, store, _texts = _orch(tmp_path)
    base = NIGHT
    for index in range(FAIL_PAUSE_AUTO_RESUMES):
        at = base + index * (FAIL_PAUSE_COOLDOWN + 1)
        store.append_event("__queue__", "paused", '{"auto": true, "resume_at": 0}',
                           at)
        assert orch._maybe_auto_resume(at + 1)
    at = base + FAIL_PAUSE_AUTO_RESUMES * (FAIL_PAUSE_COOLDOWN + 1)
    store.append_event("__queue__", "paused", '{"auto": true, "resume_at": 0}', at)
    assert not orch._maybe_auto_resume(at + 1)
    assert orch._is_paused()

    next_day = (base // 86400 + 1) * 86400 + 100
    assert orch._maybe_auto_resume(next_day)
    assert not orch._is_paused()


def test_blocked_image_retry_appends_immediate_marker(tmp_path):
    """待处理款「继续重跑」也要带立即执行标记，窗口外点击才能马上跑。"""
    orch, store, _texts = _orch(tmp_path)
    now = NIGHT
    _task(store, "t1", status=state.AWAITING_REVIEW, at=now)
    store.append_event("t1", "blocked", '{"version": 1, "issues": []}', now)
    store.append_event("t1", "review_link",
                       '{"version": 1, "round": 1, "token": "tok"}', now)
    from pipeline.callbacks import CardAction
    orch._pending_task = lambda action: store.get_task("t1")
    action = CardAction("t1", 1, "retry", "console", now, None, 1)
    orch._on_retry(action)

    kinds = [e.kind for e in store.list_events("t1")]
    assert store.get_task("t1").status == state.QUEUED
    assert "retry_reset" in kinds and "run_now" in kinds


def test_retry_scope_only_reruns_failed_images(tmp_path):
    """验收失败后的继续重跑只挑未通过的原图，不重做整款。"""
    orch, store, _texts = _orch(tmp_path)
    now = NIGHT
    _task(store, "t1", status=state.QUEUED, at=now)
    store.append_event("t1", "blocked", (
        '{"version": 1, "issues": [{"file": "detail-1.jpg", "reason": "构图"}]}'
    ), now)
    selection = Selection("main.jpg", ["detail-1.jpg", "detail-2.jpg"],
                          category="shirt")
    names, feedback = orch._rerun_scope("t1", 1, selection)
    assert names == ["detail-1.jpg"]
    assert "构图" in feedback


def test_rerun_scope_normalizes_3x4_visual_failure_name(tmp_path):
    """3:4 视觉自检失败带 (3:4) 后缀，局部重跑仍应回到对应原图。"""
    orch, store, _texts = _orch(tmp_path)
    now = NIGHT
    _task(store, "t1", status=state.QUEUED, at=now)
    store.append_event("t1", "blocked", json.dumps({
        "version": 1, "issues": [
            {"file": "detail-1.jpg（3:4）", "reason": "视觉自检：颜色与 1:1 不统一"},
        ]}, ensure_ascii=False), now)
    selection = Selection("main.jpg", ["detail-1.jpg", "detail-2.jpg"],
                          category="shirt")

    names, feedback = orch._rerun_scope("t1", 1, selection)

    assert names == ["detail-1.jpg"]
    assert feedback == "detail-1.jpg（3:4）：视觉自检：颜色与 1:1 不统一"


def test_rerun_scope_drops_legacy_pixel_mismatch_feedback(tmp_path):
    """旧版像素数精确校验与双画幅配对失败原因不能回灌给 Seedream，避免模型反复重跑。"""
    orch, store, _texts = _orch(tmp_path)
    now = NIGHT
    _task(store, "t1", status=state.QUEUED, at=now)
    legacy_pixel = ("细节图生成失败：细节图 1:1 成品比例/像素不符：1536×1536"
                    "（比例 1.000，要求 1200×1200，比例 1.000）")
    legacy_pair = ("细节图生成失败：Seedream 未同时产出 1:1 与 3:4 两张细节图成品"
                   "（缺少 1:1、3:4，收到：参考图_1x1.jpg(1536×1536)、"
                   "参考图_3x4.jpg(1330×1773)）")
    store.append_event("t1", "blocked", json.dumps({
        "version": 1, "issues": [
            {"file": "detail-1.jpg", "reason": legacy_pixel},
            {"file": "detail-2.jpg", "reason": legacy_pair},
            {"file": "detail-3.jpg", "reason": "颜色偏黄"},
        ]}, ensure_ascii=False), now)
    selection = Selection("main.jpg", ["detail-1.jpg", "detail-2.jpg", "detail-3.jpg"],
                          category="shirt")

    names, feedback = orch._rerun_scope("t1", 1, selection)

    assert names == ["detail-1.jpg", "detail-2.jpg", "detail-3.jpg"]
    assert feedback == "detail-3.jpg：颜色偏黄"

    store.append_event("t1", "blocked", json.dumps({
        "version": 1, "issues": [{"file": "detail-1.jpg", "reason": legacy_pixel}],
    }, ensure_ascii=False), now + 1)
    names, feedback = orch._rerun_scope("t1", 1, selection)

    assert names == ["detail-1.jpg"]
    assert feedback is None


def test_start_task_clears_paused_queue_for_explicit_user_action(tmp_path):
    """连续失败暂停后，控制台点「继续处理/重新处理/立即处理」要自动恢复队列并能立即执行。"""
    orch, store, texts = _orch(tmp_path, auto=False)
    now = NIGHT
    store.append_event("__queue__", "paused", "{}", now)
    _task(store, "t1", status=state.QUEUED, at=now)
    assert orch._is_paused()

    orch.start_task("t1", now + 1)

    assert not orch._is_paused()
    task = store.get_task("t1")
    assert orch._immediate_requested(task)
    called: list[str] = []
    orch._process = lambda tid, _now: called.append(tid)
    assert orch.run_cycle(now + 2) == "t1"
    assert called == ["t1"]
    assert any("队列已恢复" in text for text in texts)
