"""重复双击「启动控制台」时，控制台已在运行就直接打开页面，而不是报端口占用。"""

from __future__ import annotations

import console_url


def _stub(monkeypatch, tmp_path, running: bool):
    config = tmp_path / "config.yaml"
    config.write_text("console: {}\n", encoding="utf-8")
    opened: list[tuple[str, int]] = []
    probes: list[str] = []

    monkeypatch.setattr("pipeline.config.load_config", lambda path: object())
    monkeypatch.setattr("pipeline.config.resolve_paths", lambda cfg, root: cfg)
    monkeypatch.setattr("pipeline.console_launcher.access_url",
                        lambda cfg: "http://127.0.0.1:8765/?token=T")
    monkeypatch.setattr("pipeline.console_launcher.probe_urls",
                        lambda cfg: ["http://127.0.0.1:8765"])
    monkeypatch.setattr("pipeline.console_launcher.is_up",
                        lambda url, timeout=1.0: probes.append(url) or running)
    monkeypatch.setattr(
        "pipeline.console_launcher.open_page",
        lambda url, marker, cooldown=600: opened.append((url, cooldown)) or True)
    return config, opened, probes


def test_open_flag_opens_page_when_console_running(monkeypatch, tmp_path):
    config, opened, probes = _stub(monkeypatch, tmp_path, running=True)

    rc = console_url.main(["--config", str(config), "--open"])

    assert rc == 2  # 告诉 .bat「已经在跑，别再起一个」
    assert probes, "应探测过一次"
    assert opened and opened[0][1] == 0, "手动点击应立刻打开，不受冷却限制"


def test_open_flag_starts_normally_when_console_down(monkeypatch, tmp_path):
    config, opened, _ = _stub(monkeypatch, tmp_path, running=False)

    rc = console_url.main(["--config", str(config), "--open"])

    assert rc == 0
    assert opened == []


def test_plain_call_never_touches_browser(monkeypatch, tmp_path, capsys):
    config, opened, probes = _stub(monkeypatch, tmp_path, running=True)

    rc = console_url.main(["--config", str(config)])

    assert rc == 0
    assert opened == [] and probes == []
    assert "http://127.0.0.1:8765/?token=T" in capsys.readouterr().out
