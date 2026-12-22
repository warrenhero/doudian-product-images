"""托盘退出与打开行为：退出控制台后尽快消失；控制台不在时点击托盘能拉起。"""

from __future__ import annotations

import threading
from types import SimpleNamespace

from pipeline import console_launcher, tray


class _FakeIcon:
    def __init__(self):
        self.stops = 0

    def stop(self):
        self.stops += 1


def _cfg(tmp_path):
    return SimpleNamespace(
        staging_root=tmp_path / "staging", state_root=tmp_path / "state",
        console=SimpleNamespace(host="127.0.0.1", token="", token_required=False),
        review=SimpleNamespace(base_url="", tunnel_enabled=False),
    )


def test_watch_console_exits_even_if_never_saw_console_up(monkeypatch):
    """托盘刚起就要退出控制台（首个探活前失联）时也必须退出，不能留僵尸图标。"""
    icon = _FakeIcon()
    stop_event = threading.Event()
    monkeypatch.setattr(tray, "_console_up", lambda cfg: False)

    tray._watch_console(icon, stop_event, object(), interval=0.001, down_limit=2)

    assert stop_event.is_set() and icon.stops == 1


def test_watch_console_requires_consecutive_failures(monkeypatch):
    icon = _FakeIcon()
    stop_event = threading.Event()
    sequence = iter([False, True, False, False])
    monkeypatch.setattr(tray, "_console_up", lambda cfg: next(sequence))

    tray._watch_console(icon, stop_event, object(), interval=0.001, down_limit=2)

    assert icon.stops == 1 and stop_event.is_set()
    assert list(sequence) == [], "前一次失败遇到恢复后计数应清零，再连续失败两次才退出"


def test_stop_tray_when_console_down_polls_quickly(monkeypatch):
    icon = _FakeIcon()
    stop_event = threading.Event()
    sequence = iter([True, True, False])
    monkeypatch.setattr(tray, "_console_up", lambda cfg: next(sequence))
    sleeps: list[float] = []

    ok = tray._stop_tray_when_console_down(
        icon, stop_event, object(), sleep=sleeps.append, clock=lambda: 0.0)

    assert ok is True and stop_event.is_set() and icon.stops == 1
    assert sleeps == [tray.STOP_POLL_INTERVAL, tray.STOP_POLL_INTERVAL]


def test_stop_tray_when_console_down_times_out(monkeypatch):
    icon = _FakeIcon()
    stop_event = threading.Event()
    monkeypatch.setattr(tray, "_console_up", lambda cfg: True)
    now = {"t": 0.0}

    def sleep(seconds):
        now["t"] += seconds

    ok = tray._stop_tray_when_console_down(
        icon, stop_event, object(), timeout=1.0, sleep=sleep,
        clock=lambda: now["t"])

    assert ok is False and not stop_event.is_set() and icon.stops == 0


def test_open_console_restarts_when_not_running(monkeypatch, tmp_path):
    cfg = _cfg(tmp_path)
    icon = _FakeIcon()
    state = {"up": False}
    events: list[str] = []

    def fake_ensure(c, config_path, python=None):
        events.append("ensure")
        state["up"] = True
        return "http://127.0.0.1:8765/?token=T", "started"

    monkeypatch.setattr(tray, "_console_up", lambda c: state["up"])
    monkeypatch.setattr(console_launcher, "ensure", fake_ensure)
    monkeypatch.setattr(console_launcher, "local_url",
                        lambda c: "http://127.0.0.1:8765/?token=T")
    monkeypatch.setattr(console_launcher, "open_page",
                        lambda url, marker, cooldown=600: events.append(("open", url)) or True)

    tray._open_console(icon, cfg, tmp_path / "config.yaml",
                       tmp_path / "marker", threading.Event(),
                       lambda i, text: events.append(("notify", text)))

    assert events[0] == "ensure"
    assert ("open", "http://127.0.0.1:8765/?token=T") in events


def test_open_console_skips_start_when_stopping(monkeypatch, tmp_path):
    cfg = _cfg(tmp_path)
    icon = _FakeIcon()
    stopping = threading.Event()
    stopping.set()
    events: list[str] = []

    def boom(*args, **kwargs):
        raise AssertionError("正在退出时不应重新拉起控制台或打开页面")

    monkeypatch.setattr(console_launcher, "ensure", boom)
    monkeypatch.setattr(console_launcher, "open_page", boom)
    monkeypatch.setattr(tray, "_console_up", lambda c: False)

    tray._open_console(icon, cfg, tmp_path / "config.yaml",
                       tmp_path / "marker", stopping,
                       lambda i, text: events.append(text))

    assert events and "退出" in events[0]


def test_run_app_logs_when_pystray_missing(monkeypatch, tmp_path):
    """托盘依赖缺失时不能静默无图标，要在状态目录留下可排查日志。"""
    import sys

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(tray, "IS_WIN", True)
    monkeypatch.setattr(tray, "acquire_single_instance", lambda: True)
    monkeypatch.setitem(sys.modules, "pystray", None)

    assert tray.run_app(cfg, tmp_path / "config.yaml") == 0
    log = (tmp_path / "state" / "tray.log").read_text(encoding="utf-8")
    assert "pystray" in log


def test_ensure_running_logs_spawn_failure(monkeypatch, tmp_path):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(tray, "IS_WIN", True)
    monkeypatch.setattr(tray, "is_running", lambda: False)

    def boom(*args, **kwargs):
        raise OSError("找不到解释器")

    monkeypatch.setattr(tray.subprocess, "Popen", boom)

    assert tray.ensure_running(cfg, tmp_path / "config.yaml") is False
    log = (tmp_path / "state" / "tray.log").read_text(encoding="utf-8")
    assert "找不到解释器" in log
