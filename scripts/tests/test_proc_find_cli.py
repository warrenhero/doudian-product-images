import os

from pipeline import proc


def test_windows_prefers_cmd_over_extensionless_shim(tmp_path, monkeypatch):
    """npm 同时生成无扩展名 sh 脚本与 .cmd；Windows 上必须选可执行的 .cmd。"""
    (tmp_path / "doubao").write_text("#!/bin/sh\n", encoding="utf-8")
    (tmp_path / "doubao.cmd").write_text("@echo off\n", encoding="utf-8")
    (tmp_path / "empty").mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(proc, "_extra_cli_dirs", lambda: [tmp_path])
    monkeypatch.setattr(proc.os, "name", "nt")

    found = proc.find_cli("doubao")

    assert found is not None
    assert found.endswith("doubao.cmd")
