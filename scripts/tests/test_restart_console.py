"""重启入口：转发到统一的 lifecycle.restart（不再自己拼 HTTP 重启流程）。"""

import restart_console
from pipeline import lifecycle


def test_restart_console_forwards_config_and_wait(monkeypatch, tmp_path):
    calls = {}
    config = tmp_path / "config.yaml"
    config.write_text("console: {}\n", encoding="utf-8")

    def fake_restart(path, **kwargs):
        calls.update(path=path, **kwargs)
        return 0

    monkeypatch.setattr(lifecycle, "restart", fake_restart)

    assert restart_console.main(["--config", str(config), "--wait", "5"]) == 0
    assert calls["path"] == config.resolve() and calls["wait"] == 5.0


def test_restart_console_propagates_failure(monkeypatch, tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("console: {}\n", encoding="utf-8")
    monkeypatch.setattr(lifecycle, "restart", lambda path, **kw: 1)

    assert restart_console.main(["--config", str(config)]) == 1
