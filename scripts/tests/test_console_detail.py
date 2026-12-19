"""控制台细节图设置接口：背景色与上下留白的校验、写回与执行器重启。"""

from types import SimpleNamespace

from pipeline.config import DetailConfig, WatermarkConfig
from pipeline.console_server import ConsoleServer


def _server(tmp_path, *, running=False, detail=None):
    server = ConsoleServer.__new__(ConsoleServer)
    server.cfg = SimpleNamespace(
        staging_root=tmp_path,
        console=SimpleNamespace(host="0.0.0.0", token=""),
        review=SimpleNamespace(base_url="", tunnel_enabled=False),
        feishu=SimpleNamespace(chat_id="", lark_cli="lark-cli"),
        doubao=SimpleNamespace(cli="doubao.cmd"),
        service=SimpleNamespace(auto_enabled=False, run_window=[], scan_seconds=5),
        watermark=WatermarkConfig(),
        detail=detail or DetailConfig(),
    )

    class FakeService:
        def __init__(self):
            self.running = running
            self.exiting = False
            self.restart_calls = 0

        def status(self):
            return {"running": self.running, "exiting": self.exiting}

        def restart(self):
            self.restart_calls += 1

    server.service = FakeService()
    server.config_path = tmp_path / "config.yaml"
    saved: dict = {}

    def save_config(mutate):
        data: dict = {}
        mutate(data)
        saved.update(data)
        server.cfg.detail = DetailConfig(**data["detail"])
        return tmp_path / "config.yaml.bak"

    server._save_config = save_config
    return server, saved


def test_settings_exposes_detail_defaults(tmp_path):
    server, _ = _server(tmp_path)

    assert server.settings()["detail"] == {
        "background": "#EFEFEF", "padding_top": 10, "padding_bottom": 10}


def test_save_detail_writes_config_and_restarts_running_service(tmp_path):
    server, saved = _server(tmp_path, running=True)
    body = {"background": "#c8d8e8", "padding_top": 30, "padding_bottom": 0}

    out = server.save_detail(body)

    assert saved["detail"] == {"background": "#C8D8E8", "padding_top": 30,
                               "padding_bottom": 0}
    assert out["ok"] and out["changed"] and out["restarting"]
    assert server.service.restart_calls == 1
    assert out["detail"] == saved["detail"]


def test_save_detail_unchanged_skips_write(tmp_path):
    server, saved = _server(tmp_path)

    out = server.save_detail({"background": "#efefef", "padding_top": 10,
                              "padding_bottom": 10})

    assert out["ok"] and out["changed"] is False
    assert saved == {}


def test_save_detail_accepts_integral_float_and_digit_string(tmp_path):
    server, saved = _server(tmp_path)

    out = server.save_detail({"background": "#efefef", "padding_top": 12.0,
                              "padding_bottom": "8"})

    assert saved["detail"]["padding_top"] == 12
    assert saved["detail"]["padding_bottom"] == 8
    assert out["detail"]["padding_top"] == 12


def test_save_detail_rejects_invalid_values(tmp_path):
    server, saved = _server(tmp_path)
    base = {"background": "#EFEFEF", "padding_top": 10, "padding_bottom": 10}
    bad_values = [
        {"background": "efefef"}, {"background": "#12345"},
        {"background": "#GGGGGG"},
        {"padding_top": -1}, {"padding_top": 301}, {"padding_top": "abc"},
        {"padding_top": True}, {"padding_top": 1.5}, {"padding_top": 10**400},
        {"padding_bottom": -5}, {"padding_bottom": 999},
    ]
    for change in bad_values:
        body = {**base, **change}
        try:
            server.save_detail(body)
        except ValueError:
            continue
        raise AssertionError(f"应拒绝非法细节图设置：{change}")
    assert saved == {}


def test_save_detail_skips_restart_while_console_exiting(tmp_path):
    server, saved = _server(tmp_path, running=True)
    server.service.exiting = True

    out = server.save_detail({"background": "#FFFFFF", "padding_top": 0,
                              "padding_bottom": 0})

    assert saved["detail"]["background"] == "#FFFFFF"
    assert out["changed"] is True
    assert out["restarting"] is False
    assert server.service.restart_calls == 0
