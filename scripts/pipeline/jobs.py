"""控制台后台命令任务：登录/退出/状态等可能阻塞的 CLI 放在线程里跑。

HTTP 请求只返回 job_id，前端轮询 ``/api/jobs/<id>`` 读取增量输出。输出按原样
保留（含链接与二维码文本），最多缓存 200 KB。命令一律由服务端白名单构造，
不接受前端传入的可执行文件或参数。
"""

import codecs
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Callable

from pipeline.proc import no_window

MAX_OUTPUT = 200_000
MAX_JOBS = 40
MAX_QR_BYTES = 5 * 1024 * 1024
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# doubao login --qr=png 会把临时二维码图片路径打印到输出里；只取真实存在的图片文件。
_IMAGE_PATH = re.compile(
    r"(?:[A-Za-z]:[\\/](?:[^<>:\"|?*\r\n]+[\\/])*[^<>:\"|?*\r\n]+\.(?:png|jpe?g))"
    r"|(?:/(?:[^\s\"'<>]+/)*[^\s\"'<>]+\.(?:png|jpe?g))",
    re.IGNORECASE,
)


class JobManager:
    def __init__(self, *, clock=time.time):
        self.clock = clock
        self._lock = threading.RLock()
        self._jobs: OrderedDict[str, dict] = OrderedDict()
        self._callbacks: dict[str, Callable[[int], None]] = {}

    def start(self, kind: str, command: list[str], *, cwd=None,
              timeout: float | None = None,
              on_done: Callable[[int], None] | None = None) -> str:
        job_id = secrets.token_urlsafe(6)
        job = {
            "id": job_id,
            "kind": kind,
            "command": list(command),
            "status": "running",
            "output": "",
            "started_at": self.clock(),
            "finished_at": None,
            "returncode": None,
            "qr_path": "",
        }
        with self._lock:
            self._jobs[job_id] = job
            if on_done is not None:
                self._callbacks[job_id] = on_done
            while len(self._jobs) > MAX_JOBS:
                old_id, _old = self._jobs.popitem(last=False)
                self._callbacks.pop(old_id, None)
        threading.Thread(target=self._run, args=(job_id, command, cwd, timeout),
                         name=f"job-{kind}-{job_id}", daemon=True).start()
        return job_id

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            return {**job, "output": job["output"]}

    def qr_file(self, job_id: str) -> Path | None:
        """登录任务识别到的二维码图片；文件不存在或不是图片时返回 None。"""
        with self._lock:
            job = self._jobs.get(job_id)
            raw = job.get("qr_path") if job else ""
        if not raw:
            return None
        path = Path(raw)
        try:
            if (not path.is_file()
                    or path.suffix.lower() not in (".png", ".jpg", ".jpeg")
                    or path.stat().st_size > MAX_QR_BYTES):
                return None
        except OSError:
            return None
        return path

    def _find_qr(self, job_id: str, text: str) -> None:
        """从登录输出里找第一张真实存在的图片路径，记到任务上供前端展示。"""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.get("qr_path"):
                return
        clean = _ANSI.sub("", text)
        for match in _IMAGE_PATH.finditer(clean):
            path = Path(match.group(0).strip())
            try:
                if path.is_file() and path.stat().st_size <= MAX_QR_BYTES:
                    with self._lock:
                        if job_id in self._jobs:
                            self._jobs[job_id]["qr_path"] = str(path)
                    return
            except OSError:
                continue

    def _append(self, job_id: str, text: str) -> None:
        if not text:
            return
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job["output"] = (job["output"] + text)[-MAX_OUTPUT:]
            tail = job["output"][-8000:]
        self._find_qr(job_id, tail)

    def _finish(self, job_id: str, returncode: int | None, error: str = "") -> None:
        callback = None
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            if error:
                job["output"] = (job["output"] + error)[-MAX_OUTPUT:]
            job["returncode"] = returncode
            job["finished_at"] = self.clock()
            job["status"] = "succeeded" if returncode == 0 else "failed"
            callback = self._callbacks.pop(job_id, None)
        if callback is not None:
            try:
                callback(returncode if returncode is not None else -1)
            except Exception:
                pass

    def _run(self, job_id: str, command: list[str], cwd, timeout: float | None) -> None:
        flags = no_window(subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
        # 任务输出统一按 UTF-8 解码；让子进程 Python 也用 UTF-8 写管道，避免 GBK 编码错误
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        try:
            proc = subprocess.Popen(
                command, cwd=cwd, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                bufsize=0, creationflags=flags, close_fds=True, env=env,
            )
        except OSError as exc:
            self._finish(job_id, None, f"无法启动命令：{exc}\n")
            return

        timed_out = threading.Event()

        def on_timeout() -> None:
            timed_out.set()
            try:
                proc.kill()
            except OSError:
                pass

        timer = None
        if timeout and timeout > 0:
            timer = threading.Timer(timeout, on_timeout)
            timer.daemon = True
            timer.start()

        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        try:
            assert proc.stdout is not None
            fd = proc.stdout.fileno()
            while True:
                chunk = os.read(fd, 4096)  # 原始管道：有数据即返回，进程退出后读到 EOF
                if not chunk:
                    break
                self._append(job_id, decoder.decode(chunk))
            self._append(job_id, decoder.decode(b"", final=True))
        except Exception as exc:  # 读取异常也要结束任务，不能让前端一直轮询 running
            self._append(job_id, f"\n读取输出失败：{type(exc).__name__}: {exc}\n")
        finally:
            if timer is not None:
                timer.cancel()
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except OSError:
                pass

        returncode = proc.wait()
        if timed_out.is_set():
            self._finish(job_id, -1, f"\n[任务超过 {timeout:g} 秒，已终止]\n")
        else:
            self._finish(job_id, returncode)

    def shutdown(self) -> None:
        """不主动杀死登录进程；线程均为 daemon，控制台退出后子进程自行结束。"""
        sys.stderr.flush()
