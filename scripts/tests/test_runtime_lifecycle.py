"""运行方式收口：supervisor 拉起/重启控制台、独立托盘、HTTP 生命周期接口与执行器互斥。"""

from __future__ import annotations

import http.client
import json
import os
import sys
import threading
import time
from types import SimpleNamespace

from pipeline import console_launcher, lifecycle, tray
from pipeline.console_server import ConsoleServer
from pipeline.state_paths import RESUME_FLAG_FILE
from pipeline.store import Store
import supervisor


def _server_cfg(tmp_path):
    return SimpleNamespace(
        watch_root=tmp_path / "watch", input_dir="01_原始资料",
        staging_root=tmp_path / "staging", state_root=tmp_path / "state",
        variants=("iron",),
        console=SimpleNamespace(host="127.0.0.1", token="", token_required=False),
        review=SimpleNamespace(enabled=True, token_hours=72, base_url="", host="127.0.0.1",
                               port=8765, tunnel_enabled=False, tunnel_provider="tunnelmole"),
        feishu=SimpleNamespace(chat_id="", lark_cli="lark-cli", callbacks=False),
        doubao=SimpleNamespace(cli="doubao.cmd"),
        service=SimpleNamespace(auto_enabled=False, run_window=[], scan_seconds=5),
    )


def _start_server(tmp_path):
    cfg = _server_cfg(tmp_path)
    db = tmp_path / "state" / "state.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    store = Store(db)
    try:
        store.init()
    finally:
        store.close()
    server = ConsoleServer(cfg, db, deps=None, host="127.0.0.1", port=0, config_path=None)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    deadline = time.monotonic() + 5
    while server.httpd is None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.httpd is not None
    return server


def _request(port: int, method: str, path: str, body: dict | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    data = json.dumps(body if body is not None else {}).encode("utf-8") if method == "POST" else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    conn.request(method, path, body=data, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    return resp.status, json.loads(raw.decode("utf-8") or "{}")


def _wait(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def test_console_restart_route_sets_flag_and_shuts_down(tmp_path):
    server = _start_server(tmp_path)
    port = server.httpd.server_port
    try:
        code, data = _request(port, "POST", "/api/console/restart")
        assert code == 200 and data["ok"] and data["restarting"] is True
        assert server.restart_requested is True
        assert _wait(lambda: not console_launcher.is_up(f"http://127.0.0.1:{port}"), 5)
    finally:
        server.request_shutdown()


def test_console_stop_route_does_not_request_restart(tmp_path):
    server = _start_server(tmp_path)
    port = server.httpd.server_port
    try:
        code, data = _request(port, "POST", "/api/console/stop")
        assert code == 200 and data["ok"] and data["stopping"] is True
        assert server.restart_requested is False
        assert _wait(lambda: not console_launcher.is_up(f"http://127.0.0.1:{port}"), 5)
    finally:
        server.request_shutdown()


def test_console_info_reports_boot_id_and_supervised(monkeypatch, tmp_path):
    monkeypatch.setenv("PRODUCT_IMAGE_SUPERVISED", "1")
    server = _start_server(tmp_path)
    port = server.httpd.server_port
    try:
        code, data = _request(port, "GET", "/api/console/info")
        assert code == 200
        assert data["boot_id"] == server.boot_id and data["boot_id"]
        assert data["pid"] == os.getpid()
        assert data["supervised"] is True and data["restarting"] is False
    finally:
        server.httpd.shutdown()
        server.httpd.server_close()


def test_begin_exit_waits_for_running_executor_before_shutdown(tmp_path):
    server = ConsoleServer(_server_cfg(tmp_path), tmp_path / "state" / "state.db",
                           deps=None, host="127.0.0.1", port=0, config_path=None)
    events: list[str] = []

    class FakeService:
        def __init__(self):
            self.running = True

        def status(self):
            return {"running": self.running}

        def request_stop(self, **kwargs):
            events.append("stop")
            threading.Timer(0.05, lambda: setattr(self, "running", False)).start()

    server.service = FakeService()
    server.request_shutdown = lambda: events.append("shutdown")
    assert server.begin_exit(restart=True) is True
    assert _wait(lambda: "shutdown" in events, 3)
    assert events == ["stop", "shutdown"]
    assert server.restart_requested is True


def test_restart_marks_running_executor_for_resume_after_reboot(tmp_path):
    """重启前执行器在跑：写恢复标记，新控制台启动后按原来手动运行恢复。"""
    server = ConsoleServer(_server_cfg(tmp_path), tmp_path / "state" / "state.db",
                           deps=None, host="127.0.0.1", port=0, config_path=None)
    events: list[str] = []

    class FakeService:
        def __init__(self):
            self.running = True

        def status(self):
            return {"running": self.running}

        def request_stop(self, **kwargs):
            events.append("stop")
            threading.Timer(0.05, lambda: setattr(self, "running", False)).start()

    server.service = FakeService()
    server.request_shutdown = lambda: events.append("shutdown")
    assert server.begin_exit(restart=True) is True
    assert _wait(lambda: "shutdown" in events, 3)

    flag = tmp_path / "state" / RESUME_FLAG_FILE
    assert flag.exists(), "重启前执行器在跑，应留下恢复标记"

    started: list[bool] = []

    class NextService(FakeService):
        def __init__(self):
            self.running = False

        def start(self, *, manual=True):
            started.append(manual)
            self.running = True

    next_server = ConsoleServer(_server_cfg(tmp_path), tmp_path / "state" / "state.db",
                                deps=None, host="127.0.0.1", port=0, config_path=None)
    next_server.service = NextService()
    next_server._resume_executor_after_restart()
    assert started == [True]
    assert not flag.exists()


def test_stop_clears_pending_resume_flag(tmp_path):
    server = ConsoleServer(_server_cfg(tmp_path), tmp_path / "state" / "state.db",
                           deps=None, host="127.0.0.1", port=0, config_path=None)
    flag = tmp_path / "state" / RESUME_FLAG_FILE
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.write_text("1", encoding="utf-8")
    server.service = SimpleNamespace(status=lambda: {"running": False})
    server.request_shutdown = lambda: None
    server.begin_exit(restart=False)
    assert _wait(lambda: not flag.exists(), 3)


def _fake_cfg(tmp_path):
    return SimpleNamespace(
        staging_root=tmp_path / "staging",
        state_root=tmp_path / "state",
        console=SimpleNamespace(host="0.0.0.0", token="T", token_required=True),
        review=SimpleNamespace(base_url="", tunnel_enabled=False, tunnel_provider="tunnelmole"),
    )


def test_lifecycle_start_when_running_ensures_tray_and_opens_page(monkeypatch, tmp_path):
    cfg = _fake_cfg(tmp_path)
    path = tmp_path / "config.yaml"
    path.write_text("{}", encoding="utf-8")
    opened, trays, spawned = [], [], []
    monkeypatch.setattr(lifecycle, "load_resolved", lambda p: cfg)
    monkeypatch.setattr(console_launcher, "access_url", lambda c: "http://127.0.0.1:8765/?token=T")
    monkeypatch.setattr(console_launcher, "probe_urls", lambda c: ["http://127.0.0.1:8765"])
    monkeypatch.setattr(console_launcher, "is_up", lambda url, timeout=1.0: True)
    monkeypatch.setattr(console_launcher, "open_page",
                        lambda url, marker, cooldown=600: opened.append(url) or True)
    monkeypatch.setattr(console_launcher, "spawn_supervisor",
                        lambda p, python=None: spawned.append(p) or True)
    monkeypatch.setattr(tray, "ensure_running",
                        lambda c, p, python=None: trays.append(p) or True)

    code, _url = lifecycle.start(path)

    assert code == 0 and opened and trays and not spawned


def test_lifecycle_start_spawns_supervisor_and_waits_for_health(monkeypatch, tmp_path):
    cfg = _fake_cfg(tmp_path)
    path = tmp_path / "config.yaml"
    path.write_text("{}", encoding="utf-8")
    state = {"up": False}
    opened, trays, spawned = [], [], []
    monkeypatch.setattr(lifecycle, "load_resolved", lambda p: cfg)
    monkeypatch.setattr(lifecycle, "START_TIMEOUT", 1.0)
    monkeypatch.setattr(console_launcher, "access_url", lambda c: "http://127.0.0.1:8765/?token=T")
    monkeypatch.setattr(console_launcher, "probe_urls", lambda c: ["http://127.0.0.1:8765"])
    monkeypatch.setattr(console_launcher, "is_up", lambda url, timeout=1.0: state["up"])
    monkeypatch.setattr(console_launcher, "open_page",
                        lambda url, marker, cooldown=600: opened.append(url) or True)

    def fake_spawn(p, python=None):
        spawned.append(p)
        state["up"] = True
        return True

    monkeypatch.setattr(console_launcher, "spawn_supervisor", fake_spawn)
    monkeypatch.setattr(tray, "ensure_running",
                        lambda c, p, python=None: trays.append(p) or True)

    code, _url = lifecycle.start(path)

    assert code == 0 and len(spawned) == 1 and opened and trays


def test_lifecycle_restart_posts_and_waits_for_new_boot_id(monkeypatch, tmp_path):
    cfg = _fake_cfg(tmp_path)
    path = tmp_path / "config.yaml"
    path.write_text("{}", encoding="utf-8")
    state = {"boot": "old", "restarted": False}
    posts = []

    def fake_post(c, route, body=None, **kw):
        posts.append(route)
        if route == "/api/console/restart":
            state["restarted"] = True
        return {"ok": True}

    def fake_get(c, route, **kw):
        if state["restarted"]:
            # 模拟旧进程退出、supervisor 拉起新进程（boot_id 变化）
            if fake_get.calls == 2:
                state["boot"] = "new"
            fake_get.calls += 1
        return {"boot_id": state["boot"], "supervised": True, "exiting": not state["restarted"]}

    fake_get.calls = 0
    monkeypatch.setattr(lifecycle, "load_resolved", lambda p: cfg)
    monkeypatch.setattr(console_launcher, "probe_urls", lambda c: ["http://127.0.0.1:8765"])
    monkeypatch.setattr(console_launcher, "is_up", lambda url, timeout=1.0: True)
    monkeypatch.setattr(console_launcher, "api_get", fake_get)
    monkeypatch.setattr(console_launcher, "api_post", fake_post)

    code = lifecycle.restart(path, wait=2.0)

    assert code == 0
    assert posts == ["/api/console/restart"]
    assert state["boot"] == "new"


def _fake_proc(codes):
    class Proc:
        def __init__(self):
            self.codes = list(codes)

        def poll(self):
            return self.codes.pop(0) if self.codes else None

    return Proc()


def _supervisor_cfg(tmp_path, *, tunnel_enabled=False, base_url=""):
    return SimpleNamespace(
        staging_root=tmp_path / "staging", state_root=tmp_path / "state",
        review=SimpleNamespace(tunnel_enabled=tunnel_enabled, base_url=base_url,
                               tunnel_provider="tunnelmole"),
        console=SimpleNamespace(host="127.0.0.1", token="", token_required=False),
    )


def test_supervisor_restarts_console_on_42_and_keeps_tunnel(tmp_path):
    cfg = _supervisor_cfg(tmp_path, tunnel_enabled=True)
    procs = [_fake_proc([None, 42]), _fake_proc([None, 0])]
    spawns, tray_calls, tunnel_calls = [], [], []
    tunnel = SimpleNamespace(running=False)

    def make_tunnel(c, p):
        def status():
            return {"running": tunnel.running}

        def start():
            tunnel.running = True
            tunnel_calls.append("start")

        def stop():
            tunnel.running = False
            tunnel_calls.append("stop")

        return SimpleNamespace(status=status, start=start, stop=stop)

    code = supervisor.run(
        tmp_path / "config.yaml",
        spawn_console=lambda python, path: spawns.append(path) or procs.pop(0),
        ensure_tray=lambda c, p: tray_calls.append(p),
        make_tunnel=make_tunnel,
        load_config=lambda p: cfg,
        sleep=lambda seconds: None,
        console_up=lambda c: True,
    )

    assert code == 0
    assert len(spawns) == 2, "退出码 42 应重新拉起控制台，退出码 0 结束"
    assert len(tray_calls) == 2
    assert tunnel_calls == ["start", "stop"], "控制台重启时隧道保持运行，supervisor 退出时才停止"


def test_supervisor_stops_tunnel_when_fixed_domain_configured(tmp_path):
    cfg = _supervisor_cfg(tmp_path, tunnel_enabled=True, base_url="https://images.example.com")
    tunnel_calls = []
    tunnel = SimpleNamespace(running=True)

    def make_tunnel(c, p):
        return SimpleNamespace(
            status=lambda: {"running": tunnel.running},
            start=lambda: tunnel_calls.append("start"),
            stop=lambda: (tunnel_calls.append("stop"), setattr(tunnel, "running", False)),
        )

    code = supervisor.run(
        tmp_path / "config.yaml",
        spawn_console=lambda python, path: _fake_proc([0]),
        ensure_tray=lambda c, p: None,
        make_tunnel=make_tunnel,
        load_config=lambda p: cfg,
        sleep=lambda seconds: None,
    )

    assert code == 0
    assert tunnel_calls == ["stop"], "配了固定域名就不该再跑临时隧道"


def test_tray_ensure_running_spawns_standalone_app(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(tray, "is_running", lambda: False)
    monkeypatch.setattr(tray.subprocess, "Popen",
                        lambda cmd, **kw: calls.append((cmd, kw)))

    ok = tray.ensure_running(_fake_cfg(tmp_path), tmp_path / "config.yaml",
                             python=sys.executable)

    assert ok is True and calls
    cmd, kwargs = calls[0]
    assert any("tray_app.py" in str(part) for part in cmd)
    assert kwargs.get("stdin") is not None


def test_tray_ensure_running_skips_when_already_present(monkeypatch, tmp_path):
    monkeypatch.setattr(tray, "is_running", lambda: True)

    def boom(*args, **kwargs):
        raise AssertionError("托盘已在运行，不应重复拉起")

    monkeypatch.setattr(tray.subprocess, "Popen", boom)

    assert tray.ensure_running(_fake_cfg(tmp_path), tmp_path / "config.yaml") is True


def test_supervisor_ensures_tray_only_after_console_is_up(tmp_path):
    """控制台启动/重启可能较慢：确认已可访问后再拉起托盘，避免托盘看门狗自杀后没人补。"""
    cfg = _supervisor_cfg(tmp_path)
    state = {"polls": 0}
    up_sequence = iter([False, False, True])
    tray_calls = []
    seen = []

    class Proc:
        def poll(self):
            state["polls"] += 1
            return 0 if state["polls"] > 4 else None

    def console_up(c):
        seen.append(True)
        return next(up_sequence, True)

    code = supervisor.run(
        tmp_path / "config.yaml",
        spawn_console=lambda python, path: Proc(),
        ensure_tray=lambda c, p: tray_calls.append(len(seen)),
        make_tunnel=lambda c, p: SimpleNamespace(
            status=lambda: {"running": False}, start=lambda: None, stop=lambda: None),
        load_config=lambda p: cfg,
        sleep=lambda seconds: None,
        console_up=console_up,
    )

    assert code == 0
    assert len(tray_calls) == 1, "每代控制台只在可访问后确保一次托盘"
    assert tray_calls[0] == 3, "前两次探活未通过时不应拉起托盘"
