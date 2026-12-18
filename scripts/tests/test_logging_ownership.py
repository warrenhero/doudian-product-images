"""控制台日志由进程内 setup_logging 独占：非终端输出必须接管并走轮转、UTF-8、脱敏。"""

from __future__ import annotations

import logging
import sys
from types import SimpleNamespace

import console
from pipeline import logging_setup


class _Stream:
    def __init__(self, tty: bool):
        self._tty = tty
        self.parts: list[str] = []

    def isatty(self) -> bool:
        return self._tty

    def write(self, text: str) -> int:
        self.parts.append(text)
        return len(text)

    def flush(self) -> None:
        pass


def _cleanup(tmp_path) -> None:
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "baseFilename", "").startswith(str(tmp_path)):
            root.removeHandler(handler)
            handler.close()


def test_setup_logging_captures_non_tty_streams(tmp_path, monkeypatch):
    cfg = SimpleNamespace(staging_root=tmp_path / "staging", state_root=tmp_path / "state")
    fake_out, fake_err = _Stream(False), _Stream(False)
    monkeypatch.setattr(sys, "stdout", fake_out)
    monkeypatch.setattr(sys, "stderr", fake_err)
    try:
        logging_setup.setup_logging(cfg)
        assert sys.stdout is not fake_out, "非终端 stdout 应被接到统一日志"
        assert sys.stderr is not fake_err, "非终端 stderr 应被接到统一日志"
        print("hello?token=secret")
        sys.stderr.write("warn-token?token=secret2\n")
        for handler in logging.getLogger().handlers:
            handler.flush()
        content = (tmp_path / "state" / "console.log").read_text(encoding="utf-8")
        assert "hello?token=***" in content
        assert "warn-token?token=***" in content
        assert "secret" not in content
    finally:
        monkeypatch.undo()
        _cleanup(tmp_path)


def test_prepare_streams_attaches_logging_for_non_tty(tmp_path, monkeypatch):
    cfg = SimpleNamespace(staging_root=tmp_path / "staging", state_root=tmp_path / "state")
    fake_out, fake_err = _Stream(False), _Stream(False)
    monkeypatch.setattr(sys, "stdout", fake_out)
    monkeypatch.setattr(sys, "stderr", fake_err)
    try:
        console._prepare_streams(cfg)
        handlers = [h for h in logging.getLogger().handlers
                    if str(getattr(h, "baseFilename", "")).startswith(str(tmp_path))]
        assert handlers, "非终端启动应挂上轮转日志"
        print("from-console")
        for handler in handlers:
            handler.flush()
        content = (tmp_path / "state" / "console.log").read_text(encoding="utf-8")
        assert "from-console" in content
    finally:
        monkeypatch.undo()
        _cleanup(tmp_path)


def test_prepare_streams_captures_devnull_wrapper(tmp_path, monkeypatch):
    """pythonw 里重定向到 NUL 的流 isatty() 可能为 True，但它不是真实终端，仍须接管日志。"""
    import os

    cfg = SimpleNamespace(staging_root=tmp_path / "staging", state_root=tmp_path / "state")
    nul_out = open(os.devnull, "w")
    nul_err = open(os.devnull, "w")
    monkeypatch.setattr(sys, "stdout", nul_out)
    monkeypatch.setattr(sys, "stderr", nul_err)
    try:
        console._prepare_streams(cfg)
        assert sys.stdout is not nul_out, "NUL 流不是终端，应被接到统一日志"
        assert sys.stderr is not nul_err, "NUL 流不是终端，应被接到统一日志"
        handlers = [h for h in logging.getLogger().handlers
                    if str(getattr(h, "baseFilename", "")).startswith(str(tmp_path))]
        assert handlers
    finally:
        monkeypatch.undo()
        nul_out.close()
        nul_err.close()
        _cleanup(tmp_path)


def test_prepare_streams_leaves_interactive_terminal_alone(tmp_path, monkeypatch):
    cfg = SimpleNamespace(staging_root=tmp_path / "staging", state_root=tmp_path / "state")
    fake_out, fake_err = _Stream(True), _Stream(True)
    monkeypatch.setattr(sys, "stdout", fake_out)
    monkeypatch.setattr(sys, "stderr", fake_err)
    try:
        console._prepare_streams(cfg)
        assert sys.stdout is fake_out and sys.stderr is fake_err
        handlers = [h for h in logging.getLogger().handlers
                    if str(getattr(h, "baseFilename", "")).startswith(str(tmp_path))]
        assert not handlers
    finally:
        monkeypatch.undo()
        _cleanup(tmp_path)
