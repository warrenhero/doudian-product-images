"""跨进程执行器互斥锁。

控制台进程内执行器与 `scripts/run.py`（含 run_once）都会处理同一个状态库；
同一时刻只允许一个执行器持有锁，避免两款进程同时推进同一款商品。
"""

from __future__ import annotations

import os
from pathlib import Path


class ExecutorBusy(RuntimeError):
    """已有执行器在运行，当前进程不应再启动执行器。"""


def _lock_file(fh) -> None:
    if os.name == "nt":
        import msvcrt
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(fh) -> None:
    if os.name == "nt":
        import msvcrt
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fh, fcntl.LOCK_UN)


class ExecutionLock:
    """非阻塞独占文件锁；acquire() 返回 False 表示已被其他执行器占用。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._fh = None

    def acquire(self) -> bool:
        if self._fh is not None:
            return True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(self.path, "a+b")
        except OSError:
            return False
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
            _lock_file(fh)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        fh = self._fh
        if fh is None:
            return
        self._fh = None
        try:
            _unlock_file(fh)
        except OSError:
            pass
        finally:
            fh.close()

    def __enter__(self) -> "ExecutionLock":
        if not self.acquire():
            raise ExecutorBusy(f"已有执行器在运行（锁：{self.path}）")
        return self

    def __exit__(self, *exc) -> None:
        self.release()
