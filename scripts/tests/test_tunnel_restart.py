"""公网隧道掉线自动重连：进程退出后按退避重新拉起，并更新地址文件。"""

from types import SimpleNamespace

import tunnel


def _patch(monkeypatch, tmp_path, runner):
    monkeypatch.setattr(tunnel, "load_config", lambda path: SimpleNamespace(
        staging_root=tmp_path, review=SimpleNamespace(port=8765)))
    monkeypatch.setattr(tunnel, "resolve_paths", lambda cfg: cfg)
    monkeypatch.setattr(tunnel, "public_url_file",
                        lambda cfg: tmp_path / "review_public_url.txt")
    monkeypatch.setattr(tunnel, "run_provider", runner)


def test_restarts_after_disconnect_with_backoff(tmp_path, monkeypatch):
    outcomes = iter([("https://a.tunnelmole.net", 0), ("", 1), ("", 1)])
    calls, sleeps = [], []

    def runner(cmd, provider, out_file):
        calls.append(1)
        try:
            return next(outcomes)
        except StopIteration:
            raise KeyboardInterrupt

    _patch(monkeypatch, tmp_path, runner)
    monkeypatch.setattr(tunnel.time, "sleep", lambda seconds: sleeps.append(seconds))

    assert tunnel.main(["--config", str(tmp_path / "config.yaml")]) == 0
    assert len(calls) == 4
    # 拿到过地址后按最短间隔重连；连续拿不到地址时翻倍退避
    assert sleeps == [tunnel.RESTART_DELAY, tunnel.RESTART_DELAY, tunnel.RESTART_DELAY * 2]


def test_launch_failure_returns_without_retrying(tmp_path, monkeypatch):
    monkeypatch.setattr(tunnel, "load_config", lambda path: SimpleNamespace(
        staging_root=tmp_path, review=SimpleNamespace(port=8765)))
    monkeypatch.setattr(tunnel, "resolve_paths", lambda cfg: cfg)
    monkeypatch.setattr(tunnel, "public_url_file",
                        lambda cfg: tmp_path / "review_public_url.txt")

    def runner(cmd, provider, out_file):
        raise OSError("npx not found")

    monkeypatch.setattr(tunnel, "run_provider", runner)

    assert tunnel.main(["--config", str(tmp_path / "config.yaml")]) == 1


def test_clear_url_only_removes_own_address(tmp_path):
    out = tmp_path / "review_public_url.txt"
    out.write_text("https://new.tunnelmole.net\n", encoding="utf-8")

    tunnel._clear_url(out, "https://old.tunnelmole.net")
    assert out.exists()

    tunnel._clear_url(out, "https://new.tunnelmole.net")
    assert not out.exists()
