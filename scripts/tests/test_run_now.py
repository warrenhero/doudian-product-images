import time
from datetime import time as TimeOfDay
from types import SimpleNamespace

from pipeline.orchestrator import Orchestrator
from pipeline.store import Store, Task


def _orch(tmp_path, window=(TimeOfDay(20, 0), TimeOfDay(8, 0))):
    store = Store(tmp_path / "db.sqlite")
    store.init()
    cfg = SimpleNamespace(run_window=window, staging_root=tmp_path / "staging")
    return Orchestrator(cfg, store, deps=None, rules_fp="x"), store


def test_run_now_event_is_consumed_once(tmp_path):
    orch, store = _orch(tmp_path)
    store.upsert_task(Task("t1", "p", "dir", "queued", 1, "fp", 0.0))
    assert not orch._immediate_requested(store.get_task("t1"))

    store.append_event("t1", "run_now", "{}", 1.0)
    assert orch._immediate_requested(store.get_task("t1"))

    store.append_event("t1", "run_now_consumed", "{}", 2.0)
    assert not orch._immediate_requested(store.get_task("t1"))


def test_run_cycle_prioritizes_requested_task_outside_window(tmp_path):
    orch, store = _orch(tmp_path)
    now = 12 * 3600  # 窗口 20:00–08:00 之外
    store.upsert_task(Task("a_first", "p1", "d1", "queued", 1, "fp", now))
    store.upsert_task(Task("b_second", "p2", "d2", "queued", 1, "fp", now))
    store.append_event("b_second", "run_now", "{}", now)

    picked = []
    orch._process = lambda tid, ts: picked.append(tid)
    assert orch.run_cycle(now) == "b_second"
    assert picked == ["b_second"]


def test_run_cycle_does_nothing_outside_window_without_request(tmp_path):
    orch, store = _orch(tmp_path)
    now = 12 * 3600
    store.upsert_task(Task("a_first", "p1", "d1", "queued", 1, "fp", now))
    assert orch.run_cycle(now) == ""


def test_queued_task_processed_inside_window(tmp_path):
    orch, store = _orch(tmp_path)
    now = 21 * 3600  # 窗口内
    store.upsert_task(Task("a_first", "p1", "d1", "queued", 1, "fp", now))
    picked = []
    orch._process = lambda tid, ts: picked.append(tid)
    assert orch.run_cycle(now) == "a_first"
    assert picked == ["a_first"]


def test_service_run_window_overrides_legacy_window(tmp_path):
    """控制台保存的是 service.run_window，编排器必须按它判断执行窗口。"""
    store = Store(tmp_path / "db.sqlite")
    store.init()
    cfg = SimpleNamespace(
        run_window=(TimeOfDay(9, 0), TimeOfDay(17, 0)),
        service=SimpleNamespace(auto_enabled=True,
                                run_window=(TimeOfDay(19, 0), TimeOfDay(8, 0))),
        staging_root=tmp_path / "staging",
    )
    orch = Orchestrator(cfg, store, deps=None, rules_fp="x")
    now = 21 * 3600  # 只在 service.run_window 内
    store.upsert_task(Task("a_first", "p1", "d1", "queued", 1, "fp", now))
    picked = []
    orch._process = lambda tid, ts: picked.append(tid)

    assert orch.run_cycle(now) == "a_first"
    assert picked == ["a_first"]


def test_resume_request_is_consumed_once(tmp_path):
    orch, store = _orch(tmp_path)
    store.upsert_task(Task("t1", "p", "dir", "queued", 1, "fp", 0.0))
    assert not orch._resume_pending(store.get_task("t1"))

    store.append_event("t1", "resume_request", '{"version": 1}', 1.0)
    assert orch._resume_pending(store.get_task("t1"))

    store.append_event("t1", "resume_consumed", '{"version": 1}', 2.0)
    assert not orch._resume_pending(store.get_task("t1"))


def test_recovered_running_task_requests_resume(tmp_path):
    orch, store = _orch(tmp_path)
    store.upsert_task(Task("t1", "p", "dir", "refining", 1, "fp", 0.0))
    orch.recover(1.0)
    task = store.get_task("t1")
    assert task.status == "queued"
    assert orch._resume_pending(task)
    # 别的版本的中断恢复不影响本版本
    store.append_event("t1", "recovered", '{"from": "refining", "version": 0, "resume": true}', 2.0)
    assert orch._resume_pending(task)


def test_fresh_request_is_consumed_once(tmp_path):
    orch, store = _orch(tmp_path)
    store.upsert_task(Task("t1", "p", "dir", "queued", 1, "fp", 0.0))
    assert not orch._fresh_pending(store.get_task("t1"))

    store.append_event("t1", "fresh_request", '{"version": 1}', 1.0)
    assert orch._fresh_pending(store.get_task("t1"))

    store.append_event("t1", "fresh_consumed", '{"version": 1}', 2.0)
    assert not orch._fresh_pending(store.get_task("t1"))
