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


def test_markdown_image_url_is_downloaded_when_out_is_empty(tmp_path, monkeypatch):
    """CLI 只返回 [Image](url) 不落盘时，应下载到 out/ 而不是误判 no_products。"""
    out = tmp_path / "out"
    out.mkdir()
    seen = []

    def fetch(url, dest_dir):
        seen.append((url, Path(dest_dir)))
        dest = Path(dest_dir) / "成品图.png"
        dest.write_bytes(b"png")
        return dest

    output = (
        '{"type":"session","session_id":"1"}\n'
        'Seedream 图生图已完成\n'
        '[Image](https://p3-flow-imagex-sign.byteimg.com/rc_gen_image/a.png?x=1&y=2)'
    )
    result = run_task(tmp_path, "prompt", _cfg(0),
                      exec_fn=lambda *a, **k: (0, output),
                      sleep_fn=lambda _: None, fetch_fn=fetch)

    assert result.ok and result.error is None
    assert result.products[0].name == "成品图.png"
    assert seen and seen[0][0].startswith("https://p3-flow-imagex-sign.byteimg.com/")
    assert seen[0][1] == out


def test_non_cdn_image_url_is_not_downloaded(tmp_path):
    called = []
    out = tmp_path / "out"
    out.mkdir()

    def fetch(url, dest_dir):
        called.append(url)
        return Path(dest_dir) / "x.png"

    output = "[Image](https://evil.example.com/a.png)"
    result = run_task(tmp_path, "prompt", _cfg(0),
                      exec_fn=lambda *a, **k: (0, output),
                      sleep_fn=lambda _: None, fetch_fn=fetch)

    assert not result.ok and result.error == "no_products"
    assert called == []


def test_service_unavailable_retried_until_success(tmp_path: Path):
    """共享服务连接超时属暂时故障：等待后重试，恢复后继续成功。"""
    out = tmp_path / "out"
    out.mkdir()
    (out / "a.png").write_bytes(b"png")
    sleeps: list[float] = []

    exec_, calls = _exec_returning(
        (3, "service_unavailable: 连接共享服务超时，请稍后重试"),
        (3, "service_unavailable: 连接共享服务超时，请稍后重试"),
        (0, "done"),
    )
    result = run_task(tmp_path, "prompt", _cfg(4), exec_fn=exec_,
                      sleep_fn=sleeps.append)

    assert result.ok and result.error is None
    assert result.attempts == 3
    assert len(calls) == 3
    assert len(sleeps) == 2


def test_service_unavailable_gives_up_after_retries_and_keeps_reason(tmp_path: Path):
    """只有中文超时提示也应识别为暂时故障；耗尽重试后带上真实原因。"""
    exec_, calls = _exec_returning((3, "连接共享服务超时，请稍后重试"))
    result = run_task(tmp_path, "prompt", _cfg(2), exec_fn=exec_,
                      sleep_fn=lambda _: None)

    assert (result.ok, result.error) == (False, "service_unavailable")
    assert result.attempts == 3
    assert len(calls) == 3
    assert "连接共享服务超时" in result.detail


def test_crashed_not_retried_and_keeps_output_detail(tmp_path: Path):
    """真正的崩溃不重试，但保留输出首行便于排查。"""
    exec_, calls = _exec_returning((1, "fatal boom\nstack trace"))
    result = run_task(tmp_path, "prompt", _cfg(4), exec_fn=exec_,
                      sleep_fn=lambda _: None)

    assert (result.ok, result.error) == (False, "crashed")
    assert result.attempts == 1 and len(calls) == 1
    assert result.detail == "fatal boom"
