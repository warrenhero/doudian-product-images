"""执行器跨进程互斥：控制台执行器与 run.py/run_once 不能同时处理同一状态库。"""

from __future__ import annotations

from datetime import time as clock_time
from types import SimpleNamespace

import pytest

from pipeline.exec_lock import ExecutionLock, ExecutorBusy
from pipeline.service_manager import ServiceManager


def test_lock_is_exclusive_until_released(tmp_path):
    path = tmp_path / "executor.lock"
    first = ExecutionLock(path)
    second = ExecutionLock(path)

    assert first.acquire() is True
    assert second.acquire() is False
    first.acquire()  # 同一实例重复获取幂等
    first.release()
    assert second.acquire() is True
    second.release()


def test_lock_context_manager_releases(tmp_path):
    path = tmp_path / "executor.lock"
    with ExecutionLock(path):
        assert ExecutionLock(path).acquire() is False
    assert ExecutionLock(path).acquire() is True


def _manager(tmp_path) -> ServiceManager:
    cfg = SimpleNamespace(
        staging_root=tmp_path,
        watch_root=tmp_path / "watch",
        settle_seconds=1,
        watch_layout="flat",
        input_dir="01_原始资料",
        prompts_root=None,
        state_root=tmp_path,
        service=SimpleNamespace(auto_enabled=False,
                                run_window=(clock_time(0, 0), clock_time(23, 59)),
                                scan_seconds=5),
    )
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    return ServiceManager(cfg, config, python="python", deps=object())


def test_service_manager_refuses_start_when_another_executor_holds_lock(tmp_path):
    held = ExecutionLock(tmp_path / "executor.lock")
    assert held.acquire()
    try:
        mgr = _manager(tmp_path)
        with pytest.raises(ExecutorBusy):
            mgr.start()
        assert mgr.status()["running"] is False
    finally:
        held.release()
