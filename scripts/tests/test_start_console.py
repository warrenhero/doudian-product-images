"""双击「启动控制台」：后台拉起、不占窗口；已在跑就直接开页面。"""

from __future__ import annotations

import start_console


def _stub(monkeypatch, tmp_path, *, running: bool, becomes_up: bool = True):
    config = tmp_path / "config.yaml"
    config.write_text("console: {}\n", encoding="utf-8")
    state = {"up": running}
    opened: list[tuple[str, int]] = []
    spawned: list[object] = []

    monkeypatch.setattr(start_console, "START_TIMEOUT", 0.1)
    monkeypatch.setattr(start_console, "load_config", lambda path: object())
    monkeypatch.setattr(start_console, "resolve_paths", lambda cfg, root: cfg)
    monkeypatch.setattr("pipeline.console_launcher.access_url",
                        lambda cfg: "http://127.0.0.1:8765/?token=T")
    monkeypatch.setattr("pipeline.console_launcher.probe_urls",
                        lambda cfg: ["http://127.0.0.1:8765"])
    monkeypatch.setattr("pipeline.console_launcher.is_up",
                        lambda url, timeout=1.0: state["up"])
    monkeypatch.setattr(
        "pipeline.console_launcher.open_page",
        lambda url, marker, cooldown=600: opened.append((url, cooldown)) or True)

    def fake_spawn(cfg, path):
        spawned.append(path)
        state["up"] = becomes_up
        return tmp_path / "console.log"

    monkeypatch.setattr(start_console, "_spawn", fake_spawn)
    return config, opened, spawned


def test_running_console_just_opens_page(monkeypatch, tmp_path):
    config, opened, spawned = _stub(monkeypatch, tmp_path, running=True)

    assert start_console.main(["--config", str(config)]) == 0
    assert spawned == [], "控制台已在跑，不该再起一个进程"
    assert opened and opened[0][1] == 0


def test_starts_in_background_then_opens_page(monkeypatch, tmp_path):
    config, opened, spawned = _stub(monkeypatch, tmp_path, running=False)

    assert start_console.main(["--config", str(config)]) == 0
    assert len(spawned) == 1
    assert opened, "后台启动成功后要用带口令的链接打开页面"


def test_reports_log_path_when_start_fails(monkeypatch, tmp_path, capsys):
    config, opened, spawned = _stub(monkeypatch, tmp_path, running=False,
                                    becomes_up=False)

    assert start_console.main(["--config", str(config)]) == 1
    assert opened == []
    assert "console.log" in capsys.readouterr().out
