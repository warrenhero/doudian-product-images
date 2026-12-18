"""统一控制台的访问口令、探测与自启。

审核页与控制台已合并为一个 Web 应用，统一监听 8765：
`console.py` 是唯一常驻入口，页面内提供队列、成品总览、逐图审核、系统设置；
执行器在进程内由 ServiceManager 启动线程运行，`run.py` 仅作独立调试 CLI。
"""

import json
import os
import secrets
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

from .config import UNIFIED_PORT
from .logging_setup import rotate_log
from .state_paths import PUBLIC_URL_FILE, TOKEN_FILE, state_file

ROOT = Path(__file__).resolve().parents[2]

OPEN_COOLDOWN = 600  # 同一会话重复调用时，10 分钟内不重复开浏览器标签
START_TIMEOUT = 8.0
EXIT_RESTART = 42    # 控制台请求重启时的约定退出码，由 supervisor 重新拉起
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def tunnel_enabled(cfg) -> bool:
    """配置是否允许公网隧道；缺字段时按关闭处理，避免把无鉴权实例发到公网。"""
    review = getattr(cfg, "review", None)
    return bool(getattr(review, "tunnel_enabled", False))


def token_required(cfg) -> bool:
    """绑非回环地址必须带口令；配置显式给了 token_required 则以配置为准。

    回环监听但启用了公网隧道时同样必须带口令，否则隧道会把无鉴权控制台暴露到公网。
    """
    flag = getattr(cfg.console, "token_required", None)
    if flag is not None:
        return bool(flag)
    host = str(getattr(cfg.console, "host", ""))
    return host not in LOOPBACK_HOSTS or tunnel_enabled(cfg)


def console_token(cfg) -> str:
    """访问口令：config.console.token 优先；否则在工作区生成一次并复用。"""
    configured = str(getattr(cfg.console, "token", "") or "")
    if configured:
        return configured
    path = state_file(cfg, TOKEN_FILE)
    try:
        saved = path.read_text(encoding="utf-8").strip()
        if saved:
            return saved
    except OSError:
        pass
    token = secrets.token_urlsafe(18)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            return path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    except OSError:
        return ""
    try:
        os.write(fd, token.encode("ascii"))
    finally:
        os.close(fd)
    return token


def persist_token(cfg, config_path) -> str:
    """把口令固定写进 config.yaml 的 console.token，避免暂存目录被清后链接永久失效。

    配置里已有口令就直接用；没有则把当前口令（文件里的或新生成的）写回配置。
    写入失败不影响运行，仍返回本次口令。
    """
    configured = str(getattr(getattr(cfg, "console", None), "token", "") or "")
    if configured:
        return configured
    token = console_token(cfg)
    if not token:
        return ""
    path = Path(config_path)
    if not path.exists():
        return token
    try:
        from .config import patch_config_file

        def mutate(data: dict) -> None:
            data.setdefault("console", {})["token"] = token

        patch_config_file(path, mutate)
    except Exception:
        pass
    return token


def base_url(cfg) -> str:
    """控制台根地址；监听 0.0.0.0 时给局域网 IP，手机才连得上。端口固定 8765。"""
    host = str(getattr(cfg.console, "host", "127.0.0.1"))
    if host in ("0.0.0.0", "::", ""):
        from pipeline.review_dashboard import lan_ip
        host = lan_ip()
    elif host in LOOPBACK_HOSTS - {"127.0.0.1"}:
        host = "127.0.0.1"
    return f"http://{host}:{UNIFIED_PORT}"


def local_url(cfg) -> str:
    """本机回环链接：托盘打开页面一律用它，公网隧道地址失效也不影响本机使用。

    端口固定 8765；监听具体网卡地址时改用该地址（回环不一定可达），
    通配地址仍按 127.0.0.1；需要口令时带上。
    """
    host = str(getattr(cfg.console, "host", "127.0.0.1"))
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    elif host in LOOPBACK_HOSTS - {"127.0.0.1"}:
        host = "127.0.0.1"
    url = f"http://{host}:{UNIFIED_PORT}/"
    if token_required(cfg):
        token = console_token(cfg)
        if token:
            url += "?token=" + urllib.parse.quote(token)
    return url


def lan_url(cfg) -> str:
    """局域网链接：给同一 Wi-Fi 下的其他机器用，不依赖公网隧道和固定域名。"""
    url = base_url(cfg) + "/"
    if token_required(cfg):
        token = console_token(cfg)
        if token:
            url += "?token=" + urllib.parse.quote(token)
    return url


def tunnel_url(cfg) -> str:
    """隧道脚本写入的公网根地址；没有隧道或地址为空时返回空串。"""
    try:
        saved = state_file(cfg, PUBLIC_URL_FILE).read_text(
            encoding="utf-8").strip()
    except OSError:
        return ""
    return saved.rstrip("/")


def access_url(cfg) -> str:
    """带口令的完整链接，可直接发给手机或远程审核人。

    优先用配置的稳定公网域名（review.base_url），其次隧道地址（仅在启用隧道时），
    否则退回局域网地址；非回环监听或启用隧道时必须带口令。
    """
    base = str(getattr(getattr(cfg, "review", None), "base_url", "") or "")
    public = base.strip().rstrip("/") or (
        tunnel_url(cfg) if tunnel_enabled(cfg) else ""
    )
    url = (public or base_url(cfg)) + "/"
    if public or token_required(cfg):
        token = console_token(cfg)
        if token:
            url += "?token=" + urllib.parse.quote(token)
    return url


def is_up(url: str, timeout: float = 1.0) -> bool:
    """只有 /healthz 明确回 ok 才算面板在跑，避免把别的服务当成面板。"""
    try:
        with _OPENER.open(f"{url}/healthz", timeout=timeout) as resp:
            return resp.status == 200 and resp.read(8).strip() == b"ok"
    except Exception:
        return False


def local_base() -> str:
    return f"http://127.0.0.1:{UNIFIED_PORT}"


def _api_url(cfg, path: str) -> str:
    url = local_base() + path
    if token_required(cfg):
        token = console_token(cfg)
        if token:
            url += "?token=" + urllib.parse.quote(token)
    return url


def api_get(cfg, path: str, timeout: float = 10.0) -> dict:
    """调用本机控制台 GET 接口，自动带口令。"""
    with _OPENER.open(_api_url(cfg, path), timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def api_post(cfg, path: str, body: dict | None = None, timeout: float = 10.0) -> dict:
    """调用本机控制台 POST 接口，自动带口令。"""
    data = json.dumps(body if body is not None else {}).encode("utf-8")
    request = urllib.request.Request(
        _api_url(cfg, path), data=data,
        headers={"Content-Type": "application/json"}, method="POST")
    with _OPENER.open(request, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def spawn_supervisor(config_path: Path, python: str | None = None) -> bool:
    """用 pythonw 后台拉起 supervisor（supervisor 再拉起控制台、托盘与隧道）。"""
    exe = Path(python or sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    if pythonw.exists():
        exe = pythonw
    command = [str(exe), str(ROOT / "scripts" / "supervisor.py"),
               "--config", str(config_path)]
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP \
        if os.name == "nt" else 0
    try:
        subprocess.Popen(command, cwd=str(ROOT), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=flags, close_fds=True)
        return True
    except OSError:
        return False


def probe_urls(cfg) -> list[str]:
    """探活地址：绑 0.0.0.0/具体网卡时同时探配置地址与本机回环，避免误判。"""
    url = base_url(cfg)
    local = f"http://127.0.0.1:{UNIFIED_PORT}"
    return [url] if url == local else [url, local]


def ensure(cfg, config_path: Path, python: str | None = None) -> tuple[str, str]:
    """确保面板在跑；返回 (带口令的地址, 状态)。

    状态：`disabled`（配置关闭）、`running`（已在跑）、`started`（本次拉起）、
    `unavailable`（端口被占或启动失败，链接仍然返回，便于提示用户）。
    """
    if not cfg.console.enabled:
        return "", "disabled"
    if any(is_up(url) for url in probe_urls(cfg)):
        return access_url(cfg), "running"

    if not spawn_supervisor(config_path, python):
        return access_url(cfg), "unavailable"

    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        if any(is_up(url) for url in probe_urls(cfg)):
            return access_url(cfg), "started"
        time.sleep(0.25)
    return access_url(cfg), "unavailable"


def open_page(url: str, marker: Path, cooldown: int = OPEN_COOLDOWN, opener=None) -> bool:
    """在浏览器打开面板；cooldown 内同一台机器不重复开新标签。"""
    if not url:
        return False
    marker = Path(marker)
    try:
        if marker.is_file() and time.time() - marker.stat().st_mtime < cooldown:
            return False
    except OSError:
        pass
    try:
        import webbrowser
        opened = bool((opener or webbrowser.open)(url))
    except Exception:
        opened = False
    if not opened:
        return False
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"url": url, "at": time.time()}), encoding="utf-8")
    except OSError:
        pass
    return True
