"""控制台口令要固定：暂存目录被清空后链接不能变成 401。"""

from __future__ import annotations

from types import SimpleNamespace as NS

import yaml

from pipeline import console_launcher
from pipeline.console_server import _accept_token


def _cfg(tmp_path, token: str = ""):
    return NS(staging_root=tmp_path, console=NS(token=token),
              review=NS(tunnel_enabled=False, base_url=""))


def test_persist_writes_token_into_config(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("console:\n  host: 0.0.0.0\n", encoding="utf-8")
    (tmp_path / "console_token.txt").write_text("T0KEN", encoding="utf-8")

    token = console_launcher.persist_token(_cfg(tmp_path), config)

    assert token == "T0KEN"
    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert data["console"]["token"] == "T0KEN"


def test_persist_keeps_token_already_in_config(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("console:\n  token: FIXED\n", encoding="utf-8")

    assert console_launcher.persist_token(_cfg(tmp_path, token="FIXED"), config) == "FIXED"
    assert not list(tmp_path.glob("config.yaml.bak-*")), "已有口令时不该改写配置"


def test_persist_without_config_still_returns_token(tmp_path):
    (tmp_path / "console_token.txt").write_text("T0KEN", encoding="utf-8")

    assert console_launcher.persist_token(_cfg(tmp_path), tmp_path / "none.yaml") == "T0KEN"


def test_accept_token_falls_back_to_token_file(tmp_path):
    """控制台缓存的是旧口令，文件里已是新口令：拿新链接进来应该被接受。"""
    server = NS(cfg=_cfg(tmp_path), token="OLD", require_token=True)
    (tmp_path / "console_token.txt").write_text("NEW", encoding="utf-8")

    assert _accept_token(server, "OLD") is True
    assert _accept_token(server, "NEW") is True
    assert server.token == "NEW", "接受新口令后要换用它，后续请求不再读文件"
    assert _accept_token(server, "WRONG") is False
