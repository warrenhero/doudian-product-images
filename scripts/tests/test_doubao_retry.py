from pathlib import Path

from pipeline.config import DoubaoConfig
from pipeline.doubao import run_task

TIMEOUT = (124, "timeout")


def _cfg(retries: int) -> DoubaoConfig:
    return DoubaoConfig(cli="doubao.cmd", timeout_seconds=900,
                        occupied_retries=retries, occupied_retry_delay=0,
                        kill_gui=False, kill_image="", work_max_edge=2000,
                        daily_task_limit=80, permission_mode="always_allow")


def _exec_returning(*results):
    calls = []

    def exec_(cmd, cwd, timeout, stdin_text=None):
        calls.append(timeout)
        return results[min(len(calls) - 1, len(results) - 1)]

    return exec_, calls


def test_timeout_retried_twice_then_gives_up(tmp_path: Path):
    """超时与占用共用重试额度：1 次 + 2 次重试后返回 timeout。"""
    exec_, calls = _exec_returning(TIMEOUT)
    result = run_task(tmp_path, "prompt", _cfg(2), exec_fn=exec_, sleep_fn=lambda _: None)

    assert (result.ok, result.error) == (False, "timeout")
    assert result.attempts == 3
    assert len(calls) == 3


def test_timeout_then_success(tmp_path: Path):
    """前两次超时，第三次成功仍算成功。"""
    out = tmp_path / "out"
    out.mkdir()
    (out / "a.png").write_bytes(b"png")

    exec_, calls = _exec_returning(TIMEOUT, TIMEOUT, (0, "done"))
    result = run_task(tmp_path, "prompt", _cfg(2), exec_fn=exec_, sleep_fn=lambda _: None)

    assert result.ok
    assert result.attempts == 3


def test_product_in_work_root_is_accepted(tmp_path: Path):
    """并发会话下 CLI 偶尔把图落在工作目录根层，不能误判 no_products。"""
    (tmp_path / "out").mkdir()
    (tmp_path / "平铺商品图.jpg").write_bytes(b"jpg")

    exec_, _ = _exec_returning((0, "done"))
    result = run_task(tmp_path, "prompt", _cfg(0), exec_fn=exec_, sleep_fn=lambda _: None)

    assert result.ok
    assert result.error is None
    assert result.products[0].name == "平铺商品图.jpg"
