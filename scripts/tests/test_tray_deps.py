"""托盘依赖 pystray 必须参与安装与自检，否则缺库时控制台正常但托盘永远不显示。"""

from __future__ import annotations

from pipeline import envcheck, workspace


def test_windows_install_dependency_probe_includes_pystray():
    assert "pystray" in workspace._import_check("win32")
    assert "pystray" not in workspace._import_check("linux")


def test_envcheck_requires_pystray_on_windows_only():
    win = envcheck.required_modules("win32")
    linux = envcheck.required_modules("linux")
    assert "pystray" in win and "pystray" not in linux
    assert set(envcheck.REQUIRED_MODULES).issubset(set(win))
    assert "pystray" in envcheck.MODULE_LABELS
