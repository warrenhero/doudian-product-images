from types import SimpleNamespace

from pipeline import console_launcher


def _cfg(tmp_path, host="0.0.0.0", token="T0KEN", token_required=None,
         tunnel_enabled=True, base_url=""):
    return SimpleNamespace(
        staging_root=tmp_path,
        console=SimpleNamespace(host=host, token=token, token_required=token_required),
        review=SimpleNamespace(tunnel_enabled=tunnel_enabled, base_url=base_url),
    )


def test_access_url_prefers_tunnel_and_keeps_token(tmp_path):
    (tmp_path / "review_public_url.txt").write_text(
        "https://abc.tunnelmole.net/\n", encoding="utf-8")

    url = console_launcher.access_url(_cfg(tmp_path))

    assert url == "https://abc.tunnelmole.net/?token=T0KEN"


def test_access_url_falls_back_to_lan_with_token(tmp_path):
    cfg = _cfg(tmp_path, host="127.0.0.1", token_required=True)

    assert console_launcher.access_url(cfg) == "http://127.0.0.1:8765/?token=T0KEN"


def test_tunnel_url_empty_when_file_missing(tmp_path):
    assert console_launcher.tunnel_url(_cfg(tmp_path)) == ""


def test_loopback_without_tunnel_needs_no_token(tmp_path):
    cfg = _cfg(tmp_path, host="127.0.0.1", tunnel_enabled=False)

    assert console_launcher.token_required(cfg) is False
    assert console_launcher.access_url(cfg) == "http://127.0.0.1:8765/"


def test_loopback_with_tunnel_requires_token(tmp_path):
    """回环监听 + 公网隧道时，隧道会把控制台暴露到公网，必须启用口令。"""
    cfg = _cfg(tmp_path, host="127.0.0.1", tunnel_enabled=True)

    assert console_launcher.token_required(cfg) is True


def test_stale_public_url_ignored_when_tunnel_disabled(tmp_path):
    (tmp_path / "review_public_url.txt").write_text(
        "https://dead.tunnelmole.net/\n", encoding="utf-8")
    cfg = _cfg(tmp_path, host="127.0.0.1", tunnel_enabled=False)

    assert console_launcher.access_url(cfg) == "http://127.0.0.1:8765/"


def test_configured_base_url_wins_over_tunnel(tmp_path):
    (tmp_path / "review_public_url.txt").write_text(
        "https://abc.tunnelmole.net/\n", encoding="utf-8")
    cfg = _cfg(tmp_path, base_url="https://images.example.com")

    assert console_launcher.access_url(cfg) == "https://images.example.com/?token=T0KEN"


def test_local_url_ignores_tunnel_and_uses_loopback(tmp_path):
    """托盘打开页面用本机地址：隧道地址失效也不能影响本机打开。"""
    (tmp_path / "review_public_url.txt").write_text(
        "https://dead.tunnelmole.net/\n", encoding="utf-8")
    cfg = _cfg(tmp_path, host="0.0.0.0", token_required=True, tunnel_enabled=True)

    assert console_launcher.local_url(cfg) == "http://127.0.0.1:8765/?token=T0KEN"


def test_local_url_without_token_on_loopback(tmp_path):
    cfg = _cfg(tmp_path, host="127.0.0.1", tunnel_enabled=False)

    assert console_launcher.local_url(cfg) == "http://127.0.0.1:8765/"


def test_local_url_uses_configured_nic_host(tmp_path):
    cfg = _cfg(tmp_path, host="192.168.1.8", token_required=False)

    assert console_launcher.local_url(cfg) == "http://192.168.1.8:8765/"


def test_lan_url_uses_lan_ip_for_other_machines(tmp_path, monkeypatch):
    """复制链接给同局域网的其他机器：用局域网 IP 并带口令，不走公网隧道。"""
    from pipeline import review_dashboard

    monkeypatch.setattr(review_dashboard, "lan_ip", lambda: "192.168.1.20")
    cfg = _cfg(tmp_path, host="0.0.0.0", token_required=True, tunnel_enabled=True)

    assert console_launcher.lan_url(cfg) == "http://192.168.1.20:8765/?token=T0KEN"


def test_lan_url_without_token_when_not_required(tmp_path, monkeypatch):
    from pipeline import review_dashboard

    monkeypatch.setattr(review_dashboard, "lan_ip", lambda: "192.168.1.20")
    cfg = _cfg(tmp_path, host="0.0.0.0", token_required=False)

    assert console_launcher.lan_url(cfg) == "http://192.168.1.20:8765/"
