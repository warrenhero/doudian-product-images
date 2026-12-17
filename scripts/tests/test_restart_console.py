"""重启脚本：通过控制台 HTTP 接口优雅停执行器 → 关闭旧控制台 → 拉起新进程。"""

import restart_console as rc


def test_wait_until_returns_true_when_predicate_matches():
    assert rc._wait_until(lambda: True, timeout=0.1, interval=0.01) is True


def test_wait_until_returns_false_on_timeout():
    assert rc._wait_until(lambda: False, timeout=0.05, interval=0.01) is False


def test_wait_until_swallows_transient_exceptions():
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("暂时连不上")
        return True

    assert rc._wait_until(flaky, timeout=0.5, interval=0.01) is True


def test_stop_executor_returns_early_when_not_running(monkeypatch):
    monkeypatch.setattr(rc, "_service_status", lambda cfg: {"running": False})

    assert rc._stop_executor(object(), 1.0) == (False, False)


def test_stop_executor_requests_stop_and_waits(monkeypatch):
    status = {"running": True}
    calls = []
    monkeypatch.setattr(rc, "_service_status", lambda cfg: dict(status))

    def fake_api(cfg, path, body=None, timeout=10.0):
        calls.append((path, body))
        if path == "/api/service/stop":
            status["running"] = False
        return {"ok": True}

    monkeypatch.setattr(rc, "_api", fake_api)

    assert rc._stop_executor(object(), 1.0) == (False, True)
    assert calls and calls[0][0] == "/api/service/stop"


def test_stop_executor_times_out_when_task_still_running(monkeypatch):
    monkeypatch.setattr(rc, "_service_status", lambda cfg: {"running": True})
    monkeypatch.setattr(rc, "_api", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(rc, "_wait_until", lambda *a, **k: False)

    assert rc._stop_executor(object(), 0.01) == (True, True)
