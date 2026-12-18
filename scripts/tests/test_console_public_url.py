"""系统设置里的「固定域名」：填了所有分享链接走它，留空回到隧道/局域网自动地址。"""

from types import SimpleNamespace

from pipeline import console_launcher
from pipeline.config import WatermarkConfig
from pipeline.console_server import ConsoleServer


def _server(tmp_path, base: str = ""):
    staging = tmp_path / "staging"
    staging.mkdir(exist_ok=True)
    (staging / console_launcher.TOKEN_FILE).write_text("tok-abc", encoding="utf-8")
    (staging / console_launcher.PUBLIC_URL_FILE).write_text(
        "https://abc.tunnelmole.net/", encoding="utf-8")
    server = ConsoleServer.__new__(ConsoleServer)
    server.cfg = SimpleNamespace(
        staging_root=staging,
        console=SimpleNamespace(host="0.0.0.0", token=""),
        review=SimpleNamespace(base_url=base, tunnel_enabled=True),
        feishu=SimpleNamespace(chat_id="oc_1", lark_cli="lark-cli"),
        doubao=SimpleNamespace(cli="doubao.cmd"),
        service=SimpleNamespace(auto_enabled=False,
                                run_window=[], scan_seconds=5),
        watermark=WatermarkConfig(),
    )
    server.service = None
    server.config_path = tmp_path / "config.yaml"
    saved: dict = {}

    def save_config(mutate):
        data: dict = {}
        mutate(data)
        saved.update(data)
        server.cfg.review.base_url = data["review"]["base_url"]  # 相当于 _reload_config
        return tmp_path / "config.yaml.bak"

    server._save_config = save_config
    return server, saved


def test_settings_exposes_public_base_url(tmp_path):
    """设置接口要把当前固定域名带回前端，页面才能回显。"""
    server, _ = _server(tmp_path, base="https://images.example.com")

    assert server.settings()["public_base_url"] == "https://images.example.com"


def test_saving_fixed_domain_becomes_the_shared_link(tmp_path):
    """填了域名后，所有分享链接都走它，并且仍然带访问口令；临时隧道同时关闭。"""
    server, saved = _server(tmp_path)

    out = server.save_public_base("https://images.example.com/")

    assert saved == {"review": {"base_url": "https://images.example.com",
                                "tunnel_enabled": False}}
    assert out["access_url"] == "https://images.example.com/?token=tok-abc"


def test_clearing_falls_back_to_auto_address(tmp_path):
    """留空等于恢复默认：回到临时隧道地址，而不是清成打不开的链接。"""
    server, saved = _server(tmp_path, base="https://images.example.com")

    out = server.save_public_base("  ")

    assert saved == {"review": {"base_url": ""}}
    assert out["access_url"] == "https://abc.tunnelmole.net/?token=tok-abc"


def test_invalid_domain_is_rejected(tmp_path):
    """没写协议或不是 http(s) 的输入直接拒绝，避免存进配置后链接全废。"""
    server, saved = _server(tmp_path)

    for bad in ("images.example.com", "ftp://images.example.com", "https://"):
        try:
            server.save_public_base(bad)
        except ValueError:
            continue
        raise AssertionError(f"应拒绝非法域名：{bad}")

    assert saved == {}
