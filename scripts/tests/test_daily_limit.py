"""豆包每日出图上限：按本地自然日统计真实调用次数，达到上限后不再发起新的调用。"""

import threading
from datetime import datetime
from pathlib import Path

from pipeline.config import DoubaoConfig
from pipeline.doubao import DailyLimit, daily_key, run_task


def _cfg() -> DoubaoConfig:
    return DoubaoConfig(cli="doubao.cmd", timeout_seconds=900, occupied_retries=0,
                        occupied_retry_delay=0, kill_gui=False, kill_image="",
                        work_max_edge=2000, daily_task_limit=100)


def _limit(path: Path, limit: int = 100) -> DailyLimit:
    return DailyLimit(path, limit=limit, day_fn=lambda now: "20261212")


def _ok_exec(calls: list):
    def exec_(cmd, cwd, timeout, stdin_text=None):
        calls.append(1)
        (Path(cwd) / "out").mkdir(exist_ok=True)
        (Path(cwd) / "out" / "a.png").write_bytes(b"png")
        return 0, "done"

    return exec_


def test_each_real_call_takes_one_slot(tmp_path):
    """每次真实 exec 占 1 个额度；占用、无产物的重试同样消耗。"""
    calls: list = []
    limit = _limit(tmp_path / "daily.json")

    for _ in range(2):
        result = run_task(tmp_path, "prompt", _cfg(), exec_fn=_ok_exec(calls),
                          sleep_fn=lambda _: None, limit=limit)
        assert result.ok

    assert len(calls) == 2
    assert limit.used() == 2


def test_no_call_once_limit_reached(tmp_path):
    """达到上限后不再调用豆包，返回 daily_limit。"""
    calls: list = []
    limit = _limit(tmp_path / "daily.json", limit=2)
    for _ in range(2):
        assert run_task(tmp_path, "p", _cfg(), exec_fn=_ok_exec(calls),
                        sleep_fn=lambda _: None, limit=limit).ok

    result = run_task(tmp_path, "p", _cfg(), exec_fn=_ok_exec(calls),
                      sleep_fn=lambda _: None, limit=limit)

    assert (result.ok, result.error) == (False, "daily_limit")
    assert len(calls) == 2


def test_limit_resets_next_day(tmp_path):
    """计数按本地自然日归档：新的一天从 0 开始。"""
    day = {"key": "20261212"}
    limit = DailyLimit(tmp_path / "daily.json", limit=2, day_fn=lambda now: day["key"])
    assert limit.take() and limit.take()
    assert limit.reached()

    day["key"] = "20261213"

    assert not limit.reached()
    assert limit.used() == 0


def test_concurrent_workers_never_exceed_limit(tmp_path):
    """并发生图的多个线程同时取号，总数不能超过上限。"""
    limit = _limit(tmp_path / "daily.json", limit=50)
    got: list = []

    def worker():
        for _ in range(20):
            if limit.take():
                got.append(1)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(got) == 50
    assert limit.used() == 50


def test_day_key_is_local_calendar_day():
    """日键取本地自然日：输入是编排器口径的本地时钟秒（time.time() - time.timezone）。"""
    local_noon = datetime(2026, 12, 13, 12, 0).timestamp()
    assert daily_key(local_noon) == "20261213"
    assert daily_key(local_noon + 13 * 3600) == "20261214"  # 次日凌晨 1 点
