"""双击「启动控制台」兼容入口：转发到统一的 lifecycle.start。"""

from __future__ import annotations

import start_console
from pipeline import lifecycle


def test_start_console_forwards_to_lifecycle(monkeypatch, tmp_path):
    calls = {}
    config = tmp_path / "config.yaml"
    config.write_text("console: {}\n", encoding="utf-8")

    def fake_start(path, **kwargs):
        calls.update(path=path, **kwargs)
        return 0, "http://127.0.0.1:8765/?token=T"

    monkeypatch.setattr(lifecycle, "start", fake_start)

    assert start_console.main(["--config", str(config), "--no-tray"]) == 0
    assert calls["path"] == config.resolve()
    assert calls["open_browser"] is True and calls["no_tray"] is True


def test_start_console_propagates_failure(monkeypatch, tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("console: {}\n", encoding="utf-8")
    monkeypatch.setattr(lifecycle, "start", lambda path, **kw: (1, ""))

    assert start_console.main(["--config", str(config)]) == 1
