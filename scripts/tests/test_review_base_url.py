"""审核链接地址：隧道关闭时一律用内网地址，忽略残留的公网地址文件。"""

from pathlib import Path

import yaml

from pipeline.config import UNIFIED_PORT, load_config
from pipeline.review_dashboard import lan_ip, review_base_url

TEMPLATE = Path(__file__).resolve().parents[2] / "assets" / "config.yaml"
TUNNEL_URL = "https://abc.tunnelmole.net"


def _cfg(tmp_path: Path, *, enabled: bool, base_url: str = ""):
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    data["staging"]["root"] = str(tmp_path / "staging")
    data["review"]["tunnel_enabled"] = enabled
    data["review"]["base_url"] = base_url
    data["review"]["host"] = "0.0.0.0"
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    url_file = tmp_path / "staging" / "review_public_url.txt"
    url_file.parent.mkdir(parents=True, exist_ok=True)
    url_file.write_text(TUNNEL_URL + "\n", encoding="utf-8")
    return load_config(path)


def test_tunnel_url_ignored_when_disabled(tmp_path):
    cfg = _cfg(tmp_path, enabled=False)

    assert review_base_url(cfg) == f"http://{lan_ip()}:{UNIFIED_PORT}"


def test_tunnel_url_used_when_enabled(tmp_path):
    cfg = _cfg(tmp_path, enabled=True)

    assert review_base_url(cfg) == TUNNEL_URL


def test_explicit_base_url_wins_over_tunnel(tmp_path):
    cfg = _cfg(tmp_path, enabled=True, base_url="https://review.example.com/")

    assert review_base_url(cfg) == "https://review.example.com"
