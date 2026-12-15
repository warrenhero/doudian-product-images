"""右下角托盘图标：忘记控制台链接时，双击图标就能重新打开页面。

由 `console.py` 在端口绑定成功后拉起（`--no-tray` 可关闭）。图标只做四件事：
打开控制台、复制带口令的链接、重启控制台、退出托盘（不影响控制台本身）。

pystray / Pillow 不可用时静默跳过，控制台照常运行。
"""

from __future__ import annotations

import subprocess
import sys
import threading
from pathlib import Path

TITLE = "抖店商品图控制台"
ROOT = Path(__file__).resolve().parents[2]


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


def _spawn_console_script(script: Path, config_path: Path) -> bool:
    """用 pythonw 后台重启控制台，避免弹黑窗。"""
    python = Path(sys.executable)
    pythonw = python.with_name("pythonw.exe")
    exe = pythonw if pythonw.exists() else python
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        subprocess.Popen([str(exe), str(script), "--config", str(config_path)],
                         cwd=str(ROOT), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=flags, close_fds=True)
        return True
    except OSError:
        return False


def start(cfg, config_path: Path) -> bool:
    """在后台线程显示托盘图标；环境不支持时返回 False，不抛异常。"""
    if sys.platform != "win32":
        return False
    try:
        import pystray
    except Exception:
        return False

    from . import console_launcher

    marker = Path(cfg.staging_root) / "console_open.json"

    def current_url() -> str:
        """托盘打开页面固定用本机地址：公网隧道可能掉线或地址失效。"""
        try:
            return console_launcher.local_url(cfg)
        except Exception:
            return ""

    def on_open(icon, item):  # noqa: ARG001
        url = current_url()
        if url:
            console_launcher.open_page(url, marker, cooldown=0)

    def on_copy(icon, item):  # noqa: ARG001
        # 复制给同一局域网的其他机器用：走局域网地址，不依赖公网隧道
        try:
            url = console_launcher.lan_url(cfg)
        except Exception:
            url = ""
        if not url:
            return
        if copy_text(url):
            try:
                icon.notify("链接已复制，直接粘到浏览器或微信", TITLE)
            except Exception:
                pass

    def on_restart(icon, item):  # noqa: ARG001
        _spawn_console_script(ROOT / "scripts" / "restart_console.py", Path(config_path))

    def on_quit(icon, item):  # noqa: ARG001
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem("打开控制台", on_open, default=True),
        pystray.MenuItem("复制访问链接", on_copy),
        pystray.MenuItem("重启控制台", on_restart),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("退出托盘（控制台继续运行）", on_quit),
    )
    try:
        icon = pystray.Icon("ange-console", build_image(), TITLE, menu)
    except Exception:
        return False

    def _run() -> None:
        try:
            icon.run()
        except Exception:
            pass

    threading.Thread(target=_run, name="ange-tray", daemon=True).start()
    return True
