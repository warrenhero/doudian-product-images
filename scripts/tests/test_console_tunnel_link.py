"""公网隧道链接必须带访问口令：远程打开不能再被 401 挡住。"""

from types import SimpleNamespace

from pipeline import console_launcher
from pipeline.console_server import ConsoleServer


def _server(tmp_path, *, running: bool, url: str) -> ConsoleServer:
    """只装配 tunnel_status 用到的字段，不启动真正的 HTTP 服务。"""
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / console_launcher.TOKEN_FILE).write_text("tok-abc", encoding="utf-8")
    if url:
        (staging / console_launcher.PUBLIC_URL_FILE).write_text(url, encoding="utf-8")
    server = ConsoleServer.__new__(ConsoleServer)
    server.cfg = SimpleNamespace(
        staging_root=staging,
        console=SimpleNamespace(host="0.0.0.0", token=""),
        review=SimpleNamespace(base_url="", tunnel_enabled=True),
    )
    server.tunnel = SimpleNamespace(status=lambda: {
        "running": running, "starting": False, "url": url if running else "",
        "provider": "tunnelmole", "enabled": True, "detail": ""})
    return server


def test_tunnel_status_carries_access_token(tmp_path):
    """隧道在跑时，页面拿到的 access_url 必须是带口令的公网地址，而不是裸地址。"""
    server = _server(tmp_path, running=True, url="https://abc.tunnelmole.net/")

    status = server.tunnel_status()

    assert status["access_url"] == "https://abc.tunnelmole.net/?token=tok-abc"


def test_tunnel_status_without_running_has_no_link(tmp_path):
    """隧道没跑时不要给出带口令的链接，免得分享出去打不开。"""
    server = _server(tmp_path, running=False, url="")

    assert server.tunnel_status()["access_url"] == ""


def test_pinned_domain_works_without_tunnel(tmp_path):
    """配了固定域名就不依赖隧道：隧道停着，分享链接照样可用。"""
    server = _server(tmp_path, running=False, url="")
    server.cfg.review.base_url = "https://images.example.com"

    assert server.tunnel_status()["access_url"] == "https://images.example.com/?token=tok-abc"
