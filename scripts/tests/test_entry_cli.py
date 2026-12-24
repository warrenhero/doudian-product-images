"""统一入口与托管行为：隧道开关归属、控制台退出码、CLI 转发。"""

from __future__ import annotations

from datetime import time as dtime
from types import SimpleNamespace

import app
import console
from pipeline import console_launcher, lifecycle
from pipeline import console_server as console_server_module
from pipeline import orchestrator, rules
from pipeline.config import Config
from pipeline.console_server import ConsoleServer


class _FakeTunnel:
    def __init__(self, *, running=False, url=""):
        self.running = running
        self.url = url
        self.cfg = None
        self.calls: list[str] = []

    def status(self):
        return {"running": self.running, "starting": False, "url": self.url,
                "provider": "tunnelmole", "enabled": True, "detail": ""}

    def start(self):
        self.calls.append("start")
        self.running = True

    def stop(self):
        self.calls.append("stop")
        self.running = False


def _tunnel_server(tmp_path, tunnel, *, config_path=None):
    server = ConsoleServer.__new__(ConsoleServer)
    server.cfg = SimpleNamespace(
        staging_root=tmp_path,
        console=SimpleNamespace(host="0.0.0.0", token=""),
        review=SimpleNamespace(base_url="", tunnel_enabled=False, tunnel_provider="tunnelmole"),
    )
    server.tunnel = tunnel
    server.config_path = config_path
    return server


def test_supervised_tunnel_toggle_only_records_desired_state(monkeypatch, tmp_path):
    """supervisor 托管时，页面开关只写配置期望状态，由 supervisor 实际启停。"""
    monkeypatch.setenv("PRODUCT_IMAGE_SUPERVISED", "1")
    cfg_path = tmp_path / "config.yaml"
    tunnel = _FakeTunnel()
    server = _tunnel_server(tmp_path, tunnel, config_path=cfg_path)
    saved: dict = {}
    server._save_config = lambda mutate: (mutate(saved), saved.setdefault("cfg", server.cfg))[0]

    server.tunnel_start()
    assert saved["review"]["tunnel_enabled"] is True
    server.tunnel_stop()
    assert saved["review"]["tunnel_enabled"] is False
    assert tunnel.calls == [], "托管模式下不能绕过 supervisor 直接调用隧道"


def test_unsupervised_tunnel_toggle_drives_tunnel_directly(monkeypatch, tmp_path):
    """非托管运行（直接起 console.py）时页面开关仍立即生效。"""
    monkeypatch.delenv("PRODUCT_IMAGE_SUPERVISED", raising=False)
    tunnel = _FakeTunnel()
    server = _tunnel_server(tmp_path, tunnel)

    server.tunnel_start()
    assert tunnel.calls == ["start"] and tunnel.running is True
    server.tunnel_stop()
    assert tunnel.calls == ["start", "stop"] and tunnel.running is False


def _main_cfg(tmp_path):
    return Config(
        watch_root=tmp_path / "watch",
        staging_root=tmp_path / "staging",
        settle_seconds=1,
        run_window=(dtime(0, 0), dtime(1, 0)),
        doubao=SimpleNamespace(),
        feishu=SimpleNamespace(),
        verify={},
        reference=SimpleNamespace(archive_root=tmp_path / "archive"),
        state_root=tmp_path / "state",
    )


def _patch_console_main(monkeypatch, tmp_path, *, restart_requested):
    cfg = _main_cfg(tmp_path)
    path = tmp_path / "config.yaml"
    path.write_text("", encoding="utf-8")
    monkeypatch.setattr(console, "_prepare_streams", lambda c: None)
    monkeypatch.setattr(console, "load_config", lambda p: cfg)
    monkeypatch.setattr(console, "resolve_paths", lambda c, root: c)
    monkeypatch.setattr(orchestrator, "build_deps", lambda c: None)
    monkeypatch.setattr(rules, "rules_fingerprint", lambda *a, **k: "fp")
    monkeypatch.setattr(console, "state_file", lambda c, name: tmp_path / "state" / name)
    monkeypatch.setattr(console.console_launcher, "persist_token", lambda c, p: "")
    monkeypatch.setattr(console.console_launcher, "access_url",
                        lambda c: "http://127.0.0.1:8765/?token=T")

    class FakeServer:
        def __init__(self, *args, **kwargs):
            self.restart_requested = restart_requested
            self.shutdown_calls = 0

        def serve_forever(self):
            return None

        def shutdown(self):
            self.shutdown_calls += 1

    monkeypatch.setattr(console_server_module, "ConsoleServer", FakeServer)
    return path


def test_console_main_exits_with_restart_code_when_requested(monkeypatch, tmp_path):
    path = _patch_console_main(monkeypatch, tmp_path, restart_requested=True)

    code = console.main(["--config", str(path)])

    assert code == console_launcher.EXIT_RESTART == 42


def test_console_main_exits_zero_on_normal_stop(monkeypatch, tmp_path):
    path = _patch_console_main(monkeypatch, tmp_path, restart_requested=False)

    assert console.main(["--config", str(path)]) == 0


class _Stream:
    def reconfigure(self, **kwargs):
        pass

    def write(self, text):
        return len(text)

    def flush(self):
        pass


def _patch_stdout(monkeypatch):
    monkeypatch.setattr(app.sys, "stdout", _Stream())
    monkeypatch.setattr(app.sys, "stderr", _Stream())


def test_app_cli_forwards_lifecycle_commands(monkeypatch, tmp_path):
    _patch_stdout(monkeypatch)
    path = tmp_path / "config.yaml"
    calls = []
    monkeypatch.setattr(lifecycle, "default_path", lambda arg: path)
    monkeypatch.setattr(lifecycle, "start",
                        lambda p, open_browser=True, no_tray=False, python=None:
                        (calls.append(("start", p, open_browser, no_tray)) or (0, "u")))
    monkeypatch.setattr(lifecycle, "stop",
                        lambda p, wait=10: calls.append(("stop", p, wait)) or 0)
    monkeypatch.setattr(lifecycle, "restart",
                        lambda p, wait=30: calls.append(("restart", p, wait)) or 0)
    monkeypatch.setattr(lifecycle, "status", lambda p: calls.append(("status", p)) or 0)
    monkeypatch.setattr(lifecycle, "open_console", lambda p: calls.append(("open", p)) or 0)
    monkeypatch.setattr(lifecycle, "logs",
                        lambda p, lines=50: calls.append(("logs", p, lines)) or 0)

    assert app.main(["start", "--config", str(path), "--no-open", "--no-tray"]) == 0
    assert app.main(["stop", "--config", str(path), "--wait", "5"]) == 0
    assert app.main(["restart", "--config", str(path)]) == 0
    assert app.main(["status", "--config", str(path)]) == 0
    assert app.main(["open", "--config", str(path)]) == 0
    assert app.main(["logs", "--config", str(path), "--lines", "20"]) == 0

    assert calls == [
        ("start", path, False, True),
        ("stop", path, 5.0),
        ("restart", path, 30.0),
        ("status", path),
        ("open", path),
        ("logs", path, 20),
    ]


def test_app_cli_forwards_doctor_and_run_once(monkeypatch, tmp_path):
    _patch_stdout(monkeypatch)
    import check_env
    import run_once

    got = []
    monkeypatch.setattr(check_env, "main", lambda argv: got.append(("doctor", argv)) or 0)
    monkeypatch.setattr(run_once, "main", lambda argv: got.append(("run-once", argv)) or 0)

    assert app.main(["doctor", "--root", str(tmp_path), "--json"]) == 0
    assert app.main(["run-once", "--root", str(tmp_path), "--max-tasks", "2",
                      "--open-console", "--no-console"]) == 0

    assert got == [
        ("doctor", ["--no-install", "--root", str(tmp_path), "--json"]),
        ("run-once", ["--max-tasks", "2", "--root", str(tmp_path),
                      "--open-console", "--no-console"]),
    ]


def test_app_cli_install_chain_registers_supervisor_task(monkeypatch, tmp_path):
    _patch_stdout(monkeypatch)
    import console_url
    import install_all
    from pipeline import workspace

    events = []

    monkeypatch.setattr(install_all, "main", lambda argv: events.append(("install", argv)) or 0)
    monkeypatch.setattr(app.subprocess, "call", lambda cmd: events.append(("ps", cmd)) or 0)
    monkeypatch.setattr(workspace, "default_root", lambda: tmp_path)
    monkeypatch.setattr(console_url, "main", lambda argv: events.append(("url", argv)) or 0)

    assert app.main(["install", "--root", str(tmp_path)]) == 0

    assert events[0] == ("install", ["--root", str(tmp_path)])
    kind, cmd = events[1]
    assert kind == "ps" and any("install_tasks.ps1" in str(p) for p in cmd)
    assert "-Apply" in cmd
    assert events[2] == ("url", ["--config", str(tmp_path / "config.yaml")])


def test_app_bat_auto_installs_python_without_manual_prompt():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    bat = (root / "app.bat").read_text(encoding="ascii")
    assert "install_python.ps1" in bat
    assert "winget install" in bat
    assert "if not defined PY if /i" not in bat
    assert "Add Python to PATH" not in bat
    assert "Add to PATH" not in bat
    assert "Doubao Work" in bat

    guide = (root / "抖店商品图自动处理-使用说明-v1.6.18.md").read_text(encoding="utf-8")
    assert "让管理员安装 Python" not in guide
    assert "不需要你手动安装 Python" in guide
    assert "帮我修复抖店商品图的安装环境" in guide
