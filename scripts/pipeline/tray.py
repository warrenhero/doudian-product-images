"""右下角托盘图标：独立小进程，退出托盘或重启控制台都不影响服务。

由 supervisor / 启动器按需拉起（`scripts/tray_app.py`），通过控制台 HTTP 接口
操作：打开控制台、复制局域网链接、重启/退出控制台、打开日志目录。
pystray / Pillow 不可用时静默跳过，控制台照常运行。
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

TITLE = "抖店商品图控制台"
ROOT = Path(__file__).resolve().parents[2]
IS_WIN = sys.platform == "win32"
MUTEX_NAME = "Local\\product_image_console_tray"
HEALTH_INTERVAL = 5.0
HEALTH_DOWN_LIMIT = 3  # 连续 15 秒不健康视为控制台已退出，托盘随之退出
STOP_POLL_INTERVAL = 0.5
STOP_TIMEOUT = 120.0  # 等当前款处理完的最长时间（秒）
_mutex_handle = None


def _font(size: int):
    """挑一个能显示中文的系统字体；找不到就返回 None 走图形兜底。"""
    from PIL import ImageFont

    for name in ("msyh.ttc", "msyhbd.ttc", "simhei.ttf", "simsun.ttc"):
        path = Path("C:/Windows/Fonts") / name
        try:
            if path.exists():
                return ImageFont.truetype(str(path), size)
        except OSError:
            continue
    return None


def build_image(size: int = 64):
    """蓝底圆角方块 + 白色「图」；没有中文字体时画一个显示器图形。"""
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    pad = max(1, size // 32)
    draw.rounded_rectangle((pad, pad, size - pad, size - pad),
                           radius=size // 4, fill=(37, 99, 235, 255))

    font = _font(int(size * 0.6))
    if font is not None:
        text = "图"
        left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
        draw.text(((size - (right - left)) / 2 - left, (size - (bottom - top)) / 2 - top),
                  text, font=font, fill=(255, 255, 255, 255))
    else:
        m = size * 0.28
        draw.rounded_rectangle((m, m, size - m, size - m * 1.4),
                               radius=size // 16, outline="white", width=max(2, size // 16))
        draw.rectangle((size * 0.44, size - m * 1.4, size * 0.56, size - m * 0.7),
                       fill="white")
        draw.rectangle((size * 0.34, size - m * 0.7, size * 0.66, size - m * 0.45),
                       fill="white")
    return image


def copy_text(text: str) -> bool:
    """写 Windows 剪贴板（CF_UNICODETEXT），不依赖 pyperclip。"""
    if not text:
        return False
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]

    opened = False
    try:
        opened = bool(user32.OpenClipboard(None))
        if not opened:
            return False
        user32.EmptyClipboard()
        buf = ctypes.create_unicode_buffer(text)
        size = ctypes.sizeof(buf)
        handle = kernel32.GlobalAlloc(0x0042, size)  # GMEM_MOVEABLE | GMEM_ZEROINIT
        if not handle:
            return False
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return False
        try:
            ctypes.memmove(ptr, ctypes.addressof(buf), size)
        finally:
            kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(13, handle):  # CF_UNICODETEXT
            return False
        handle = None  # 交给系统释放
        return True
    except Exception:
        return False
    finally:
        if opened:
            user32.CloseClipboard()


def is_running() -> bool:
    """本机是否已有托盘进程在运行（通过命名互斥量探测）。"""
    if not IS_WIN:
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenMutexW.restype = ctypes.c_void_p
        kernel32.OpenMutexW.argtypes = [ctypes.c_ulong, ctypes.c_bool, ctypes.c_wchar_p]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenMutexW(0x00100000, False, MUTEX_NAME)  # SYNCHRONIZE
        if not handle:
            return False
        kernel32.CloseHandle(handle)
        return True
    except Exception:
        return False


def acquire_single_instance() -> bool:
    """托盘进程单实例；已存在时返回 False。"""
    global _mutex_handle
    if not IS_WIN:
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        kernel32.GetLastError.restype = ctypes.c_ulong
        handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if not handle:
            return False
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(ctypes.c_void_p(handle))
            return False
        _mutex_handle = handle
        return True
    except Exception:
        return False


def _log_failure(cfg, text: str) -> None:
    """托盘用 pythonw 无窗口运行，失败原因写入状态目录 tray.log 便于排查。"""
    try:
        from .state_paths import TRAY_LOG, state_file

        path = state_file(cfg, TRAY_LOG)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")
    except Exception:
        pass


def ensure_running(cfg, config_path: Path, python: str | None = None) -> bool:
    """确保独立托盘进程在运行；已在运行或非 Windows 时返回 False/True 不重复拉起。"""
    if not IS_WIN:
        return False
    if is_running():
        return True
    exe = Path(python or sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    if pythonw.exists():
        exe = pythonw
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        subprocess.Popen(
            [str(exe), str(ROOT / "scripts" / "tray_app.py"), "--config", str(config_path)],
            cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=flags, close_fds=True)
        return True
    except OSError as exc:
        _log_failure(cfg, f"拉起托盘进程失败：{type(exc).__name__}: {exc}")
        return False


def _console_up(cfg) -> bool:
    from . import console_launcher

    try:
        return any(console_launcher.is_up(probe)
                   for probe in console_launcher.probe_urls(cfg))
    except Exception:
        return False


def _stop_icon(icon, stop_event: threading.Event) -> None:
    stop_event.set()
    try:
        icon.stop()
    except Exception:
        pass


def _watch_console(icon, stop_event: threading.Event, cfg, *,
                   interval: float = HEALTH_INTERVAL,
                   down_limit: int = HEALTH_DOWN_LIMIT) -> None:
    """控制台连续多次不可用后结束托盘，避免留下僵尸图标。"""
    failures = 0
    while not stop_event.wait(interval):
        if _console_up(cfg):
            failures = 0
            continue
        failures += 1
        if failures >= down_limit:
            _stop_icon(icon, stop_event)
            return


def _stop_tray_when_console_down(icon, stop_event: threading.Event, cfg, *,
                                 timeout: float = STOP_TIMEOUT,
                                 interval: float = STOP_POLL_INTERVAL,
                                 sleep=time.sleep, clock=time.monotonic) -> bool:
    """用户点了「退出控制台」：控制台一退出就立即结束托盘，不必等健康轮询。"""
    deadline = clock() + max(0.0, timeout)
    while not stop_event.is_set():
        if not _console_up(cfg):
            _stop_icon(icon, stop_event)
            return True
        if clock() >= deadline:
            return False
        sleep(interval)
    return False


def _open_console(icon, cfg, config_path: Path, marker: Path,
                  stopping: threading.Event, notify) -> None:
    """打开控制台；若控制台当前不在运行则先拉起 supervisor，再打开页面。"""
    from . import console_launcher

    if stopping.is_set():
        notify(icon, "控制台正在退出，请稍后双击「启动控制台.bat」重新启动")
        return
    up = _console_up(cfg)
    if not up:
        try:
            console_launcher.ensure(cfg, Path(config_path))
        except Exception:
            pass
        up = _console_up(cfg)
    url = console_launcher.local_url(cfg) if up else ""
    if url and console_launcher.open_page(url, marker, cooldown=0):
        return
    if not up:
        notify(icon, "控制台未运行，请双击「启动控制台.bat」重新启动")


def run_app(cfg, config_path: Path) -> int:
    """托盘主入口：阻塞运行 pystray 图标（由 scripts/tray_app.py 调用）。"""
    if not IS_WIN:
        return 0
    if not acquire_single_instance():
        return 0
    try:
        import pystray
    except Exception as exc:
        _log_failure(cfg, f"托盘启动失败：无法导入 pystray（{type(exc).__name__}: {exc}）；"
                          "请在控制台点「一键安装」或运行 安装.bat 补齐依赖")
        return 0

    from . import console_launcher
    from .state_paths import state_root

    marker = Path(cfg.staging_root) / "console_open.json"
    stop_event = threading.Event()
    stopping = threading.Event()

    def notify(icon, text: str, title: str = TITLE) -> None:
        try:
            icon.notify(text, title)
        except Exception:
            pass

    def on_open(icon, item):  # noqa: ARG001
        threading.Thread(
            target=_open_console,
            args=(icon, cfg, config_path, marker, stopping, notify),
            name="product-image-tray-open", daemon=True).start()

    def on_copy(icon, item):  # noqa: ARG001
        # 复制给同一局域网的其他机器用：走局域网地址，不依赖公网隧道
        try:
            url = console_launcher.lan_url(cfg)
        except Exception:
            url = ""
        if url and copy_text(url):
            notify(icon, "链接已复制，直接粘到浏览器或微信")

    def _request(icon, route: str, ok_text: str, fail_prefix: str) -> None:
        try:
            console_launcher.api_post(cfg, route)
            notify(icon, ok_text)
        except Exception as exc:
            notify(icon, f"{fail_prefix}：{exc}")

    def on_restart(icon, item):  # noqa: ARG001
        threading.Thread(
            target=_request,
            args=(icon, "/api/console/restart", "已请求重启（当前款完成后生效）", "重启失败"),
            daemon=True).start()

    def on_logs(icon, item):  # noqa: ARG001
        try:
            path = state_root(cfg)
            path.mkdir(parents=True, exist_ok=True)
            os.startfile(str(path))  # type: ignore[attr-defined]
        except Exception as exc:
            notify(icon, f"打开日志目录失败：{exc}")

    def _stop_worker(icon) -> None:
        try:
            console_launcher.api_post(cfg, "/api/console/stop")
        except Exception as exc:
            notify(icon, f"退出失败：{exc}")
            return
        stopping.set()
        notify(icon, "已请求退出控制台（当前款完成后）")
        _stop_tray_when_console_down(icon, stop_event, cfg)

    def on_stop(icon, item):  # noqa: ARG001
        threading.Thread(target=_stop_worker, args=(icon,),
                         name="product-image-tray-stop", daemon=True).start()

    def on_quit(icon, item):  # noqa: ARG001
        _stop_icon(icon, stop_event)

    menu = pystray.Menu(
        pystray.MenuItem("打开控制台", on_open, default=True),
        pystray.MenuItem("复制访问链接", on_copy),
        pystray.MenuItem("重启控制台", on_restart),
        pystray.MenuItem("打开日志目录", on_logs),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("退出控制台", on_stop),
        pystray.MenuItem("退出托盘（控制台继续运行）", on_quit),
    )
    try:
        icon = pystray.Icon("product-image-console", build_image(), TITLE, menu)
    except Exception as exc:
        _log_failure(cfg, f"托盘启动失败：{type(exc).__name__}: {exc}")
        return 0
    threading.Thread(target=_watch_console, args=(icon, stop_event, cfg),
                     name="product-image-tray-watch", daemon=True).start()
    try:
        icon.run()
    except Exception as exc:
        _log_failure(cfg, f"托盘运行异常：{type(exc).__name__}: {exc}")
    finally:
        stop_event.set()
    return 0


def start(cfg, config_path: Path) -> bool:
    """兼容旧入口：拉起独立托盘进程。"""
    return ensure_running(cfg, config_path)
