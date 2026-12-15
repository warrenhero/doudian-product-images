import lark_login


def test_needs_init_detects_not_configured():
    assert lark_login._needs_init('{"error": {"subtype": "not_configured"}}')
    assert lark_login._needs_init("Error: not configured")
    assert not lark_login._needs_init('{"appId": "cli_x"}')


def test_main_runs_config_init_when_unconfigured(monkeypatch):
    calls = []
    shows = [(1, '{"subtype": "not_configured"}'), (0, '{"appId": "cli_x"}')]

    def fake_run(cmd, timeout):
        calls.append(cmd)
        if cmd[1:3] == ["config", "show"]:
            return shows.pop(0)
        return 0, "{}"

    def fake_stream(cmd):
        calls.append(cmd)
        return 0, "ok"

    monkeypatch.setattr(lark_login, "_run", fake_run)
    monkeypatch.setattr(lark_login, "_stream", fake_stream)

    assert lark_login.main(["--cli", "lark-cli"]) == 0
    assert calls[0] == ["lark-cli", "config", "show"]
    assert calls[1] == ["lark-cli", "config", "init", "--new"]
    assert calls[2] == ["lark-cli", "config", "show"]
    assert calls[3] == ["lark-cli", "auth", "login"]


def test_main_fails_when_init_does_not_take_effect(monkeypatch):
    def fake_run(cmd, timeout):
        return 1, '{"subtype": "not_configured"}'

    def fake_stream(cmd):
        return 0, "ok"

    monkeypatch.setattr(lark_login, "_run", fake_run)
    monkeypatch.setattr(lark_login, "_stream", fake_stream)

    assert lark_login.main(["--cli", "lark-cli"]) == 1


def test_login_creates_review_group_when_config_given(monkeypatch, tmp_path):
    """登录成功后补建审核群，避免装完 lark-cli 但 chat_id 一直为空。"""
    monkeypatch.setattr(lark_login, "_run", lambda cmd, timeout: (0, "{}"))
    monkeypatch.setattr(lark_login, "_stream", lambda cmd: (0, "ok"))

    from pipeline import workspace
    calls = []
    monkeypatch.setattr(workspace, "create_review_group",
                        lambda path, python=None: calls.append(path) or "已创建审核群")

    config = tmp_path / "config.yaml"
    config.write_text("feishu: {chat_id: ''}\n", encoding="utf-8")

    assert lark_login.main(["--cli", "lark-cli", "--config", str(config)]) == 0
    assert calls == [config]
