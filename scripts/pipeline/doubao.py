"""豆包 CLI 调用层：精修与选图步骤访问豆包的唯一出口。

命令一律以参数列表传入（绝不拼接 shell 字符串），提示词中的空格、#、&
等字符不会被二次解释。失败分类对应 `RunResult.error`：

- ``occupied``：输出表明豆包客户端被占用（internal_error + 无法启动主任务）
- ``quota_exhausted``：输出含额度用尽标记（免费/付费额度耗尽，CLI 退出码仍为 0），不重试
- ``timeout``：默认 exec 在 TimeoutExpired 时返回 ``(124, "timeout")``，
  与占用共用重试额度（默认最多再重试 ``occupied_retries`` 次），仍超时才放弃
- ``service_unavailable``：豆包 CLI 共享服务连接超时（退出码 3），
  与占用共用重试额度，等待后重试；耗尽后返回该分类并附带输出首行
- ``crashed``：非零退出码且不是占用/共享服务超时（不重试，detail 保留输出首行）
- ``no_products``：命令成功但工作目录下没有 png/jpg 产物
  （CLI 偶发以退出码 0 返回「出了点问题，请稍后重试」，按此分类并按占用
  重试额度重试；并发会话下 CLI 偶尔把图落在工作目录根层而不是 ``out/``，
  收集产物时两处都认）
- ``daily_limit``：今天的调用次数已达 ``doubao.daily_task_limit``，没有发起调用
"""

import io
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from PIL import Image

from pipeline.config import DoubaoConfig
from pipeline.proc import no_window, resolve_cli

# exec_fn(cmd, cwd, timeout, stdin_text) -> (returncode, 合并后的输出)
ExecFn = Callable[..., tuple[int, str]]
# fetch_fn(url, out_dir) -> 下载后的本地图片路径
FetchFn = Callable[[str, Path], Path]
_MAX_IMAGE_BYTES = 60 * 1024 * 1024


@dataclass(frozen=True)
class RunResult:
    ok: bool
    products: list[Path]
    error: str | None
    elapsed_s: float
    attempts: int
    detail: str = ""


class DailyLimitReached(RuntimeError):
    """今天的出图次数已达 doubao.daily_task_limit；不是某张图的毛病，调用方应整款中止。"""


class DoubaoOccupied(RuntimeError):
    """豆包连续被占用、选图放弃；该款记 failed，原因 doubao_occupied，计入连续失败暂停。"""


def is_occupied(output: str) -> bool:
    """输出同时包含 internal_error 与 无法启动主任务 才算占用，缺一不算。

    两个标记同时出现才判定，避免日志里零散出现的单个关键词造成误判。
    """
    return "internal_error" in output and "无法启动主任务" in output


def is_service_unavailable(output: str) -> bool:
    """输出表明豆包 CLI 连接共享服务超时（退出码 3），属暂时故障。"""
    return "service_unavailable" in output or "连接共享服务超时" in output


def _error_detail(output: str, *keywords: str) -> str:
    """取输出中与故障相关的首行（优先包含关键字的行），截断后用于报错。"""
    lines = [line.strip() for line in (output or "").splitlines() if line.strip()]
    for keyword in keywords:
        for line in lines:
            if keyword in line:
                return line[:200]
    return lines[0][:200] if lines else ""


def is_quota_exhausted(output: str) -> bool:
    """输出来自豆包额度用尽提示（free_quota_exhausted / total_quota_limit）。

    CLI 此时仍以退出码 0 结束且不产出文件，重试十几秒不会恢复，必须直接上报。
    """
    return "free_quota_exhausted" in output or "total_quota_limit" in output


def _kill_tree(proc: subprocess.Popen) -> None:
    """终止进程树。doubao.cmd 会再拉起 node，只杀 cmd 会留下占着输出管道的孙进程。"""
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True, timeout=15, creationflags=no_window())
            return
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _default_exec(cmd: list[str], cwd: Path, timeout: int,
                  stdin_text: str | None = None) -> tuple[int, str]:
    """真实调用豆包 CLI；超时映射为 (124, "timeout")，stdout 与 stderr 合并。

    提示词经 stdin 传入（CLI 的 `-p -`）：Windows 上 doubao 是 .cmd 包装脚本，
    cmd.exe 会把参数中的换行当作命令分隔，多行提示词会被截断成第一行。

    超时后必须终止整棵进程树并立即返回：孙进程（node）会继承输出管道，
    若等管道排空，subprocess.communicate 会一直阻塞到豆包会话自己结束。
    """
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=no_window(),
        )
    except OSError as exc:
        return 127, str(exc)
    try:
        output, _ = proc.communicate(input=stdin_text, timeout=timeout)
        return proc.returncode, output or ""
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        sys.stderr.write(
            f"[{time.strftime('%H:%M:%S')}] 豆包调用超过 {timeout}s，已终止进程树：{cwd}\n")
        return 124, "timeout"
    finally:
        for stream in (proc.stdin, proc.stdout):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass


def _is_timeout(returncode: int, output: str) -> bool:
    """只有默认 exec 约定的 (124, "timeout") 才算超时，不重试。"""
    return returncode == 124 and output.strip() == "timeout"


def daily_key(now: float) -> str:
    """本地自然日键；now 为编排器口径的本地时钟秒（见 orchestrator.local_now）。"""
    return time.strftime("%Y%m%d", time.localtime(now))


class DailyLimit:
    """豆包每日出图上限：按本地自然日统计真实调用次数，达到上限后不再发起新调用。

    计数落盘在 limit_path，用文件锁串行化「读-判断-写」，同款内并发
    （doubao.parallel_tasks）与控制台/执行器多进程同时取号也不会超限。
    limit <= 0 表示不限制。
    """

    def __init__(self, limit_path: Path, limit: int, *, day_fn=daily_key,
                 now_fn: Callable[[], float] | None = None):
        self.path = Path(limit_path)
        self.limit = int(limit)
        self._day_fn = day_fn
        self._now_fn = now_fn or (lambda: time.time() - time.timezone)

    def _read(self) -> tuple[str, int]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return str(data.get("day") or ""), int(data.get("used") or 0)
        except (OSError, ValueError, TypeError):
            return "", 0

    def _load(self) -> tuple[str, int]:
        """取当前日键与已用次数；跨天后从 0 重新计数。"""
        day = self._day_fn(self._now_fn())
        saved_day, used = self._read()
        return day, (used if saved_day == day else 0)

    def take(self) -> bool:
        """占用一个额度并记 1 次；达到上限返回 False 且不计数。"""
        if self.limit <= 0:
            return True
        with FileLock(self.path.with_suffix(".lock")):
            day, used = self._load()
            if used >= self.limit:
                return False
            self.path.write_text(
                json.dumps({"day": day, "used": used + 1}), encoding="utf-8")
        return True

    def reached(self) -> bool:
        """今天的额度是否已用完。"""
        if self.limit <= 0:
            return False
        with FileLock(self.path.with_suffix(".lock")):
            return self._load()[1] >= self.limit

    def used(self) -> int:
        """今天已用的次数。"""
        with FileLock(self.path.with_suffix(".lock")):
            return self._load()[1]


class FileLock:
    """跨进程文件锁（控制台与执行器是两个进程，线程锁不够用）。"""

    def __init__(self, path: Path, timeout: float = 30.0):
        self.path = Path(path)
        self.timeout = timeout

    def __enter__(self) -> "FileLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a+b")
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                _lock_file(self._fh)
                return self
            except OSError:
                if time.monotonic() >= deadline:
                    self._fh.close()
                    raise TimeoutError(f"等待额度锁超时：{self.path}")
                time.sleep(0.05)

    def __exit__(self, *exc) -> None:
        try:
            _unlock_file(self._fh)
        finally:
            self._fh.close()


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


def _collect_products(work_dir: Path) -> list[Path]:
    """收集工作目录里的 png/jpg 产物：优先 ``out/``，CLI 偶发落在根层时回退根层。

    工作目录每次运行前由调用方重建，根层除 ``in/``、``out/`` 外不会有原图，
    因此根层出现图片只会是本次生成的成品。
    """
    work = Path(work_dir)
    for folder in (work / "out", work):
        if not folder.is_dir():
            continue
        products = [
            p
            for p in folder.iterdir()
            if p.is_file() and p.suffix.lower() in {".png", ".jpg"}
        ]
        if products:
            return sorted(products, key=lambda p: p.name)
    return []


def _image_urls(output: str) -> list[str]:
    """从 CLI 输出提取豆包 CDN 的图片链接；其他域名不下载。"""
    urls: list[str] = []
    for match in re.finditer(r"\[Image[^\]]*\]\((https://[^)\s]+)\)", output or ""):
        url = match.group(1).replace("&amp;", "&")
        host = (urlparse(url).hostname or "").lower()
        if (host == "byteimg.com" or host.endswith(".byteimg.com")) and url not in urls:
            urls.append(url)
    return urls


def _download_image(url: str, out_dir: Path) -> Path:
    """下载并校验一张 Seedream 成图，落到工作目录 out/ 下。"""
    request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(request, timeout=60) as response:
        data = response.read(_MAX_IMAGE_BYTES + 1)
    if len(data) > _MAX_IMAGE_BYTES:
        raise ValueError("图片过大")
    with Image.open(io.BytesIO(data)) as img:
        fmt = img.format
        img.verify()
    if fmt == "PNG":
        suffix, payload = ".png", data
    elif fmt == "JPEG":
        suffix, payload = ".jpg", data
    else:
        with Image.open(io.BytesIO(data)) as img:
            buffer = io.BytesIO()
            img.save(buffer, "PNG")
            payload = buffer.getvalue()
        suffix = ".png"
    out_dir.mkdir(parents=True, exist_ok=True)
    index = 1
    while True:
        name = "成品图" + (suffix if index == 1 else f"_{index}{suffix}")
        target = out_dir / name
        if not target.exists():
            break
        index += 1
    target.write_bytes(payload)
    return target


def _fetch_products(work_dir: Path, output: str, fetch_fn: FetchFn | None) -> list[Path]:
    """当 CLI 只返回 [Image](url) 而不落盘时，下载成图到 out/ 作为兜底。"""
    urls = _image_urls(output)
    if not urls:
        return []
    out_dir = Path(work_dir) / "out"
    fetch = fetch_fn or _download_image
    products: list[Path] = []
    for url in urls:
        try:
            target = Path(fetch(url, out_dir))
        except Exception:  # 下载失败按无产物处理，交给上层重试
            continue
        if target.is_file():
            products.append(target)
    return products


def command(work_dir: Path, cfg: DoubaoConfig) -> list[str]:
    """构造单次任务命令；模型与思考深度取配置，None/空值表示交给客户端默认。"""
    cmd = [resolve_cli(cfg.cli), "-C", str(work_dir)]
    if cfg.model:
        cmd += ["--model", cfg.model]
    if cfg.effort:
        cmd += ["--effort", cfg.effort]
    if cfg.permission_mode:
        cmd += ["--permission-mode", cfg.permission_mode]
    return cmd + ["-p", "-"]


def run_task(
    work_dir: Path,
    prompt: str,
    cfg: DoubaoConfig,
    exec_fn: ExecFn | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    kill_fn: Callable[[], None] | None = None,
    limit: DailyLimit | None = None,
    fetch_fn: FetchFn | None = None,
) -> RunResult:
    """执行一次豆包任务，按占用额度重试，可选在结束后强杀客户端补跑一次。

    每次真实 exec 计 1 次 attempts；占用、无产物、超时、共享服务连接超时共用
    占用重试额度，kill_gui 之后的补跑也计 1。崩溃与成功不再重试。
    limit 非空时每次真实 exec 前取一个当日额度，取不到直接返回 daily_limit。
    """
    started = time.perf_counter()
    # 提示词走 stdin（`-p -`），不经命令参数：.cmd 包装脚本会按换行截断参数
    cmd = command(work_dir, cfg)
    exec_ = exec_fn or _default_exec
    attempts = 0

    def result(ok: bool, products: list[Path], error: str | None,
               detail: str = "") -> RunResult:
        return RunResult(
            ok=ok,
            products=products,
            error=error,
            elapsed_s=time.perf_counter() - started,
            attempts=attempts,
            detail=detail,
        )

    def finish(returncode: int, output: str) -> RunResult:
        """非占用结果：先判崩溃，再收集产物，最后判空。"""
        if returncode != 0:
            return result(False, [], "crashed", _error_detail(output))
        products = _collect_products(work_dir)
        if not products:
            products = _fetch_products(work_dir, output, fetch_fn)
        if not products:
            return result(False, [], "no_products")
        return result(True, products, None)

    def call() -> tuple[int, str] | None:
        """取号后发起一次真实调用；今天没有额度时返回 None。"""
        nonlocal attempts
        if limit is not None and not limit.take():
            return None
        attempts += 1
        return exec_(cmd, work_dir, cfg.timeout_seconds, prompt)

    for attempt in range(1 + cfg.occupied_retries):
        got = call()
        if got is None:
            return result(False, [], "daily_limit")
        returncode, output = got

        if _is_timeout(returncode, output):
            # 超时与占用共用重试额度：重试会重新拉起一次独立 CLI，服务进程也会重建
            if attempt < cfg.occupied_retries:
                sleep_fn(cfg.occupied_retry_delay)
                continue
            return result(False, [], "timeout")
        if is_service_unavailable(output):
            # 共享服务连接超时（CLI 退出码 3）：按暂时故障等待后重试
            if attempt < cfg.occupied_retries:
                sleep_fn(cfg.occupied_retry_delay)
                continue
            return result(False, [], "service_unavailable",
                          _error_detail(output, "service_unavailable",
                                        "连接共享服务超时"))
        if is_quota_exhausted(output):
            return result(False, [], "quota_exhausted")  # 额度用尽：重试无意义
        if not is_occupied(output):
            outcome = finish(returncode, output)
            # CLI 偶发返回「出了点问题，请稍后重试」：退出码 0 且无产物，按可重试处理
            if outcome.ok or outcome.error != "no_products" or attempt >= cfg.occupied_retries:
                return outcome
            sleep_fn(cfg.occupied_retry_delay)
            continue
        if attempt < cfg.occupied_retries:
            sleep_fn(cfg.occupied_retry_delay)

    # 重试额度耗尽仍被占用：可选的强杀客户端后补跑一次，仍占用则放弃
    if cfg.kill_gui and kill_fn is not None:
        kill_fn()
        got = call()
        if got is None:
            return result(False, [], "daily_limit")
        returncode, output = got
        if _is_timeout(returncode, output):
            return result(False, [], "timeout")
        if is_quota_exhausted(output):
            return result(False, [], "quota_exhausted")  # 额度用尽：重试无意义
        if not is_occupied(output):
            return finish(returncode, output)

    return result(False, [], "occupied")
