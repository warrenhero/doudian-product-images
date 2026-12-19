"""豆包工作侧薄封装：CLI 子命令拼装与 API 错误提示。"""

import json
import time
import urllib.error
from types import SimpleNamespace

import pytest

import work_api


@pytest.fixture
def fake_api(monkeypatch):
    cfg = SimpleNamespace()
    monkeypatch.setattr(work_api, "_load_cfg", lambda arg: cfg)
    calls = {"get": [], "post": []}
    responses = {}

    def fake_get(_cfg, path, timeout=10.0):
        calls["get"].append((path, timeout))
        value = responses.get(("GET", path), {})
        if isinstance(value, Exception):
            raise value
        return value

    def fake_post(_cfg, path, body=None, timeout=10.0):
        calls["post"].append((path, body, timeout))
        value = responses.get(("POST", path), {"ok": True})
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(work_api.console_launcher, "api_get", fake_get)
    monkeypatch.setattr(work_api.console_launcher, "api_post", fake_post)
    return SimpleNamespace(calls=calls, responses=responses)


def test_status_prints_summary(fake_api, capsys):
    fake_api.responses[("GET", "/api/summary")] = {
        "total": 5,
        "groups": [
            {"key": "pending", "count": 1}, {"key": "running", "count": 1},
            {"key": "review", "count": 2}, {"key": "archive", "count": 0},
            {"key": "done", "count": 1}, {"key": "failed", "count": 0},
        ],
        "service": {"running": True},
        "queue_paused": False,
        "running_progress": {"product": "款A", "stage_label": "精修生图"},
    }

    code = work_api.main(["status"])

    out = capsys.readouterr().out
    assert code == 0
    assert "执行器：运行中" in out
    assert "待处理 1" in out and "待审核 2" in out
    assert "当前处理：款A（精修生图）" in out


def test_progress_filters_today_items(fake_api, capsys):
    now = time.time()
    fake_api.responses[("GET", "/api/summary")] = {
        "total": 3, "groups": [{"key": "done", "count": 2}],
        "service": {"running": False},
        "running_progress": {},
    }
    fake_api.responses[("GET", "/api/tasks")] = {"items": [
        {"product": "今日完成", "group": "done", "updated_at": now},
        {"product": "昨天完成", "group": "done", "updated_at": now - 3 * 86400},
        {"product": "今日失败", "group": "failed", "updated_at": now, "reason": "视觉自检：袖子变两只"},
    ]}

    code = work_api.main(["progress", "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["today_done"] == 1
    assert payload["today_failed"] == 1
    assert payload["done_today_items"] == ["今日完成"]
    assert payload["failed_today_items"][0]["reason"] == "视觉自检：袖子变两只"


def test_service_commands_post_expected_paths(fake_api, capsys):
    fake_api.responses[("POST", "/api/service/stop")] = {"ok": True, "running": False}
    fake_api.responses[("POST", "/api/service/start")] = {"ok": True, "running": True}

    assert work_api.main(["stop", "--force"]) == 0
    assert "已请求停止" in capsys.readouterr().out
    assert work_api.main(["start"]) == 0
    assert "已请求启动" in capsys.readouterr().out

    assert fake_api.calls["post"][0][0] == "/api/service/stop"
    assert fake_api.calls["post"][0][1] == {"force": True}
    assert fake_api.calls["post"][1][0] == "/api/service/start"


def test_set_detail_merges_with_current_settings(fake_api):
    fake_api.responses[("GET", "/api/settings")] = {
        "detail": {"background": "#EFEFEF", "padding_top": 10, "padding_bottom": 10}}
    fake_api.responses[("POST", "/api/settings/detail")] = {
        "ok": True, "message": "已保存，下一款生效"}

    code = work_api.main(["set-detail", "--background", "#ffffff", "--top", "16"])

    assert code == 0
    path, body, _timeout = fake_api.calls["post"][0]
    assert path == "/api/settings/detail"
    assert body == {"background": "#ffffff", "padding_top": 16, "padding_bottom": 10}


def test_set_watermark_merges_and_allows_empty_text(fake_api):
    fake_api.responses[("GET", "/api/settings")] = {"watermark": {
        "text": "旧水印", "font": "msyh.ttc", "size": 68,
        "color": "#FFFFFF", "position_y": 0.5}}

    code = work_api.main(["set-watermark", "--text", "", "--size", "80"])

    assert code == 0
    path, body, _timeout = fake_api.calls["post"][0]
    assert path == "/api/settings/watermark"
    assert body["text"] == ""
    assert body["size"] == 80
    assert body["color"] == "#FFFFFF"


def test_api_passthrough_and_invalid_body(fake_api, capsys):
    fake_api.responses[("POST", "/api/scan")] = {"ok": True, "queued": 2}

    assert work_api.main(["api", "post", "/api/scan", "--body", '{"a": 1}']) == 0
    assert fake_api.calls["post"][0] == ("/api/scan", {"a": 1}, 60.0)
    assert json.loads(capsys.readouterr().out)["queued"] == 2

    assert work_api.main(["api", "post", "/api/scan", "--body", "[]"]) == 1
    assert "JSON 对象" in capsys.readouterr().err


def test_connection_error_is_explained(fake_api, capsys):
    fake_api.responses[("GET", "/api/summary")] = urllib.error.URLError("refused")

    code = work_api.main(["status"])

    assert code == 1
    assert "请先启动控制台" in capsys.readouterr().err
