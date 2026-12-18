"""去品牌命名：入口、环境变量、内部标识不再包含旧品牌词。"""

from pathlib import Path

from pipeline import proc, workspace

SCRIPT_DIR = Path(__file__).resolve().parents[1]
ROOT = SCRIPT_DIR.parent


def test_no_legacy_env_or_entry_names_in_active_files():
    files = [ROOT / "app.bat", ROOT / "安装.bat", ROOT / "启动控制台.bat",
             ROOT / "重启控制台.bat", SCRIPT_DIR / "app.py",
             SCRIPT_DIR / "supervisor.py", SCRIPT_DIR / "pipeline" / "workspace.py",
             SCRIPT_DIR / "pipeline" / "console_server.py",
             SCRIPT_DIR / "pipeline" / "logging_setup.py",
             SCRIPT_DIR / "pipeline" / "tray.py"]
    for path in files:
        assert path.is_file(), path
        text = path.read_text(encoding="utf-8")
        for bad in ("ANGE_", "scripts\\ange.py", "scripts/ange.py", "ange.bat",
                    "ange_console", "ange-console", "ange-tray"):
            assert bad not in text, f"{path} 仍含 {bad}"


def test_workspace_env_is_generic(monkeypatch, tmp_path):
    monkeypatch.setenv("PRODUCT_IMAGE_WORKSPACE", str(tmp_path))
    assert workspace.default_root() == tmp_path.resolve()


def test_legacy_node_dir_still_found(tmp_path):
    old = tmp_path / "ange_node" / "node"
    old.mkdir(parents=True)
    (old / "node.exe").write_bytes(b"")
    dirs = proc.portable_node_dirs(tmp_path)
    assert dirs[0] == tmp_path / "product_image_node" / "node"
    assert old in dirs
