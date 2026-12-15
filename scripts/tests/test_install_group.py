import install_all
from pipeline import workspace


def test_install_creates_group_after_lark_is_ready(monkeypatch, tmp_path):
    """lark-cli 在第 4 步才装好，建群必须在它之后补一次，否则 chat_id 一直为空。"""
    config = tmp_path / "config.yaml"
    result = workspace.BootstrapResult(root=tmp_path, config_path=config,
                                       python=tmp_path / "python.exe", deps_ok=True)
    calls = []

    monkeypatch.setattr(install_all.workspace, "ensure_workspace",
                        lambda root, install_deps=True: result)
    monkeypatch.setattr(install_all.install_cli, "ensure_node", lambda report: None)
    monkeypatch.setattr(install_all.install_cli, "ensure_doubao", lambda report: None)
    monkeypatch.setattr(install_all.install_cli, "ensure_lark", lambda report: None)
    monkeypatch.setattr(install_all.install_cli, "has", lambda name: True)
    monkeypatch.setattr(install_all.workspace, "create_review_group",
                        lambda path, python=None: calls.append((path, python)) or "已创建")

    assert install_all.main(["--root", str(tmp_path)]) == 0
    assert calls == [(config, result.python)]
