from pathlib import Path

import yaml

from pipeline import workspace

TEMPLATE = Path(__file__).resolve().parents[2] / "assets" / "config.yaml"


def test_requirements_is_ascii():
    """pip 在中文 Windows 上按 GBK 读 requirements，非 ASCII 注释会直接报错。"""
    req = Path(__file__).resolve().parents[1] / "requirements.txt"

    assert all(byte < 128 for byte in req.read_bytes())


def test_patch_config_text_replaces_three_paths():
    text = workspace._patch_config_text(
        TEMPLATE.read_text(encoding="utf-8"),
        r"D:\ws\商品素材库", r"D:\ws\.tmp\p1b\staging", r"D:\ws\_参考图库")

    data = yaml.safe_load(text)

    assert data["watch"]["root"] == "D:/ws/商品素材库"
    assert data["staging"]["root"] == "D:/ws/.tmp/p1b/staging"
    assert data["reference"]["archive_root"] == "D:/ws/_参考图库"


def test_write_config_falls_back_without_yaml(tmp_path, monkeypatch):
    monkeypatch.setitem(__import__("sys").modules, "yaml", None)
    result = workspace.BootstrapResult(root=tmp_path)

    path = workspace._write_config(tmp_path, result)

    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert result.config_path == path
    assert data["watch"]["root"] == (tmp_path / "商品素材库").as_posix()


def test_check_tools_finds_lark_outside_path(monkeypatch):
    """npx 装的 lark-cli 在 ~/.lark-cli/bin，没重开窗口时不在 PATH，也要能识别。"""
    monkeypatch.setattr(
        workspace, "find_cli",
        lambda name: r"C:\Users\x\.lark-cli\bin\lark-cli.exe"
        if name == "lark-cli" else None,
    )

    assert workspace.check_tools() == {
        "lark": r"C:\Users\x\.lark-cli\bin\lark-cli.exe",
    }


def test_template_has_no_hardcoded_absolute_paths():
    """模板里不许写死本机路径：交付后它会被当成用户配置的来源。"""
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    paths = [data["watch"]["root"], data["staging"]["root"],
             data["reference"]["archive_root"]]

    for value in paths:
        assert not Path(value).is_absolute(), value
        assert ":" not in value and not value.startswith(("/", "\\")), value


def test_template_disables_daily_limit_by_default():
    """默认每天出图次数不限制；需要限额时由工作区把 daily_task_limit 设为正整数。"""
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))

    assert data["doubao"]["daily_task_limit"] == 0


def test_default_config_path_is_workspace_config(tmp_path, monkeypatch):
    monkeypatch.setenv(workspace.WORKSPACE_ENV, str(tmp_path))

    assert workspace.default_config_path() == tmp_path.resolve() / "config.yaml"


def test_entry_points_do_not_read_template_as_config():
    """run / review_server / restart_console 不得把 assets/config.yaml 当运行配置。"""
    scripts = Path(__file__).resolve().parents[1]
    for name in ("run.py", "review_server.py", "restart_console.py"):
        text = (scripts / name).read_text(encoding="utf-8")
        assert '"assets" / "config.yaml"' not in text, name
