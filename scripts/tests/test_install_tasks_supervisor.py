"""计划任务注册脚本只起 supervisor，并用 pythonw 避免登录弹黑窗。"""

from __future__ import annotations

from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "install_tasks.ps1"


def _text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def test_task_runs_supervisor_with_pythonw():
    text = _text()
    assert "$SupervisorScript = Join-Path $ProjectRoot 'scripts\\supervisor.py'" in text
    assert "pythonw.exe" in text
    assert "-Execute $consoleExe" in text
    assert "-Exe $consoleExe" in text
    assert "supervisor.py" in text.split("if (-not $Apply)")[1] or "$SupervisorScript" in text


def test_task_does_not_launch_legacy_console_or_watchdog():
    text = _text()
    assert "scripts\\console.py" not in text
    assert "watchTrigger" not in text
    assert "watchSettings" not in text
    assert "-Repeating" not in text


def test_run_key_fallback_also_uses_supervisor():
    text = _text()
    lines = [line for line in text.splitlines() if "Add-RunEntry $TaskName" in line]
    assert lines and all("$SupervisorScript" in line for line in lines)


def test_task_registers_generic_console_name_and_cleans_legacy():
    text = _text()
    assert "$TaskName = 'ProductImageConsole'" in text
    assert "PRODUCT_IMAGE_WORKSPACE" in text
    assert "Unregister-ScheduledTask" in text and "AngeConsole" in text
