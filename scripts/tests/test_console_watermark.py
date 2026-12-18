"""控制台水印接口：保存校验、热更新与执行器重启。"""

from types import SimpleNamespace

from pipeline import layout
from pipeline.config import WatermarkConfig
from pipeline.console_server import ConsoleServer
from pipeline.service_manager import ServiceManager


def _font():
    fonts = layout.common_fonts()
    assert fonts, "当前系统应有可用字体"
    return fonts[0]["value"]


def _server(tmp_path, *, running=False, text=""):
    server = ConsoleServer.__new__(ConsoleServer)
    server.cfg = SimpleNamespace(
        staging_root=tmp_path,
        console=SimpleNamespace(host="0.0.0.0", token=""),
        review=SimpleNamespace(base_url="", tunnel_enabled=False),
        feishu=SimpleNamespace(chat_id="", lark_cli="lark-cli"),
        doubao=SimpleNamespace(cli="doubao.cmd"),
        service=SimpleNamespace(auto_enabled=False, run_window=[], scan_seconds=5),
        watermark=WatermarkConfig(text=text),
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
        server.cfg.watermark = WatermarkConfig(**data["watermark"])
        return tmp_path / "config.yaml.bak"

    server._save_config = save_config
    return server, saved


def test_settings_exposes_watermark_and_fonts(tmp_path):
    server, _ = _server(tmp_path)

    data = server.settings()

    assert data["watermark"] == {"text": "", "font": "msyh.ttc", "size": 68,
                                 "color": "#FFFFFF", "position_y": 0.5}
    assert any(item["value"] == _font() for item in data["watermark_fonts"])


def test_save_watermark_writes_config_and_restarts_running_service(tmp_path):
    server, saved = _server(tmp_path, running=True)
    body = {"text": " ACME ", "font": _font(), "size": 80,
            "color": "#112233", "position_y": 0.75}

    out = server.save_watermark(body)

    assert saved["watermark"] == {"text": "ACME", "font": _font(), "size": 80,
                                  "color": "#112233", "position_y": 0.75}
    assert out["ok"] and out["changed"] and out["restarting"]
    assert server.service.restart_calls == 1
    assert out["watermark"] == saved["watermark"]


def test_save_blank_watermark_allowed_and_disables(tmp_path):
    server, saved = _server(tmp_path, text="ACME")

    out = server.save_watermark({"text": "  ", "font": _font(), "size": 68,
                                 "color": "#FFFFFF", "position_y": 0.5})

    assert saved["watermark"]["text"] == ""
    assert out["restarting"] is False
    assert "不" in out["message"] or "未启用" in out["message"]


def test_save_watermark_unchanged_skips_write(tmp_path):
    server, saved = _server(tmp_path)

    out = server.save_watermark({"text": "", "font": "msyh.ttc", "size": 68,
                                 "color": "#FFFFFF", "position_y": 0.5})

    assert out["ok"] and out["changed"] is False
    assert saved == {}


def test_save_watermark_skips_restart_while_console_exiting(tmp_path):
    server, saved = _server(tmp_path, running=True)
    server.service.exiting = True

    out = server.save_watermark({"text": "ACME", "font": _font(), "size": 68,
                                  "color": "#FFFFFF", "position_y": 0.5})

    assert saved["watermark"]["text"] == "ACME"
    assert out["changed"] is True
    assert out["restarting"] is False
    assert server.service.restart_calls == 0


def test_save_watermark_rejects_invalid_values(tmp_path):
    server, saved = _server(tmp_path)
    base = {"text": "ACME", "font": _font(), "size": 68,
            "color": "#FFFFFF", "position_y": 0.5}
    bad_values = [
        {"font": "no-such-font-xyz.ttf"},
        {"size": 5}, {"size": 301}, {"size": "abc"},
        {"size": float("inf")}, {"size": float("nan")}, {"size": 68.5},
        {"size": True}, {"size": 10**400}, {"size": "99999"},
        {"color": "white"}, {"position_y": -0.1}, {"position_y": 1.1},
        {"text": "x" * 61},
    ]
    for change in bad_values:
        body = {**base, **change}
        try:
            server.save_watermark(body)
        except ValueError:
            continue
        raise AssertionError(f"应拒绝非法水印设置：{change}")
    assert saved == {}


def test_save_watermark_accepts_integral_float_size(tmp_path):
    server, saved = _server(tmp_path)

    out = server.save_watermark({"text": "ACME", "font": _font(), "size": 68.0,
                                  "color": "#FFFFFF", "position_y": 0.5})

    assert saved["watermark"]["size"] == 68
    assert out["watermark"]["size"] == 68


def test_service_set_config_updates_deps(tmp_path):
    cfg = SimpleNamespace(staging_root=tmp_path, state_root=None)
    new_cfg = SimpleNamespace(staging_root=tmp_path, state_root=None)
    old_deps, sentinel = object(), object()
    manager = ServiceManager(cfg, tmp_path / "config.yaml", deps=old_deps)

    manager.set_config(new_cfg, deps=sentinel)

    assert manager.cfg is new_cfg
    assert manager._deps is sentinel
