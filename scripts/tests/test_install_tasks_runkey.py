"""安装脚本写自启项时必须保护已有值。

回归背景：对已存在的 HKCU\\...\\Run 键执行 `New-Item -Path $RunKey -Force`
会把该键下所有值清空。脚本连续写 AngeConsole / AngeWatchdog 两条时，
第二次调用会抹掉第一条，表现为「安装日志显示写入成功，但重启后控制台不自启」。
"""

from __future__ import annotations

import re
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "install_tasks.ps1"


def _text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def test_new_item_on_run_key_is_guarded_by_test_path():
    text = _text()
    calls = [
        line.strip()
        for line in text.splitlines()
        if "New-Item" in line and "$RunKey" in line
    ]
    assert calls, "脚本里应有创建 Run 键的语句"
    for line in calls:
        assert line.startswith("if ("), f"New-Item 必须由 Test-Path 保护，实际：{line}"
        assert "Test-Path $RunKey" in line, f"缺少 Test-Path 判空，实际：{line}"


def test_no_force_recreate_outside_guard():
    """任何 -Force 重建 Run 键的写法都不能出现在条件之外。"""
    text = _text()
    for match in re.finditer(r"New-Item\s+-Path\s+\$RunKey\s+-Force", text):
        line_start = text.rfind("\n", 0, match.start()) + 1
        prefix = text[line_start : match.start()]
        assert "if (-not (Test-Path $RunKey))" in prefix or prefix.strip().startswith(
            "if"
        ), "New-Item -Force 必须包在 if 条件里"
