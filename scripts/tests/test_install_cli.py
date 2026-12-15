from pipeline import install_cli
from pipeline import proc


def test_ensure_doubao_repairs_broken_install(monkeypatch):
    """shim 在但跑不起来（包文件缺失）时，先卸载再重装。"""
    monkeypatch.setattr(install_cli, "find_cli",
                        lambda name: {"doubao": r"C:\npm\doubao.cmd",
                                      "npm": r"C:\npm\npm.cmd"}.get(name))
    calls = []
    state = {"version_fail": True}

    def run(cmd, timeout=900):
        calls.append(cmd)
        if "--version" in cmd:
            if state["version_fail"]:
                state["version_fail"] = False
                return 1, "MODULE_NOT_FOUND"
            return 0, "1.0"
        return 0, ""

    report = install_cli.CliReport()
    install_cli.ensure_doubao(report, run)

    assert report.installed == ["豆包 CLI"]
    assert any("uninstall" in call for call in calls)


def test_npm_log_tail_reads_debug_log(tmp_path):
    logs = tmp_path / "npm-cache" / "_logs"
    logs.mkdir(parents=True)
    log = logs / "x.log"
    log.write_text("head\nnpm error errno EPERM\n", encoding="utf-8")
    output = f"npm error ...\nnpm error A complete log of this run can be found in: {log}"

    assert "EPERM" in install_cli._npm_log_tail(output)


def test_find_cli_checks_portable_node_dir(monkeypatch, tmp_path):
    """便携 Node 的目录不在 PATH 里，也要能按 node / npm 找到带扩展名的文件。"""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    node = tmp_path / "ange_node" / "node"
    node.mkdir(parents=True)
    (node / "node.exe").write_bytes(b"")
    (node / "npm.cmd").write_text("")
    monkeypatch.setattr(proc.shutil, "which", lambda name: None)

    assert proc.find_cli("node").endswith("node.exe")
    assert proc.find_cli("npm").endswith("npm.cmd")


def test_ensure_lark_runs_resolved_npx(monkeypatch):
    """Windows 上 npx 只有 .CMD shim，必须传解析后的完整路径，不能传裸名。"""
    monkeypatch.setattr(install_cli, "find_cli",
                        lambda name: {"npx": r"C:\node\npx.CMD"}.get(name))
    monkeypatch.setattr(install_cli, "_lark_binary", lambda: None)
    calls = []

    def run(cmd, timeout=900):
        calls.append(cmd)
        return 1, "boom"

    install_cli.ensure_lark(install_cli.CliReport(), run)

    assert calls[0][0] == r"C:\node\npx.CMD"


def test_ensure_doubao_runs_resolved_npm(monkeypatch):
    def fake_find(name):
        return {"npm": r"C:\node\npm.CMD"}.get(name)

    monkeypatch.setattr(install_cli, "find_cli", fake_find)
    calls = []

    def run(cmd, timeout=900):
        calls.append(cmd)
        return 1, "boom"

    install_cli.ensure_doubao(install_cli.CliReport(), run)

    assert calls[0][0] == r"C:\node\npm.CMD"
    assert "install" in calls[0]
