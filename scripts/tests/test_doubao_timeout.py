import sys
import time

from pipeline.doubao import _default_exec


def test_timeout_kills_tree_without_waiting_for_grandchild(tmp_path):
    """子进程派生的孙进程会继承输出管道；超时后必须立即返回，不能等它退出。"""
    script = (
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'])\n"
        "time.sleep(20)\n"
    )
    started = time.monotonic()
    code, output = _default_exec([sys.executable, "-c", script], tmp_path, 1)
    elapsed = time.monotonic() - started

    assert (code, output) == (124, "timeout")
    assert elapsed < 10, f"超时后仍阻塞了 {elapsed:.1f}s"


def test_normal_output_returned(tmp_path):
    code, output = _default_exec(
        [sys.executable, "-c", "import sys; print('hi'); sys.stderr.write('err')"],
        tmp_path, 10)
    assert code == 0
    assert "hi" in output and "err" in output
