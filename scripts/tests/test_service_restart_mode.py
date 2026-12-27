from datetime import time as clock_time
from types import SimpleNamespace

import pytest

from pipeline.service_manager import ServiceManager


def _manager(tmp_path, *, auto_enabled: bool) -> ServiceManager:
    cfg = SimpleNamespace(
        staging_root=tmp_path,
        service=SimpleNamespace(auto_enabled=auto_enabled,
                                run_window=(clock_time(0, 0), clock_time(23, 59)),
                                scan_seconds=5),
    )
    (tmp_path / "config.yaml").write_text("{}", encoding="utf-8")
    return ServiceManager(cfg, tmp_path / "config.yaml", python="python")


def test_restart_while_stopped_keeps_auto_mode(tmp_path, monkeypatch):
    """自动模式下的重启不能被改成永久手动，否则运行窗口外不会自动停。"""
    mgr = _manager(tmp_path, auto_enabled=True)
    monkeypatch.setattr(mgr, "_spawn", lambda: None)

    _status, action = mgr.restart()

    assert action == "started"
    assert mgr._manual_run is False


def test_restart_while_stopped_is_manual_when_auto_disabled(tmp_path, monkeypatch):
    mgr = _manager(tmp_path, auto_enabled=False)
    monkeypatch.setattr(mgr, "_spawn", lambda: None)

    _status, action = mgr.restart()

    assert action == "started"
    assert mgr._manual_run is True


def test_restart_keeps_previous_manual_run(tmp_path, monkeypatch):
    mgr = _manager(tmp_path, auto_enabled=True)
    mgr._manual_run = True
    monkeypatch.setattr(mgr, "_spawn", lambda: None)

    mgr.restart()

    assert mgr._manual_run is True


def test_set_config_enabling_auto_clears_pause(tmp_path):
    """手动停止留下的暂停标记：用户重新打开自动处理时要清掉，否则到点不会启动。"""
    mgr = _manager(tmp_path, auto_enabled=False)
    mgr._paused = True
    cfg = SimpleNamespace(
        staging_root=tmp_path,
        service=SimpleNamespace(auto_enabled=True,
                                run_window=(clock_time(0, 0), clock_time(23, 59)),
                                scan_seconds=5),
    )

    mgr.set_config(cfg)

    assert mgr._paused is False


def test_set_config_keeps_pause_when_auto_already_on(tmp_path):
    mgr = _manager(tmp_path, auto_enabled=True)
    mgr._paused = True
    cfg = SimpleNamespace(
        staging_root=tmp_path,
        service=SimpleNamespace(auto_enabled=True,
                                run_window=(clock_time(0, 0), clock_time(23, 59)),
                                scan_seconds=5),
    )

    mgr.set_config(cfg)

    assert mgr._paused is True


def test_begin_shutdown_requests_stop_and_blocks_executor_actions(tmp_path, monkeypatch):
    mgr = _manager(tmp_path, auto_enabled=True)
    spawned, stopped = [], []
    monkeypatch.setattr(mgr, "_spawn", lambda: spawned.append(True))
    mgr._service = SimpleNamespace(request_stop=lambda: stopped.append(True))

    mgr.begin_shutdown()

    assert mgr._exiting is True
    assert stopped == [True]
    for action in (lambda: mgr.start(), lambda: mgr.restart(), lambda: mgr.run_now()):
        with pytest.raises(RuntimeError, match="退出"):
            action()
    mgr._manual_run = True
    mgr.tick()
    assert spawned == []
    assert mgr.status()["exiting"] is True


def _tick_setup(tmp_path, monkeypatch, status):
    from pipeline import state
    from pipeline.store import Store, Task

    mgr = _manager(tmp_path, auto_enabled=False)
    store = Store(tmp_path / "state.db")
    store.init()
    store.upsert_task(Task("t1", "p1", "d", status, 1, "fp", 0.0))
    return mgr, store


def _running(mgr, monkeypatch):
    monkeypatch.setattr(mgr, "status", lambda: {"running": True, "stopping": False})


def test_tick_keeps_executor_while_retry_has_immediate_request(tmp_path, monkeypatch):
    """立即处理的款验收后转 retrying，run_now 标记已删：调度不能抢着请求停止执行器。"""
    mgr, store = _tick_setup(tmp_path, monkeypatch, "retrying")
    store.append_event("t1", "run_now", '{"version": 1}', 1.0)
    _running(mgr, monkeypatch)
    stopped = []
    monkeypatch.setattr(mgr, "_stop_service", lambda: stopped.append(True))

    mgr.tick()

    assert stopped == []


def test_tick_stops_executor_when_no_immediate_work(tmp_path, monkeypatch):
    mgr, store = _tick_setup(tmp_path, monkeypatch, "retrying")
    _running(mgr, monkeypatch)
    stopped = []
    monkeypatch.setattr(mgr, "_stop_service", lambda: stopped.append(True))

    mgr.tick()

    assert stopped == [True]


def test_run_now_resumes_paused_queue(tmp_path, monkeypatch):
    """/api/service/run-now 等价「立即处理」：手动暂停的队列也要一并恢复。"""
    from pipeline import state
    from pipeline.store import Store, Task

    mgr = _manager(tmp_path, auto_enabled=False)
    store = Store(tmp_path / "state.db")
    store.init()
    store.upsert_task(Task("t1", "p1", "d", state.QUEUED, 1, "fp", 0.0))
    store.append_event("__queue__", "paused", "{}", 1.0)
    store.close()
    monkeypatch.setattr(mgr, "_spawn", lambda: None)

    mgr.run_now()

    store = Store(tmp_path / "state.db")
    try:
        queue = [e.kind for e in store.list_events("__queue__")]
        task = [e.kind for e in store.list_events("t1")]
    finally:
        store.close()
    assert queue[-1] == "resumed"
    assert "run_now" in task
