"""统一日志：控制台与重启脚本写入状态目录下的轮转日志。

后台（pythonw）没有终端流：stdout/stderr 为 None 时重定向到 logging 的流对象，
日志经 RotatingFileHandler 自动按大小轮转（console.log → console.log.1…）。
命令行启动时 stdout/stderr 正常，由 start_console.py 以追加方式重定向到同一文件。
"""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .sanitize import redact
from .state_paths import CONSOLE_LOG, state_file

MAX_BYTES = 2 * 1024 * 1024
BACKUP_COUNT = 3
_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"


class _RedactingFormatter(logging.Formatter):
    """统一在落盘前对口令脱敏，避免各调用点漏写。"""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


class _LogStream:
    """把 print/stderr 写入转成 logging 记录，保证走同一个轮转文件。"""

    def __init__(self, logger: logging.Logger, level: int = logging.INFO):
        self._logger = logger
        self._level = level

    def write(self, text: str) -> int:
        if not isinstance(text, str):
            text = str(text)
        for line in text.splitlines():
            if line.strip():
                self._logger.log(self._level, line.rstrip())
        return len(text)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False


def rotate_log(path: Path, limit: int = MAX_BYTES) -> None:
    """单文件轮转（保留 .1）：给命令行启动器在打开日志前调用，避免清理旧进程残留的大文件。"""
    path = Path(path)
    try:
        if path.exists() and path.stat().st_size > limit:
            path.replace(path.with_name(path.name + ".1"))
    except OSError:
        pass


def setup_logging(cfg, *, log_name: str = CONSOLE_LOG, max_bytes: int = MAX_BYTES,
                  backup_count: int = BACKUP_COUNT) -> logging.Logger:
    """给根 logger 挂上状态目录下的轮转文件；无控制台流时把 stdout/stderr 接进来。"""
    path = state_file(cfg, log_name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not any(isinstance(h, RotatingFileHandler) and Path(getattr(h, "baseFilename", "")) == path
               for h in root.handlers):
        handler = RotatingFileHandler(path, maxBytes=max_bytes, backupCount=backup_count,
                                      encoding="utf-8")
        handler.setFormatter(_RedactingFormatter(_FORMAT))
        root.addHandler(handler)
    logger = logging.getLogger("console")
    if sys.stdout is None:
        sys.stdout = _LogStream(logger)
    if sys.stderr is None:
        sys.stderr = _LogStream(logger, logging.WARNING)
    return logger
