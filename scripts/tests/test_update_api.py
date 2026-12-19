"""控制台更新接口：状态、检查缓存、安装前校验、平滑退出回调与路由。"""

from __future__ import annotations

import http.client
import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline import app_version, updater
from pipeline.console_server import ConsoleServer
from pipeline.state_paths import RESUME_FLAG_FILE


def _server(tmp_path, *, update_repo: str = ""):
    server = ConsoleServer.__new__(ConsoleServer)
    state_dir = tmp_path / "state"
    server.cfg = SimpleNamespace(
        staging_root=tmp_path,
        state_root=state_dir,
        update_repo=update_repo,
        console=SimpleNamespace(host="127.0.0.1", token="", token_required=False),
        review=SimpleNamespace(base_url="", tunnel_enabled=False),
        feishu=SimpleNamespace(chat_id="", lark_cli="lark-cli"),
        doubao=SimpleNamespace(cli="doubao.cmd"),
        service=SimpleNamespace(auto_enabled=False, run_window=[], scan_seconds=5),
    )
    server.config_path = tmp_path / "config.yaml"
    server.service = None
    server.httpd = None
    server._exit_lock = threading.Lock()
    server._exit_started = False
    server.restart_requested = False
    server._update_lock = threading.Lock()
    server._update_state = {"phase": "idle", "version": "", "message": "", "error": ""}
    server._update_latest = None
    return server


def test_update_status_has_current_version_and_idle_state(tmp_path):
    server = _server(tmp_path)
    data = server.update_status()
    assert data["current_version"] == app_version.current_version()
    assert data["state"] == {"phase": "idle", "version": "", "message": "", "error": ""}
    assert data["last_result"] is None

    last = tmp_path / "state" / "updates"
    last.mkdir(parents=True)
    (last / "last_result.json").write_text(json.dumps({
        "version": "1.6.1", "status": "failed", "time": "t",
        "error": "boom", "backup": "b",
    }), encoding="utf-8")
    assert server.update_status()["last_result"]["status"] == "failed"


def test_check_update_caches_latest(tmp_path, monkeypatch):
    server = _server(tmp_path, update_repo="me/app")
    payload = {"current": "1.6.0", "latest": "1.6.1", "available": True,
               "notes": "n", "published_at": "", "size": 1,
               "asset_url": "u", "checksums_url": "s", "tag": "v1.6.1"}
    seen = []

    def fake_check(repo=None, timeout=10):
        seen.append(repo)
        return payload

    monkeypatch.setattr(updater, "check_update", fake_check)
    out = server.check_update()
    assert out == payload
    assert server._update_latest == payload
    assert seen == ["me/app"]


def test_start_update_requires_supervised(tmp_path, monkeypatch):
    monkeypatch.delenv("PRODUCT_IMAGE_SUPERVISED", raising=False)
    server = _server(tmp_path)
    server._update_latest = {"latest": "1.6.1", "available": True}
    with pytest.raises(ValueError, match="请通过启动控制台入口运行后再更新"):
        server.start_update("1.6.1")
    assert server.update_status()["state"]["phase"] == "idle"


def test_start_update_rejects_unchecked_or_mismatched_version(tmp_path, monkeypatch):
    monkeypatch.setenv("PRODUCT_IMAGE_SUPERVISED", "1")
    server = _server(tmp_path)
    with pytest.raises(ValueError, match="请先检查更新"):
        server.start_update("1.6.1")

    server._update_latest = {"latest": "1.6.1", "available": True}
    with pytest.raises(ValueError, match="请先检查更新"):
        server.start_update("1.6.0")

    server._update_latest = {"latest": "1.6.1", "available": False}
    with pytest.raises(ValueError, match="请先检查更新"):
        server.start_update("1.6.1")


def test_start_update_rejects_while_busy(tmp_path, monkeypatch):
    monkeypatch.setenv("PRODUCT_IMAGE_SUPERVISED", "1")
    server = _server(tmp_path)
    server._update_latest = {"latest": "1.6.1", "available": True}
    server._update_state["phase"] = "downloading"
    with pytest.raises(ValueError, match="更新正在进行"):
        server.start_update("1.6.1")


def test_start_update_spawns_worker_after_validation(tmp_path, monkeypatch):
    monkeypatch.setenv("PRODUCT_IMAGE_SUPERVISED", "1")
    server = _server(tmp_path)
    server._update_latest = {"latest": "1.6.1", "available": True}
    seen = []
    done = threading.Event()

    def fake_worker(info=None):
        seen.append(info)
        done.set()

    server._update_worker = fake_worker
    out = server.start_update("1.6.1")
    assert out == {"ok": True, "message": "开始下载更新…"}
    assert server.update_status()["state"]["phase"] == "downloading"
    assert done.wait(3)
    assert seen and seen[0]["latest"] == "1.6.1"


def test_update_worker_download_failure_records_error(tmp_path, monkeypatch):
    server = _server(tmp_path)

    def fail_stage(info, state_root, timeout=60):
        raise RuntimeError("下载失败")

    monkeypatch.setattr(updater, "download_and_stage", fail_stage)
    server._update_worker({"latest": "1.6.1", "available": True})
    state = server.update_status()["state"]
    assert state["phase"] == "failed"
    assert "下载失败" in state["error"]


def test_update_worker_download_success_applies_in_exit_callback(tmp_path, monkeypatch):
    server = _server(tmp_path)
    staged = {
        "version": "1.6.1",
        "stage_dir": tmp_path / "state" / "updates" / "stage-1.6.1",
        "manifest": {"version": "1.6.1", "files": {"VERSION": "x"}, "remove": []},
    }
    monkeypatch.setattr(updater, "download_and_stage",
                        lambda info, state_root, timeout=60: staged)
    captured = {}

    def fake_begin_exit(*, restart, after_service_stop=None):
        captured["restart"] = restart
        captured["callback"] = after_service_stop
        return True

    server.begin_exit = fake_begin_exit
    calls = []

    def fake_apply(stage_dir, manifest, root, state_root, python_exe):
        calls.append((stage_dir, manifest, root, state_root, python_exe))
        return {}

    monkeypatch.setattr(updater, "apply_staged", fake_apply)

    server._update_worker({"latest": "1.6.1", "available": True})

    state = server.update_status()["state"]
    assert state["phase"] == "waiting"
    assert captured["restart"] is True
    assert callable(captured["callback"])

    captured["callback"]()
    state = server.update_status()["state"]
    assert state["phase"] == "restarting"
    assert len(calls) == 1
    assert calls[0][0] == staged["stage_dir"]
    assert calls[0][1] is staged["manifest"]
    assert calls[0][3] == tmp_path / "state"
    assert calls[0][4] == sys.executable


def test_finish_exit_requests_shutdown_even_if_service_status_raises(tmp_path, capsys):
    server = _server(tmp_path)
    done = threading.Event()

    class BadService:
        def status(self):
            raise RuntimeError("status boom")

    class FakeHTTP:
        def shutdown(self):
            done.set()

    server.service = BadService()
    server.httpd = FakeHTTP()

    server._finish_exit()

    assert done.is_set()
    assert "status boom" in capsys.readouterr().err


def test_begin_exit_runs_callback_after_service_stops(tmp_path):
    server = _server(tmp_path)
    order = []
    done = threading.Event()

    class FakeService:
        def __init__(self):
            self.running = True

        def status(self):
            return {"running": self.running}

        def request_stop(self):
            order.append("service-stop")
            self.running = False

    class FakeHTTP:
        def shutdown(self):
            order.append("shutdown")
            done.set()

    server.service = FakeService()
    server.httpd = FakeHTTP()

    assert server.begin_exit(restart=True, after_service_stop=lambda: order.append("callback"))
    assert done.wait(3)
    assert order == ["service-stop", "callback", "shutdown"]
    assert (tmp_path / "state" / RESUME_FLAG_FILE).is_file()
    assert server.restart_requested is True


def test_begin_exit_continues_shutdown_when_callback_raises(tmp_path, capsys):
    server = _server(tmp_path)
    done = threading.Event()

    class FakeService:
        def status(self):
            return {"running": False}

        def request_stop(self):
            pass

    class FakeHTTP:
        def shutdown(self):
            done.set()

    server.service = FakeService()
    server.httpd = FakeHTTP()

    def boom():
        raise RuntimeError("apply failed")

    assert server.begin_exit(restart=True, after_service_stop=boom)
    assert done.wait(3)
    assert "apply failed" in capsys.readouterr().err


def test_update_python_uses_running_interpreter(tmp_path, monkeypatch):
    from pipeline import workspace

    fake_root = tmp_path / "workspace"
    candidate = workspace.venv_python(fake_root)
    candidate.parent.mkdir(parents=True)
    candidate.write_text("", encoding="utf-8")
    monkeypatch.setattr(workspace, "default_root", lambda: fake_root)
    server = _server(tmp_path)

    assert server._update_python() == sys.executable


def test_begin_exit_marks_service_shutting_down(tmp_path):
    server = _server(tmp_path)
    order = []
    done = threading.Event()

    class FakeService:
        def __init__(self):
            self.running = True

        def status(self):
            return {"running": self.running}

        def begin_shutdown(self):
            order.append("begin-shutdown")
            self.running = False

        def request_stop(self):
            order.append("service-stop")

    class FakeHTTP:
        def shutdown(self):
            done.set()

    server.service = FakeService()
    server.httpd = FakeHTTP()

    assert server.begin_exit(restart=False)
    assert done.wait(3)
    assert order and order[0] == "begin-shutdown"
    assert order.count("begin-shutdown") == 1


def _full_cfg(tmp_path):
    return SimpleNamespace(
        watch_root=tmp_path / "watch", input_dir="01_原始资料",
        staging_root=tmp_path / "staging", state_root=tmp_path / "state",
        variants=("iron",), update_repo="",
        console=SimpleNamespace(host="127.0.0.1", token="", token_required=False),
        review=SimpleNamespace(enabled=True, token_hours=72, base_url="", host="127.0.0.1",
                               port=8765, tunnel_enabled=False, tunnel_provider="tunnelmole"),
        feishu=SimpleNamespace(chat_id="", lark_cli="lark-cli", callbacks=False),
        doubao=SimpleNamespace(cli="doubao.cmd"),
        service=SimpleNamespace(auto_enabled=False, run_window=[], scan_seconds=5),
    )


def _request(port: int, method: str, path: str, body: dict | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    data = json.dumps(body if body is not None else {}).encode("utf-8") if method == "POST" else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    conn.request(method, path, body=data, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    return resp.status, json.loads(raw.decode("utf-8") or "{}")


def test_update_routes_roundtrip_and_supervised_rejection(tmp_path, monkeypatch):
    monkeypatch.delenv("PRODUCT_IMAGE_SUPERVISED", raising=False)
    cfg = _full_cfg(tmp_path)
    db = tmp_path / "state" / "state.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    server = ConsoleServer(cfg, db, deps=None, host="127.0.0.1", port=0, config_path=None)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    deadline = time.monotonic() + 5
    while server.httpd is None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.httpd is not None
    port = server.httpd.server_port
    try:
        code, data = _request(port, "GET", "/api/update/status")
        assert code == 200 and data["current_version"] == app_version.current_version()
        assert data["state"]["phase"] == "idle"

        payload = {"current": "1.6.0", "latest": "1.6.1", "available": True,
                   "notes": "", "published_at": "", "size": 0,
                   "asset_url": "u", "checksums_url": "s", "tag": "v1.6.1"}
        server.check_update = lambda: payload
        code, data = _request(port, "POST", "/api/update/check")
        assert code == 200 and data["latest"] == "1.6.1"

        server._update_latest = payload
        code, data = _request(port, "POST", "/api/update/install", {"version": "1.6.1"})
        assert code == 400 and "启动控制台入口" in data["error"]
    finally:
        server.request_shutdown()


def test_update_status_exposes_repo_and_cached_latest(tmp_path):
    server = _server(tmp_path)
    data = server.update_status()
    assert data["repo"] == updater.GITHUB_REPO
    assert data["repo_url"] == f"https://github.com/{updater.GITHUB_REPO}"
    assert data["latest"] is None

    server._update_latest = {"latest": "1.6.1", "available": True, "tag": "v1.6.1"}
    assert server.update_status()["latest"]["latest"] == "1.6.1"

    custom = _server(tmp_path, update_repo="me/app")
    assert custom.update_status()["repo"] == "me/app"
    assert custom.update_status()["repo_url"] == "https://github.com/me/app"


def test_updater_repo_helpers():
    assert updater.repo_slug("me/app") == "me/app"
    assert updater.repo_url("me/app") == "https://github.com/me/app"
    assert updater.repo_slug(None) == updater.GITHUB_REPO
    assert updater.repo_url("OWNER/REPO") == ""
    assert updater.repo_url("invalid") == ""


def test_console_ui_shows_repo_and_auto_update_reminder():
    base = Path(__file__).resolve().parents[1] / "pipeline"
    html = (base / "console_ui.html").read_text(encoding="utf-8")
    js = (base / "static" / "console.js").read_text(encoding="utf-8")
    for element_id in ("github-link", "update-repo", "update-banner",
                       "update-banner-go", "update-banner-dismiss"):
        assert f'id="{element_id}"' in html
    assert "autoCheckUpdate" in js
    assert "UPDATE_AUTO_INTERVAL" in js
    assert '"/api/update/check"' in js


def test_update_status_refreshes_available_flag_against_current_version(tmp_path, monkeypatch):
    server = _server(tmp_path)
    server._update_latest = {
        "current": "1.6.4", "latest": "1.6.5", "available": True,
        "tag": "v1.6.5", "notes": "n",
    }

    monkeypatch.setattr(app_version, "current_version", lambda: "1.6.4")
    data = server.update_status()
    assert data["latest"]["available"] is True
    assert data["latest"]["current"] == "1.6.4"

    # 升级完成后同一份缓存不应再提示「有新版本」，否则旧页面会把提醒条重新显示出来
    monkeypatch.setattr(app_version, "current_version", lambda: "1.6.5")
    data = server.update_status()
    assert data["current_version"] == "1.6.5"
    assert data["latest"]["available"] is False
    assert data["latest"]["current"] == "1.6.5"
