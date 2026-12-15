from types import SimpleNamespace

import os

from pipeline.tunnel_manager import TunnelManager


def _manager(tmp_path, enabled=True):
    cfg = SimpleNamespace(
        staging_root=tmp_path,
        review=SimpleNamespace(tunnel_enabled=enabled, tunnel_provider="tunnelmole"),
    )
    return TunnelManager(cfg, tmp_path / "config.yaml")


def test_status_stopped_without_pid(tmp_path):
    status = _manager(tmp_path).status()

    assert status["running"] is False
    assert status["starting"] is False
    assert status["url"] == ""
    assert status["enabled"] is True
    assert status["provider"] == "tunnelmole"


def test_public_url_only_used_while_running(tmp_path):
    (tmp_path / "review_public_url.txt").write_text("https://x.tunnelmole.net\n",
                                                    encoding="utf-8")

    status = _manager(tmp_path).status()

    assert _manager(tmp_path).public_url() == "https://x.tunnelmole.net"
    # 没有存活进程时，残留地址不当作可用隧道
    assert status["running"] is False
    assert status["url"] == ""


def test_stop_clears_url_and_pid(tmp_path):
    (tmp_path / "tunnel.pid").write_text("999999", encoding="utf-8")
    (tmp_path / "review_public_url.txt").write_text("https://old\n", encoding="utf-8")

    status = _manager(tmp_path).stop()

    assert status["running"] is False
    assert not (tmp_path / "tunnel.pid").exists()
    assert not (tmp_path / "review_public_url.txt").exists()


def test_detail_skips_http_access_log_lines(tmp_path):
    """cloudflared 每次被访问都会往日志里追加请求行，状态说明不能显示这些。"""
    (tmp_path / "tunnel.pid").write_text(str(os.getpid()), encoding="utf-8")
    (tmp_path / "tunnel.log").write_text(
        "INF Starting tunnel\n"
        "INF Registered tunnel connection connIndex=0\n"
        "[200 OK] GET /api/service Mozilla/5.0 (Windows NT 10.0; Win64; x64)\n",
        encoding="utf-8",
    )

    status = _manager(tmp_path).status()

    assert status["detail"] == ""


def test_detail_keeps_error_lines(tmp_path):
    (tmp_path / "tunnel.pid").write_text(str(os.getpid()), encoding="utf-8")
    (tmp_path / "tunnel.log").write_text(
        "INF Starting tunnel\n"
        "ERR failed to start tunnel: port already in use\n"
        "[200 OK] GET /api/service Mozilla/5.0\n",
        encoding="utf-8",
    )

    status = _manager(tmp_path).status()

    assert status["detail"] == "ERR failed to start tunnel: port already in use"


def test_detail_skips_bare_error_names(tmp_path):
    """tunnelmole 顺带打印的 `AggregateError:` 和堆栈行没有上下文，不该占用状态说明。"""
    (tmp_path / "tunnel.pid").write_text(str(os.getpid()), encoding="utf-8")
    (tmp_path / "tunnel.log").write_text(
        "ERR failed to start tunnel: invalid provider\n"
        "AggregateError:\n"
        "    at process.processTicksAndRejections (node:internal/process/task_queues:95:5)\n",
        encoding="utf-8",
    )

    status = _manager(tmp_path).status()

    assert status["detail"] == "ERR failed to start tunnel: invalid provider"


def test_detail_empty_when_log_only_has_access_lines(tmp_path):
    (tmp_path / "tunnel.pid").write_text(str(os.getpid()), encoding="utf-8")
    (tmp_path / "tunnel.log").write_text(
        "[200 OK] GET /api/service Mozilla/5.0\n"
        "[200 OK] GET /api/health?force=1 Mozilla/5.0\n",
        encoding="utf-8",
    )

    status = _manager(tmp_path).status()

    assert status["detail"] == ""
