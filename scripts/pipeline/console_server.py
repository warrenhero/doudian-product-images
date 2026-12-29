"""统一控制台 HTTP 服务：队列、成品总览、逐图审核、系统设置（唯一端口 8765）。

页面路由：
  /                    四个页签的统一界面
  /r/<款名>            逐图审核页（固定地址，不带 token）
  /api/r/<款名>        审核数据与提交
  /media/<款名>/...    审核图片（缩略/原图）
  /media?path=...      成品总览缩略图
  /api/service*        执行器启停、调度与状态
  /api/scan            刷新按钮：立即扫描监听目录并登记落定新款
  /api/accounts/...    豆包/飞书登录状态、登录、退出（后台任务）
  /api/settings/...    飞书 chat_id 保存与测试
  /api/env/install     一键安装 Python 依赖、工作区与外部 CLI

控制台完全免口令：页面与接口直接访问，地址固定不带 token；旧版 /r/<一次性 token>
链接保留兼容。
"""

import base64
import binascii
import dataclasses
import hmac
import io
import json
import logging
import mimetypes
import os
import re
import socket
import subprocess
import sys
import threading
import time
from collections import Counter, OrderedDict
from datetime import datetime
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import brands, console_launcher, envcheck, progress as progress_file, state
from . import app_version, layout, prompt_advice, updater
from .sanitize import redact
from . import doubao_sessions
from . import prompts as prompt_store
from .doubao import DailyLimit
from .proc import resolve_cli
from .config import UNIFIED_PORT, load_config, patch_config_file, resolve_paths
from .jobs import JobManager
from .orchestrator import (Orchestrator, QUEUE_TASK_ID, build_deps, local_now,
                           task_id_of)
from .review_routes import ReviewRoutesMixin, STATUS_LABELS, _wall_time
from .review_dashboard import _thumbnail as _review_thumbnail, reason_stats
from .service_manager import ServiceManager
from .state_paths import (DAILY_LIMIT_FILE, RESUME_FLAG_FILE, state_file,
                          state_root)
from .settle import input_root, iter_products, snapshot
from .store import Store
from .tunnel_manager import TunnelManager

ROOT = Path(__file__).resolve().parents[2]
CONSOLE_HTML = Path(__file__).with_name("console_ui.html")
STATIC_DIR = Path(__file__).with_name("static")
STATIC_FILES = {
    "console.css": "text/css; charset=utf-8",
    "console.js": "application/javascript; charset=utf-8",
    "review.css": "text/css; charset=utf-8",
    "review.js": "application/javascript; charset=utf-8",
}
# 审核页链接自带一次性 token，不依赖控制台口令；其静态资源免控制台鉴权
PUBLIC_STATIC = {"review.css", "review.js"}
HEARTBEAT_FILE = "heartbeat.json"
COOKIE_NAME = "product_image_console"
MAX_BODY = 64 * 1024
MAX_FONT_BODY = 40 * 1024 * 1024  # 自定义字体上传：30MB 字体经 base64 后约 40MB
MAX_BRAND_IMAGE_BYTES = 8 * 1024 * 1024
MAX_BRAND_BODY = 40 * 1024 * 1024  # 品牌商标上传：最多 3 张 8MB 图片经 base64 后约 33MB
FINALS_SUBDIR = "03_成图"
CATEGORY_ORDER = ("00_新建文件夹", "主图", "主图3x4", "白底图", "细节图", "细节图3x4",
                  "模特尺码图", "模特尺码图3x4", "规格图", "水洗标")
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
THUMB_MAX_WIDTH = 640
THUMB_CACHE_SIZE = 900
CHAT_ID_PATTERN = re.compile(r"^oc_[A-Za-z0-9]{6,}$")
WATERMARK_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
HHMM_PATTERN = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
ACCOUNT_ACTIONS = {"status", "login", "logout"}


GROUP_LABELS = [
    ("pending", "待处理", {state.DISCOVERED, state.QUEUED, state.RETRYING}),
    ("running", "处理中", state.RUNNING),
    ("review", "待审核", {state.AWAITING_REVIEW, state.REMINDED}),
    ("archive", "待归档", {state.APPROVED, state.ARCHIVING}),
    ("done", "已完成", {state.ARCHIVED}),
    ("failed", "失败/人工", {state.FAILED, state.MANUAL_REQUIRED,
                            state.HANDED_OFF, state.REJECTED, state.EXPIRED}),
    ("history", "历史", {state.HISTORY}),
]
GROUP_OF = {member: key for key, _, members in GROUP_LABELS for member in members}
RETRYABLE = {state.FAILED, state.MANUAL_REQUIRED, state.HANDED_OFF}


def _supervised() -> bool:
    """控制台是否由 supervisor 托管：托管时隧道生命周期归 supervisor。"""
    return os.environ.get("PRODUCT_IMAGE_SUPERVISED") == "1"


def _flatten_to_rgb(img):
    """把带 alpha 的图合成到白底再转 RGB。

    抠图 PNG 的透明区域 RGB 可能是黑色，直接 convert("RGB") 会在缩略图里
    显示成整块黑底；合成白底后与成品实际的透明语义一致。
    """
    from PIL import Image

    rgba = img.convert("RGBA")
    if rgba.getchannel("A").getextrema()[0] < 255:
        base = Image.new("RGB", rgba.size, (255, 255, 255))
        base.paste(rgba, (0, 0), rgba)
        return base
    return rgba.convert("RGB")


def _has_finals(task) -> bool:
    """款目录 03_成图 下是否已有任意成品图片。"""
    finals = Path(task.dir) / FINALS_SUBDIR
    if not finals.is_dir():
        return False
    for path in finals.rglob("*"):
        if (path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES
                and "review_cache" not in path.parts):
            return True
    return False


def _open_task(task) -> bool:
    """是否属于「未完成、可立即处理」：待处理/失败/人工/过期，以及无成品的历史或已完成款。"""
    if task.staging_only:
        return False
    if task.status in (state.QUEUED, state.RETRYING, state.FAILED,
                       state.MANUAL_REQUIRED, state.HANDED_OFF, state.EXPIRED):
        return True
    if task.status in (state.HISTORY, state.ARCHIVED):
        return not _has_finals(task)
    return False


def _service(staging_root: Path, now: float) -> dict:
    """读心跳判断常驻服务是否在跑。"""
    path = Path(staging_root) / HEARTBEAT_FILE
    if not path.exists():
        return {"running": False, "age": None, "queue": None, "current": ""}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        age = max(0, round(now - float(data.get("at", 0))))
    except (OSError, ValueError, TypeError):
        return {"running": False, "age": None, "queue": None, "current": ""}
    return {"running": age <= 120, "age": age,
            "queue": data.get("queue"), "current": data.get("current") or ""}


def _failed_reason(store: Store, task_id: str) -> str:
    try:
        events = store.list_events(task_id)
    except Exception:
        return ""
    for event in reversed(events):
        if event.kind != "failed":
            continue
        try:
            return str(json.loads(event.payload or "{}").get("reason") or "")
        except ValueError:
            return ""
    return ""


def _is_invalid_task(cfg, task) -> bool:
    """失效款：款目录或原始资料目录已被手动删除，重试也无法恢复（且不能重建目录）。"""
    if task.status in state.RUNNING:
        return False
    root = Path(task.dir)
    if not root.is_dir():
        return True
    if task.status == state.ARCHIVED:
        return False
    return not input_root(root, getattr(cfg, "input_dir", "01_原始资料")).is_dir()


def _row(store: Store, task, cfg=None) -> dict:
    label = STATUS_LABELS.get(task.status, task.status)
    if (task.status == state.ARCHIVED and task.review_round
            and store.get_decision(task.task_id, task.version,
                                   review_round=task.review_round) is None):
        label = "已完成·可复核"
    return {
        "task_id": task.task_id,
        "product": task.product,
        "status": task.status,
        "status_label": label,
        "group": GROUP_OF.get(task.status, "other"),
        "updated_at": _wall_time(task.updated_at),
        "version": task.version,
        "review_round": task.review_round,
        "staging_only": task.staging_only,
        "dir": task.dir,
        "invalid": bool(cfg is not None and _is_invalid_task(cfg, task)),
        "reason": _failed_reason(store, task.task_id) if task.status == state.FAILED else "",
        "retryable": task.status in RETRYABLE,
        "rerunnable": task.status == state.ARCHIVED and not task.staging_only,
    }


class _ExclusiveHTTPServer(ThreadingHTTPServer):
    """端口独占：第二个实例直接 bind 失败退出，避免看门狗与手动启动撞出双份服务。"""

    allow_reuse_address = False

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class ConsoleServer(ReviewRoutesMixin):
    """面板 HTTP 服务；每个请求自建 Store/Orchestrator，避免跨线程使用 sqlite 连接。"""

    def __init__(self, cfg, db_path: Path, deps, *, host: str | None = None,
                 port: int | None = None, rules_fp: str | None = None,
                 config_path: Path | None = None, clock=local_now):
        self.cfg = cfg
        self.db_path = Path(db_path)
        self.deps = deps
        self.host = host if host is not None else cfg.console.host
        self.port = port if port is not None else UNIFIED_PORT
        self.rules_fp = rules_fp
        self.clock = clock
        self.config_path = (Path(config_path).resolve()
                            if config_path is not None else None)
        self.require_token = console_launcher.token_required(cfg)
        self.token = (console_launcher.console_token(cfg)
                      if self.require_token else "")
        self.service = (ServiceManager(cfg, self.config_path, clock=self.clock, deps=deps)
                        if self.config_path is not None else None)
        self.tunnel = (TunnelManager(cfg, self.config_path, clock=self.clock)
                       if self.config_path is not None else None)
        self.jobs = JobManager()
        self.httpd: ThreadingHTTPServer | None = None
        self.boot_id = f"{os.getpid()}-{time.time_ns()}"
        self.restart_requested = False
        self._exit_lock = threading.Lock()
        self._exit_started = False
        self._after_service_stop = None
        self._update_lock = threading.Lock()
        self._update_state = {"phase": "idle", "version": "", "message": "", "error": ""}
        self._update_latest: dict | None = None
        self._health_cache: dict | None = None
        self._health_at = 0.0
        self._health_lock = threading.Lock()
        self._db_lock = threading.Lock()
        self._db_ready = False
        self._thumbs: OrderedDict = OrderedDict()
        self._thumb_lock = threading.Lock()
        self._closed = False

    def serve_forever(self, on_ready=None) -> None:
        handler = _handler(self)
        self.httpd = _ExclusiveHTTPServer((self.host, self.port), handler)
        self.httpd.daemon_threads = True
        if self.service is not None:
            self.service.start_scheduler()
            self._resume_executor_after_restart()
        if self.tunnel is not None and getattr(self.cfg.review, "tunnel_enabled", False) \
                and not _supervised():
            # 独立调试启动控制台时仍可自管隧道；正常由 supervisor 管理，控制台重启隧道不断。
            try:
                self.tunnel.start()
            except Exception as exc:  # 隧道起不来不应挡住控制台
                sys.stderr.write(f"公网隧道启动失败：{exc!r}\n")
        if self.config_path is not None and not str(self.cfg.feishu.chat_id or ""):
            # 已有安装升级上来时，登录早于本次修复；启动时补建一次审核群。
            threading.Thread(target=self._auto_create_group, name="ensure-group",
                             daemon=True).start()
        sys.stderr.write(f"统一控制台已启动：{redact(console_launcher.access_url(self.cfg))}\n")
        if on_ready is not None:
            try:
                on_ready()
            except Exception as exc:  # 托盘等附加能力失败不应挡住控制台
                sys.stderr.write(f"控制台附加功能启动失败：{exc!r}\n")
        try:
            self.httpd.serve_forever()
        finally:
            self.httpd.server_close()

    def _auto_create_group(self) -> None:
        """chat_id 为空且 lark-cli 可用时自动建群，并把新 chat_id 应用到执行器。"""
        from .proc import find_cli
        from .workspace import create_review_group

        if not find_cli(self.cfg.feishu.lark_cli):
            return
        note = create_review_group(self.config_path, sys.executable)
        if not note:
            return
        sys.stderr.write(f"{note}\n")
        try:
            self._reload_config()
            # note 可能是“飞书未登录/建群失败”的提示；只有确实拿到 chat_id 才值得重启执行器
            if str(self.cfg.feishu.chat_id or "") and self.service is not None \
                    and self.service.status()["running"]:
                self.service.restart()
        except Exception as exc:
            sys.stderr.write(f"建群后应用配置失败：{exc!r}\n")

    def request_shutdown(self) -> None:
        """供重启接口调用：让 HTTP 服务循环退出，随后 console.py 会清理资源退出进程。"""
        if self.httpd is not None:
            try:
                self.httpd.shutdown()
            except Exception:
                pass

    def _resume_flag_path(self) -> Path:
        return state_root(self.cfg) / RESUME_FLAG_FILE

    def _resume_executor_after_restart(self) -> None:
        """上次重启前执行器在跑：新进程启动后按手动运行恢复。"""
        if self.service is None:
            return
        flag = self._resume_flag_path()
        if not flag.exists():
            return
        try:
            flag.unlink()
        except OSError:
            return
        try:
            if not self.service.status().get("running"):
                self.service.start(manual=True)
        except Exception as exc:
            sys.stderr.write(f"恢复执行器失败：{type(exc).__name__}: {exc}\n")

    def begin_exit(self, *, restart: bool, after_service_stop=None) -> bool:
        """请求控制台退出：先让执行器处理完当前款，再关闭 HTTP（幂等）。"""
        with self._exit_lock:
            if self._exit_started:
                return False
            self._exit_started = True
            self._after_service_stop = after_service_stop
            self.restart_requested = bool(restart)
            service = self.service
            was_running = bool(service is not None and service.status().get("running"))
            if service is not None:
                begin_shutdown = getattr(service, "begin_shutdown", None)
                if callable(begin_shutdown):
                    begin_shutdown()
            flag = self._resume_flag_path()
            if restart and service is not None and was_running:
                try:
                    flag.parent.mkdir(parents=True, exist_ok=True)
                    flag.write_text("1", encoding="utf-8")
                except OSError:
                    pass
            elif not restart:
                try:
                    flag.unlink()
                except OSError:
                    pass
        threading.Thread(target=self._finish_exit, name="console-exit",
                         daemon=True).start()
        return True

    def _finish_exit(self) -> None:
        try:
            service = self.service
            if service is not None and service.status().get("running"):
                service.request_stop()
                while service.status().get("running"):
                    time.sleep(0.3)
            callback = getattr(self, "_after_service_stop", None)
            self._after_service_stop = None
            if callback is not None:
                try:
                    callback()
                except Exception as exc:
                    sys.stderr.write(f"控制台退出回调失败：{type(exc).__name__}: {exc}\n")
                    try:
                        logging.getLogger("console").error(
                            "控制台退出回调失败：%s: %s", type(exc).__name__, exc)
                    except Exception:
                        pass
        except Exception as exc:
            sys.stderr.write(f"控制台退出流程异常：{type(exc).__name__}: {exc}\n")
            try:
                logging.getLogger("console").error(
                    "控制台退出流程异常：%s: %s", type(exc).__name__, exc)
            except Exception:
                pass
        finally:
            self.request_shutdown()

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        # 只有成功 bind 的本实例才拥有服务；端口被占时另一个实例在跑。
        owned = self.httpd is not None
        if owned:
            try:
                self.httpd.shutdown()
            except Exception:
                pass
        if owned and self.service is not None:
            self.service.shutdown()
        if owned and self.tunnel is not None and not _supervised():
            try:
                self.tunnel.stop()
            except Exception:
                pass
        self.jobs.shutdown()


    def _store(self) -> Store:
        # 页面首屏会并发请求多个接口；建表只做一次，避免多个连接同时初始化 SQLite。
        if not self._db_ready:
            with self._db_lock:
                if not self._db_ready:
                    self.db_path.parent.mkdir(parents=True, exist_ok=True)
                    store = Store(self.db_path)
                    try:
                        store.init()
                    finally:
                        store.close()
                    self._db_ready = True
        return Store(self.db_path)

    def _orchestrator(self, store: Store) -> Orchestrator:
        return Orchestrator(self.cfg, store, self.deps, rules_fp=self.rules_fp,
                            clock=self.clock)

    def _reconcile_archived(self, store: Store) -> None:
        """读取列表/刷新前对账：已完成但 03_成图 已被删除的款转为失败。"""
        self._orchestrator(store).reconcile_missing_finals(self.clock())

    def _thumb(self, path: Path, width: int) -> tuple[bytes, str] | None:
        """按宽度生成 JPEG 缩略图；内存 LRU 缓存，避免页面直接拉原图。"""
        try:
            stat = path.stat()
        except OSError:
            return None
        key = (str(path), stat.st_mtime, width)
        with self._thumb_lock:
            hit = self._thumbs.get(key)
            if hit is not None:
                self._thumbs.move_to_end(key)
                return hit
        try:
            from PIL import Image

            with Image.open(path) as img:
                img = _flatten_to_rgb(img)
                img.thumbnail((width, width * 4), Image.LANCZOS)
                buf = io.BytesIO()
                img.save(buf, "JPEG", quality=82, optimize=True)
        except Exception:
            return None
        payload = (buf.getvalue(), "image/jpeg")
        with self._thumb_lock:
            self._thumbs[key] = payload
            while len(self._thumbs) > THUMB_CACHE_SIZE:
                self._thumbs.popitem(last=False)
        return payload

    def gallery(self, query: str = "") -> dict:
        """按款汇总成品目录，供面板并列浏览。"""
        root = Path(self.cfg.watch_root)
        products: list[dict] = []
        if root.is_dir():
            for product in sorted(root.iterdir(), key=lambda item: item.name):
                if not product.is_dir() or product.name.startswith(("_", ".")):
                    continue
                if query and query.lower() not in product.name.lower():
                    continue
                finals = product / FINALS_SUBDIR
                if not finals.is_dir():
                    continue
                order = {name: index for index, name in enumerate(CATEGORY_ORDER)}
                subdirs = sorted(
                    (item for item in finals.iterdir() if item.is_dir()),
                    key=lambda item: (order.get(item.name, 99), item.name))
                groups: list[dict] = []
                newest = 0.0
                for sub in subdirs:
                    files = sorted(
                        (item for item in sub.iterdir()
                         if item.is_file() and item.suffix.lower() in IMAGE_SUFFIXES),
                        key=lambda item: item.name)
                    if not files:
                        continue
                    images = []
                    for item in files:
                        try:
                            newest = max(newest, item.stat().st_mtime)
                        except OSError:
                            pass
                        url = "/media?path=" + quote(str(item), safe="")
                        images.append({"name": item.stem, "file": item.name,
                                       "url": url, "thumb": url + "&w=240"})
                    groups.append({"name": sub.name, "images": images})
                if not groups:
                    continue
                products.append({
                    "product": product.name,
                    "dir": str(product),
                    "count": sum(len(group["images"]) for group in groups),
                    "updated_at": int(newest or finals.stat().st_mtime),
                    "groups": groups,
                })
        products.sort(key=lambda item: (-item["updated_at"], item["product"]))
        return {"products": products,
                "total_products": len(products),
                "total_images": sum(item["count"] for item in products)}

    def health(self, force: bool = False) -> dict:
        """依赖健康检查；默认 60 秒缓存，force 时立即重新探测 CLI。"""
        now = self.clock()
        with self._health_lock:
            if force or self._health_cache is None or now - self._health_at >= 60:
                svc = self.service.status() if self.service is not None else None
                self._health_cache = envcheck.check(self.cfg, now=now, service_status=svc)
                self._health_at = now
            return self._health_cache

    def summary(self) -> dict:
        store = self._store()
        try:
            self._reconcile_archived(store)
            tasks = store.list_tasks()
            queue_events = [e for e in store.list_events(QUEUE_TASK_ID)
                            if e.kind in ("paused", "resumed")]
            queue_paused = bool(queue_events and queue_events[-1].kind == "paused")
        finally:
            store.close()
        counts = Counter(GROUP_OF.get(task.status, "other") for task in tasks)
        invalid_count = sum(1 for task in tasks if _is_invalid_task(self.cfg, task))
        open_tasks = sorted(
            ({"task_id": task.task_id, "product": task.product,
              "status": task.status,
              "status_label": STATUS_LABELS.get(task.status, task.status)}
             for task in tasks if _open_task(task)),
            key=lambda item: item["product"])
        service = (self.service.status() if self.service is not None
                   else _service(self.cfg.staging_root, self.clock()))
        # 进度文件可能是崩溃残留：只有对应任务仍在运行态时才返回
        running = progress_file.read_progress(state_root(self.cfg))
        if running is not None:
            task = next((t for t in tasks if t.task_id == running.get("task_id")), None)
            if task is None or task.status not in state.RUNNING:
                running = None
            else:
                running["stage_label"] = STATUS_LABELS.get(running.get("stage"), "")
        return {
            "watch_root": str(self.cfg.watch_root),
            "archive_root": str(self.cfg.watch_root),
            "finals_dir": FINALS_SUBDIR,
            "input_dir": self.cfg.input_dir,
            "settle_seconds": self.cfg.settle_seconds,
            "total": len(tasks),
            "groups": [{"key": key, "label": label, "count": counts.get(key, 0)}
                       for key, label, _ in GROUP_LABELS],
            "invalid_count": invalid_count,
            "open_tasks": open_tasks,
            "service": service,
            "queue_paused": queue_paused,
            "running_progress": running,
        }


    def scan_watch(self) -> dict:
        """手动刷新：立即扫一次监听目录，把已经落定的新款登记入队。

        执行器只在运行窗口内扫描；自动处理关掉时新文件夹不会进库，页面自然
        看不到。刷新按钮走这里，让「刚放进去的款」马上出现在队列里。
        仍在复制的文件夹按 settle_seconds 判为未落定，只报数量，不登记。
        """
        from .executor import EXCLUDE_EXT, Watcher  # 复用执行器的落定规则（含有效图校验），一次性扫描
        root = Path(self.cfg.watch_root)
        layout = getattr(self.cfg, "watch_layout", "dated")
        now = self.clock()
        try:
            products = list(iter_products(root, layout))
        except OSError as exc:
            raise ValueError(f"读取监听目录失败：{exc}") from exc
        watcher = Watcher(root, int(self.cfg.settle_seconds), layout=layout,
                          input_dir=self.cfg.input_dir, allow_mtime_seed=True)
        ready = set(watcher.scan(now))
        found = len(products)
        queued = pending = skipped = failed = 0
        store = self._store()
        try:
            orch = self._orchestrator(store)
            orch.reconcile_missing_finals(now)
            for product in products:
                if store.get_task(task_id_of(product)) is not None:
                    skipped += 1
                    continue
                if product not in ready:
                    source = input_root(product, self.cfg.input_dir)
                    if source.is_dir() and snapshot(source, set(), EXCLUDE_EXT).files > 0:
                        pending += 1
                    continue
                try:
                    if orch.enqueue_strict(product, now):
                        queued += 1
                except Exception:
                    failed += 1
        finally:
            store.close()
        if self.service is not None:
            self.service.tick()
        return {"ok": True, "found": found, "queued": queued,
                "pending": pending, "skipped": skipped, "failed": failed}

    def tasks(self, group: str = "", query: str = "") -> list[dict]:
        store = self._store()
        try:
            self._reconcile_archived(store)
            rows = []
            for task in store.list_tasks():
                if group and group != "all" and GROUP_OF.get(task.status) != group:
                    continue
                if query and query.lower() not in task.product.lower():
                    continue
                rows.append(_row(store, task, self.cfg))
        finally:
            store.close()
        rows.sort(key=lambda item: (-item["updated_at"], item["product"]))
        return rows

    def retry(self, task_id: str) -> dict:
        store = self._store()
        try:
            task = store.get_task(task_id)
            if task is None:
                raise KeyError("任务不存在")
            if task.status not in RETRYABLE:
                raise ValueError(f"当前状态不能重试：{STATUS_LABELS.get(task.status, task.status)}")
            if _is_invalid_task(self.cfg, task):
                raise ValueError("款目录或原始资料已被删除，无法重试；请点击「清除失效款」移除该记录")
            orch = self._orchestrator(store)
            now = self.clock()
            # 控制台点「重试」期待立刻处理且保留已生成的图：重排与续跑标记必须一次完成，
            # 不能先 requeue 再 start_task，否则执行器可能在两步之间抢先取走任务。
            if task.status == state.FAILED:
                orch.requeue(task_id, now, immediate=True)
            else:
                orch.reopen(task_id, now, immediate=True)
        finally:
            store.close()
        return {"ok": True, **self._ensure_service()}

    def clear_invalid_tasks(self, task_id: str = "") -> dict:
        """清除失效款：从状态库移除目录已被删除的任务记录，不触碰磁盘、不重建目录。"""
        store = self._store()
        try:
            if task_id:
                task = store.get_task(task_id)
                if task is None:
                    raise KeyError("任务不存在")
                if not _is_invalid_task(self.cfg, task):
                    raise ValueError("该款的目录仍然存在，不能按失效款清除")
                targets = [task]
            else:
                targets = [t for t in store.list_tasks()
                           if _is_invalid_task(self.cfg, t)]
            cleared = []
            for task in targets:
                store.delete_task(task.task_id)
                cleared.append(task.task_id)
        finally:
            store.close()
        return {"ok": True, "cleared": cleared, "count": len(cleared)}

    def run_task_now(self, task_id: str, mode: str = "resume") -> dict:
        """对指定款放行一次越窗处理；resume 复用已有成品，fresh 清空重做。执行器没在跑时顺带启动。"""
        if mode not in ("resume", "fresh"):
            raise ValueError(f"未知处理方式：{mode}")
        store = self._store()
        try:
            task = store.get_task(task_id)
            if task is None:
                raise KeyError("任务不存在")
            if _is_invalid_task(self.cfg, task):
                raise ValueError("款目录或原始资料已被删除，无法处理；请点击「清除失效款」移除该记录")
            rerun = (task.status == state.ARCHIVED and mode == "fresh"
                     and not task.staging_only)
            if not rerun and not _open_task(task):
                raise ValueError(
                    f"当前状态不能立即处理：{STATUS_LABELS.get(task.status, task.status)}")
            orch = self._orchestrator(store)
            orch.start_task(task_id, self.clock(), fresh=(mode == "fresh"))
        finally:
            store.close()
        return {"ok": True, **self._ensure_service()}

    def run_all_unfinished(self) -> dict:
        """把所有未完成款拉回队列并标记优先执行；执行器没在跑时顺带启动。"""
        store = self._store()
        started: list[str] = []
        try:
            orch = self._orchestrator(store)
            now = self.clock()
            # 先扫磁盘：执行器还没跑过时库里没有这些款，只遍历库会漏掉刚上传的素材
            watch_root = getattr(self.cfg, "watch_root", None)
            try:
                products = list(iter_products(Path(watch_root),
                                              getattr(self.cfg, "watch_layout", "dated")))
            except (OSError, TypeError):
                products = []
            for product in products:
                try:
                    tid = orch.enqueue_strict(product, now)
                except Exception:
                    continue
                if not tid:
                    continue
                try:
                    orch.start_task(tid, now)  # 补一条 run_now，让执行器优先处理新款
                except (KeyError, ValueError, state.IllegalTransition):
                    pass
                started.append(tid)
            for task in store.list_tasks():
                if not _open_task(task) or task.task_id in started:
                    continue
                try:
                    orch.start_task(task.task_id, now)
                except (KeyError, ValueError, state.IllegalTransition):
                    continue
                started.append(task.task_id)
        finally:
            store.close()
        service = self._ensure_service() if started else {"started": False}
        return {"ok": True, "count": len(started), "task_ids": started, **service}

    def tunnel_status(self) -> dict:
        if self.tunnel is None:
            return {"running": False, "starting": False, "url": "", "enabled": False,
                    "provider": self.cfg.review.tunnel_provider, "detail": "未绑定配置"}
        return self._tunnel_payload(self.tunnel.status())

    def _tunnel_payload(self, status: dict) -> dict:
        """补上分享链接（固定地址、不带 token）：配了固定域名就一直可用，不依赖隧道是否在跑。"""
        status = dict(status)
        pinned = bool(str(self.cfg.review.base_url or "").strip())
        usable = pinned or (status.get("running") and status.get("url"))
        status["access_url"] = console_launcher.access_url(self.cfg) if usable else ""
        return status

    def tunnel_start(self) -> dict:
        if self.tunnel is None:
            raise ValueError("控制台未绑定配置文件，无法启动隧道")
        return self._set_tunnel_enabled(True)

    def tunnel_stop(self) -> dict:
        if self.tunnel is None:
            raise ValueError("控制台未绑定配置文件，无法停止隧道")
        return self._set_tunnel_enabled(False)

    def _set_tunnel_enabled(self, enabled: bool) -> dict:
        """隧道开关写入配置作为期望状态；由 supervisor 实际拉起/停止临时隧道。"""
        if self.config_path is not None:
            def mutate(data: dict) -> None:
                data.setdefault("review", {})["tunnel_enabled"] = bool(enabled)

            self._save_config(mutate)
            if self.tunnel is not None:
                self.tunnel.cfg = self.cfg
        if not _supervised():
            if enabled:
                self.tunnel.start()
            else:
                self.tunnel.stop()
        return self._tunnel_payload(self.tunnel.status())

    def doubao_session_state(self) -> dict:
        """按款汇总豆包 CLI 会话数量，供设置页清理。"""
        store = self._store()
        try:
            statuses = {t.task_id: t.status for t in store.list_tasks()}
        finally:
            store.close()
        items = doubao_sessions.summary(state_root(self.cfg), statuses)
        for item in items:
            item["status_label"] = STATUS_LABELS.get(item["status"], item["status"] or "已下线")
            item["active"] = item["status"] in doubao_sessions.ACTIVE
        return {"items": items,
                "count": sum(item["count"] for item in items),
                "bytes": sum(item["bytes"] for item in items)}

    def delete_doubao_sessions(self, body: dict) -> dict:
        """删除指定款（或全部已结束款）的会话；运行中的款不参与批量清理。"""
        store = self._store()
        try:
            statuses = {t.task_id: t.status for t in store.list_tasks()}
        finally:
            store.close()
        if body.get("all"):
            data = doubao_sessions.load(state_root(self.cfg))
            task_ids = [tid for tid in data
                        if statuses.get(tid, "") not in doubao_sessions.ACTIVE]
        else:
            task_id = str(body.get("task_id") or "")
            if not task_id:
                raise ValueError("缺少 task_id")
            if statuses.get(task_id) in doubao_sessions.ACTIVE:
                raise ValueError("这款正在处理，结束后再清理")
            task_ids = [task_id]
        result = doubao_sessions.delete(state_root(self.cfg), task_ids)
        return {**result, **self.doubao_session_state()}

    def _ensure_service(self) -> dict:
        if self.service is None or self.service.status()["running"]:
            return {"started": False}
        self.service.start(manual=True)
        return {"started": True}

    def _inside(self, path: Path) -> bool:
        """只允许打开工作区（素材库/归档）内的目录。"""
        roots = [Path(self.cfg.watch_root), Path(self.cfg.reference.archive_root)]
        target = path.resolve()
        for root in roots:
            try:
                target.relative_to(root.resolve())
                return True
            except ValueError:
                continue
        return False

    def open_dir(self, path: Path) -> None:
        if not path.exists() or not path.is_dir():
            raise FileNotFoundError(f"目录不存在：{path}")
        if not self._inside(path):
            raise PermissionError("只允许打开素材库或归档目录")
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])

    # ---------------------------------------------------------- 配置与设置

    def _require_config(self) -> Path:
        if self.config_path is None:
            raise RuntimeError("控制台未绑定 config.yaml，无法保存设置")
        return self.config_path

    def _reload_config(self) -> None:
        """重新读取工作区配置，并保留当前实际监听地址。"""
        path = self._require_config()
        try:
            cfg = resolve_paths(load_config(path), ROOT)
            cfg = dataclasses.replace(
                cfg,
                console=dataclasses.replace(cfg.console, host=self.cfg.console.host,
                                            port=UNIFIED_PORT),
                review=dataclasses.replace(cfg.review, host=self.cfg.review.host,
                                           port=UNIFIED_PORT),
            )
            deps = build_deps(cfg)
        except Exception as exc:
            raise RuntimeError(f"配置已写入，但重新加载失败：{type(exc).__name__}: {exc}") from exc
        self.cfg = cfg
        self.deps = deps
        self._health_cache = None
        if self.tunnel is not None:
            self.tunnel.cfg = cfg
        if self.service is not None:
            self.service.set_config(cfg, deps=self.deps)

    def _save_config(self, mutate) -> Path:
        backup = patch_config_file(self._require_config(), mutate)
        self._reload_config()
        return backup

    def _fonts_dir(self) -> Path:
        """工作区自定义字体目录：与 config.yaml 同级的 fonts/。"""
        if self.config_path is not None:
            return Path(self.config_path).resolve().parent / "fonts"
        return Path(self.cfg.staging_root).resolve().parent / "fonts"

    def _font_options(self) -> list[dict[str, str]]:
        return layout.font_options(self._fonts_dir())

    def _size_font(self) -> str:
        fonts = getattr(self.cfg, "fonts", None)
        return str(getattr(fonts, "size_chart", "") or "").strip()

    def _fonts_state(self) -> dict:
        return {"size_chart": self._size_font(),
                "custom": layout.custom_fonts(self._fonts_dir())}

    def _brands_dir(self) -> Path:
        """工作区品牌商标目录：与 config.yaml 同级的 brands/。"""
        if self.config_path is not None:
            return Path(self.config_path).resolve().parent / "brands"
        return Path(self.cfg.staging_root).resolve().parent / "brands"

    def _brands_state(self) -> dict:
        directory = self._brands_dir()
        library = brands.load_library(directory)
        items = []
        for brand in library:
            paths = list(brand.image_paths)
            while len(paths) < len(brand.images):
                paths.append(None)
            images = []
            for slot, (image, path) in enumerate(zip(brand.images, paths)):
                has_image = path is not None and path.is_file()
                image_url = ""
                if has_image:
                    try:
                        version = path.stat().st_mtime_ns
                    except OSError:
                        version = 1
                    image_url = (f"/api/brands/image?id={quote(brand.id)}"
                                 f"&slot={slot}&v={version}")
                images.append({
                    "slot": slot,
                    "image": image,
                    "has_image": has_image,
                    "image_url": image_url,
                })
            first = next((img for img in images if img["has_image"]), None)
            items.append({
                "id": brand.id,
                "name": brand.name,
                "aliases": list(brand.aliases),
                "has_image": first is not None,
                "image": brand.image,
                "image_url": first["image_url"] if first else "",
                "images": images,
                "max_images": brands.MAX_LOGOS_PER_BRAND,
                "builtin": brand.builtin,
            })
        return {"items": items, "dir": str(directory.resolve()),
                "max_images": brands.MAX_LOGOS_PER_BRAND}

    def brand_image(self, brand_id: str, slot: int = 0) -> tuple[bytes, str] | None:
        """返回当前品牌指定位置商标图片与 MIME；未知 id/位置或路径穿越返回 None。"""
        brand_id = str(brand_id or "")
        if (not brand_id or Path(brand_id).name != brand_id
                or "/" in brand_id or "\\" in brand_id):
            return None
        if isinstance(slot, bool) or not isinstance(slot, int) or slot < 0:
            return None
        library = brands.load_library(self._brands_dir())
        item = next((brand for brand in library if brand.id == brand_id), None)
        if item is None or slot >= len(item.image_paths):
            return None
        path = item.image_paths[slot]
        if path is None or not path.is_file():
            return None
        try:
            body = path.read_bytes()
        except OSError:
            return None
        ctype = (mimetypes.guess_type(path.name)[0] or "image/png")
        return body, ctype

    @staticmethod
    def _decode_brand_image(value) -> bytes:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("缺少商标图片内容")
        text = value.strip()
        if text.lower().startswith("data:") and "," in text:
            text = text.split(",", 1)[1].strip()
        if not text:
            raise ValueError("缺少商标图片内容")
        if len(text) > MAX_BRAND_BODY:
            raise ValueError("商标图片不能超过 8MB")
        try:
            raw = base64.b64decode(text, validate=True)
        except (binascii.Error, ValueError, TypeError) as exc:
            raise ValueError("商标图片内容不是有效的 base64 编码") from exc
        if len(raw) > MAX_BRAND_IMAGE_BYTES:
            raise ValueError("商标图片不能超过 8MB")
        return raw

    def save_brand(self, body: dict) -> dict:
        """新增品牌（商标可选，最多 3 张）或上传/替换品牌某位置的商标图片。"""
        if not isinstance(body, dict):
            raise ValueError("请求体必须是 JSON 对象")
        action = str(body.get("action") or "").strip().lower()
        directory = self._brands_dir()
        if action == "add":
            raws: list[bytes] = []
            images_value = body.get("images")
            if isinstance(images_value, list):
                raws.extend(self._decode_brand_image(value)
                            for value in images_value
                            if value not in (None, ""))
            elif body.get("data") not in (None, ""):
                raws.append(self._decode_brand_image(body.get("data")))
            if len(raws) > brands.MAX_LOGOS_PER_BRAND:
                raise ValueError(f"每个品牌最多上传 {brands.MAX_LOGOS_PER_BRAND} 张商标图片")
            item = brands.add_brand(directory, str(body.get("name") or ""),
                                    raw_images=raws)
            if not raws:
                message = (f"已新增品牌：{item.name}（未上传商标，"
                           "暂按品牌名称识别，可稍后上传）")
            else:
                message = f"已新增品牌：{item.name}，已保存 {len(raws)} 张商标图片"
        elif action == "replace":
            slot = body.get("slot", 0)
            if isinstance(slot, bool):
                raise ValueError("商标位置无效")
            try:
                slot = int(slot)
            except (TypeError, ValueError) as exc:
                raise ValueError("商标位置无效") from exc
            if slot < 0:
                raise ValueError("商标位置无效")
            brand_id = str(body.get("id") or "")
            existing = next((b for b in brands.load_library(directory)
                             if b.id == brand_id), None)
            raw = self._decode_brand_image(body.get("data"))
            item = brands.replace_logo(directory, brand_id, raw, index=slot)
            verb = "替换" if existing is not None and slot < len(existing.images) else "上传"
            message = f"已{verb} {item.name} 的商标图片（第 {slot + 1} 张）"
        elif action == "delete":
            item = brands.remove_brand(directory, str(body.get("id") or ""))
            message = f"已删除品牌：{item.name}"
        else:
            raise ValueError(f"不支持的操作：{action or '空'}")
        return {"ok": True, "message": message,
                "brands": self._brands_state()}

    def settings(self) -> dict:
        watermark = getattr(self.cfg, "watermark", None)
        detail = getattr(self.cfg, "detail", None)
        return {
            "chat_id": self.cfg.feishu.chat_id,
            "public_base_url": str(self.cfg.review.base_url or ""),
            "config_path": str(self.config_path) if self.config_path else "",
            "watermark": (dataclasses.asdict(watermark) if watermark is not None
                          else {"text": "", "font": "msyh.ttc", "size": 68,
                                "color": "#FFFFFF", "position_y": 0.5}),
            "watermark_fonts": self._font_options(),
            "detail": (dataclasses.asdict(detail) if detail is not None
                       else {"background": "#EFEFEF", "padding_top": 10,
                             "padding_bottom": 10}),
            "fonts": self._fonts_state(),
            "brands": self._brands_state(),
            "service": {
                "auto_enabled": self.cfg.service.auto_enabled,
                "run_window": [t.strftime("%H:%M") for t in self.cfg.service.run_window],
                "scan_seconds": self.cfg.service.scan_seconds,
            },
            "accounts": {
                "doubao": {"cli": self.cfg.doubao.cli},
                "lark": {"cli": self.cfg.feishu.lark_cli},
            },
        }

    # ------------------------------------------------------------------ 提示词

    def prompts_state(self, category: str = "") -> dict:
        """提示词管理页数据：品类列表、当前表单值、合并预览与最近 6 个版本。"""
        root = prompt_store.root_of(self.cfg)
        copied = prompt_store.ensure_prompts(root)
        cats = prompt_store.categories(root)
        selected = prompt_store.canonical(category) if category else cats[0]["key"]
        if selected not in {c["key"] for c in cats}:
            selected = cats[0]["key"]
        store = self._store()
        try:
            reasons = reason_stats(store, selected)
        finally:
            store.close()
        return {
            "root": str(root),
            "copied": copied,
            "categories": cats,
            "category": selected,
            "fields": prompt_store.fields_of(root, selected),
            "field_labels": [{"key": key, "label": label}
                             for key, label in prompt_store.FIELDS],
            "preview": prompt_store.seedream_template(root, selected),
            "reasons": reasons,
            "versions": prompt_store.versions(root),
            "templates": prompt_store.template_status(root),
        }

    def prompt_template(self, name: str) -> dict:
        """读取单个官方模板的本地/官方全文与差异。"""
        root = prompt_store.root_of(self.cfg)
        prompt_store.ensure_prompts(root)
        return {"ok": True, **prompt_store.template_detail(root, name)}

    def save_prompt_template(self, body: dict) -> dict:
        """模板文件操作：save(编辑保存) / merge(合并官方更新) / restore(恢复官方默认)。"""
        root = prompt_store.root_of(self.cfg)
        prompt_store.ensure_prompts(root)
        name = str(body.get("name") or "")
        action = str(body.get("action") or "save")
        if action == "save":
            detail = prompt_store.save_template(root, name, str(body.get("content") or ""))
            message = "模板已保存，下一次生图生效"
        elif action in ("restore", "restore_official", "apply_official"):
            detail = prompt_store.apply_official(root, name)
            message = "已恢复为当前官方默认"
        elif action == "merge":
            detail = prompt_store.merge_official(root, name)
            conflicts = int(detail.get("conflicts") or 0)
            message = ("已合并官方更新" if not conflicts
                       else f"已合并官方更新，{conflicts} 处冲突保留本地内容，请检查")
        else:
            raise ValueError(f"未知模板操作：{action}")
        state = self.prompts_state(str(body.get("category") or ""))
        return {"ok": True, "message": message, "template": detail, **state}

    def suggest_prompts(self, body: dict) -> dict:
        """把最近打回/自检失败原因交给豆包生成提示词修改建议（只建议，不自动保存）。"""
        root = prompt_store.root_of(self.cfg)
        prompt_store.ensure_prompts(root)
        category = prompt_store.canonical(str(body.get("category") or ""))
        known = {c["key"] for c in prompt_store.categories(root)}
        if category not in known:
            raise ValueError("品类不存在")
        cfgd = getattr(self.cfg, "doubao", None)
        if cfgd is None:
            raise ValueError("未配置豆包调用")
        store = self._store()
        try:
            reasons = reason_stats(store, category)
        finally:
            store.close()
        if not reasons:
            return {"ok": True, "suggested": False, "fields": {},
                    "summary": "当前品类还没有打回或自检失败记录，暂不需要修改提示词",
                    "category": category}
        fields = prompt_store.fields_of(root, category)
        preview = prompt_store.seedream_template(root, category)
        template = prompt_store.read(root, "suggest.md")
        work = Path(self.cfg.staging_root) / "_prompt_suggest" / category
        limit = DailyLimit(state_file(self.cfg, DAILY_LIMIT_FILE),
                           cfgd.daily_task_limit)
        try:
            result = prompt_advice.run_suggestion(
                cfgd, template, category, fields, reasons, preview, work, limit=limit)
        except Exception as exc:
            raise RuntimeError(f"生成修改建议失败：{exc}") from exc
        return {"ok": True, "category": category, "reasons": reasons,
                "fields_current": fields, **result}

    def save_prompts(self, body: dict) -> dict:
        """保存某个品类的提示词补丁；保存后立即生效（下一次生图即用新内容）。"""
        root = prompt_store.root_of(self.cfg)
        category = prompt_store.canonical(str(body.get("category") or ""))
        known = {c["key"] for c in prompt_store.categories(root)}
        if category not in known:
            raise ValueError("品类不存在")
        fields = body.get("fields")
        if not isinstance(fields, dict):
            raise ValueError("fields 必须是对象")
        clean: dict[str, str] = {}
        for key, label in prompt_store.FIELDS:
            value = str(fields.get(key) or "").strip()
            if len(value) > 2000:
                raise ValueError(f"{label}最多 2000 字")
            clean[key] = value
        if not any(clean.values()):
            raise ValueError("至少填写一项，全部留空等于沿用基础提示词")
        prompt_store.save_category(root, category, clean)
        return {"ok": True, "message": "已保存，下一次生图生效", **self.prompts_state(category)}

    def restore_prompts(self, body: dict) -> dict:
        """回滚到指定版本；回滚前先把当前状态也留一份档，便于反悔。"""
        root = prompt_store.root_of(self.cfg)
        version = str(body.get("version") or "")
        if not version:
            raise ValueError("缺少版本号")
        prompt_store.snapshot(root, label="回滚前")
        restored = prompt_store.restore(root, version)
        return {"ok": True, "restored": restored,
                "message": f"已回滚到 {version}",
                **self.prompts_state(str(body.get("category") or ""))}

    def save_service_settings(self, body: dict) -> dict:
        auto = bool(body.get("auto_enabled", False))
        window = body.get("run_window") or []
        if not isinstance(window, list) or len(window) != 2:
            raise ValueError("运行窗口必须是两个 HH:MM 时间")
        start, end = (str(window[0]), str(window[1]))
        if not (HHMM_PATTERN.match(start) and HHMM_PATTERN.match(end)):
            raise ValueError("运行窗口格式应为 HH:MM，例如 19:00")
        try:
            scan = int(body.get("scan_seconds", 5))
        except (TypeError, ValueError):
            raise ValueError("扫描间隔必须是整数秒") from None
        if not 1 <= scan <= 3600:
            raise ValueError("扫描间隔应为 1–3600 秒")

        def mutate(data: dict) -> None:
            service = data.setdefault("service", {})
            service["auto_enabled"] = auto
            service["run_window"] = [start, end]
            service["scan_seconds"] = scan

        backup = self._save_config(mutate)
        if self.service is not None:
            self.service.tick()
        running = bool(self.service and self.service.status()["running"])
        manual = bool(self.service and self.service.status()["manual_run"])
        if not auto and running and not manual:
            message = "已保存；执行器将在当前款完成后停止"
        elif auto:
            message = "已保存；自动处理已打开，窗口内会自动启动执行器"
        else:
            message = "已保存；自动处理保持关闭"
        message += "；扫描间隔在下次启动执行器时生效"
        return {"ok": True, "backup": str(backup), "message": message}

    def save_watermark(self, body: dict) -> dict:
        """保存水印设置；校验失败抛 ValueError，执行器运行中则当前款完成后重启生效。"""
        text = str(body.get("text") or "").strip()
        if len(text) > 60:
            raise ValueError("水印文案最多 60 字")
        font = str(body.get("font") or "").strip()
        if not font or not layout.font_available(font):
            raise ValueError(f"字体不可用：{font or '空'}")
        raw_size = body.get("size", 68)
        if isinstance(raw_size, bool):
            raise ValueError("字号必须是整数")
        if isinstance(raw_size, int):
            size = raw_size
        elif isinstance(raw_size, float):
            if not raw_size.is_integer():
                raise ValueError("字号必须是整数")
            size = int(raw_size)
        elif isinstance(raw_size, str):
            value = raw_size.strip()
            if not (value.isascii() and value.isdigit() and len(value) <= 4):
                raise ValueError("字号必须是整数")
            size = int(value)
        else:
            raise ValueError("字号必须是整数")
        if not 12 <= size <= 300:
            raise ValueError("字号应为 12–300")
        color = str(body.get("color") or "").strip()
        if not WATERMARK_COLOR_RE.match(color):
            raise ValueError("颜色格式应为 #RRGGBB")
        color = color.upper()
        try:
            position_y = float(body.get("position_y", 0.5))
        except (TypeError, ValueError):
            raise ValueError("垂直位置必须是 0–1 的数字") from None
        if not 0.0 <= position_y <= 1.0:
            raise ValueError("垂直位置应在 0–1 之间")

        new = {"text": text, "font": font, "size": size,
               "color": color, "position_y": position_y}
        fonts = self._font_options()
        wm = getattr(self.cfg, "watermark", None)
        old = dataclasses.asdict(wm) if wm is not None else {
            "text": "", "font": "msyh.ttc", "size": 68,
            "color": "#FFFFFF", "position_y": 0.5}
        if new == old:
            return {"ok": True, "changed": False, "restarting": False, "backup": "",
                    "message": "水印设置未变化", "watermark": old,
                    "watermark_fonts": fonts}

        def mutate(data: dict) -> None:
            data["watermark"] = dict(new)

        backup = self._save_config(mutate)
        service_status = self.service.status() if self.service is not None else {}
        exiting = bool(getattr(self, "_exit_started", False)
                       or service_status.get("exiting"))
        running = bool(service_status.get("running")) and not exiting
        if running:
            try:
                self.service.restart()
            except RuntimeError:
                if not (getattr(self, "_exit_started", False)
                        or self.service.status().get("exiting")):
                    raise
                running = False
        if running:
            message = "已保存；当前款完成后执行器将用新水印重启生效"
        elif not text:
            message = "已保存；水印未启用（不加水印），下一款生效"
        else:
            message = "已保存，下一款生效"
        wm = getattr(self.cfg, "watermark", None)
        current = dataclasses.asdict(wm) if wm is not None else new
        return {"ok": True, "changed": True, "restarting": running,
                "backup": str(backup), "message": message,
                "watermark": current, "watermark_fonts": fonts,
                "fonts": self._fonts_state()}

    def save_font(self, body: dict) -> dict:
        """添加自定义字体文件：接收 base64，校验后保存到工作区 fonts/，不重启执行器。"""
        name = str(body.get("name") or body.get("filename") or "").strip()
        encoded = body.get("data")
        if not isinstance(encoded, str) or not encoded.strip():
            raise ValueError("缺少字体文件内容")
        text = encoded.strip()
        if text.lower().startswith("data:") and "," in text:
            text = text.split(",", 1)[1]
        if len(text) > MAX_FONT_BODY:
            raise ValueError("字体文件不能超过 30MB")
        try:
            raw = base64.b64decode(text, validate=True)
        except (binascii.Error, ValueError, TypeError) as exc:
            raise ValueError("字体文件内容不是有效的 base64 编码") from exc
        item = layout.save_font(self._fonts_dir(), name, raw)
        return {"ok": True, "font": item, "message": f"已添加字体：{item['label']}",
                "watermark_fonts": self._font_options(),
                "fonts": self._fonts_state()}

    def save_size_font(self, body: dict) -> dict:
        """保存尺码图字体；空字符串恢复 rules/size.yaml 默认，运行中执行器当前款后重启。"""
        font = str(body.get("font") or "").strip()
        if font and not layout.font_available(font):
            raise ValueError(f"字体不可用：{font}")
        current = self._size_font()
        if font == current:
            return {"ok": True, "changed": False, "restarting": False, "backup": "",
                    "message": "尺码图字体未变化", "size_chart": current,
                    "fonts": self._fonts_state()}

        def mutate(data: dict) -> None:
            fonts = data.get("fonts")
            fonts = dict(fonts) if isinstance(fonts, dict) else {}
            fonts["size_chart"] = font
            data["fonts"] = fonts

        backup = self._save_config(mutate)
        service_status = self.service.status() if self.service is not None else {}
        exiting = bool(getattr(self, "_exit_started", False)
                       or service_status.get("exiting"))
        running = bool(service_status.get("running")) and not exiting
        if running:
            try:
                self.service.restart()
            except RuntimeError:
                if not (getattr(self, "_exit_started", False)
                        or self.service.status().get("exiting")):
                    raise
                running = False
        if running:
            message = "已保存；当前款完成后执行器将用新尺码图字体重启生效"
        else:
            message = "已保存，下一款生效" if font else "已恢复默认尺码图字体，下一款生效"
        return {"ok": True, "changed": True, "restarting": running,
                "backup": str(backup), "message": message,
                "size_chart": self._size_font(), "fonts": self._fonts_state()}

    def save_detail(self, body: dict) -> dict:
        """保存细节图背景色与上下留白；校验失败抛 ValueError，运行中则当前款完成后重启生效。"""
        background = str(body.get("background") or "").strip()
        if not WATERMARK_COLOR_RE.match(background):
            raise ValueError("背景色格式应为 #RRGGBB")
        background = background.upper()

        def padding(key: str, label: str) -> int:
            raw = body.get(key, 10)
            if isinstance(raw, bool):
                raise ValueError(f"{label}必须是整数")
            if isinstance(raw, int):
                number = raw
            elif isinstance(raw, float):
                if not raw.is_integer():
                    raise ValueError(f"{label}必须是整数")
                number = int(raw)
            elif isinstance(raw, str):
                text = raw.strip()
                if not (text.isascii() and text.isdigit() and len(text) <= 4):
                    raise ValueError(f"{label}必须是整数")
                number = int(text)
            else:
                raise ValueError(f"{label}必须是整数")
            if not 0 <= number <= 300:
                raise ValueError(f"{label}应为 0–300 像素")
            return number

        new = {"background": background,
               "padding_top": padding("padding_top", "上留白"),
               "padding_bottom": padding("padding_bottom", "下留白")}
        dt = getattr(self.cfg, "detail", None)
        old = dataclasses.asdict(dt) if dt is not None else {
            "background": "#EFEFEF", "padding_top": 10, "padding_bottom": 10}
        if new == old:
            return {"ok": True, "changed": False, "restarting": False, "backup": "",
                    "message": "细节图设置未变化", "detail": old}

        def mutate(data: dict) -> None:
            data["detail"] = dict(new)

        backup = self._save_config(mutate)
        service_status = self.service.status() if self.service is not None else {}
        exiting = bool(getattr(self, "_exit_started", False)
                       or service_status.get("exiting"))
        running = bool(service_status.get("running")) and not exiting
        if running:
            try:
                self.service.restart()
            except RuntimeError:
                if not (getattr(self, "_exit_started", False)
                        or self.service.status().get("exiting")):
                    raise
                running = False
        if running:
            message = "已保存；当前款完成后执行器将用新细节图设置重启生效"
        else:
            message = "已保存，下一款生效"
        dt = getattr(self.cfg, "detail", None)
        current = dataclasses.asdict(dt) if dt is not None else new
        return {"ok": True, "changed": True, "restarting": running,
                "backup": str(backup), "message": message, "detail": current}

    def _set_update_phase(self, phase: str, *, version: str | None = None,
                          message: str = "", error: str = "") -> None:
        with self._update_lock:
            state = getattr(self, "_update_state", None)
            if not isinstance(state, dict):
                state = {"phase": "idle", "version": "", "message": "", "error": ""}
                self._update_state = state
            state["phase"] = phase
            if version is not None:
                state["version"] = version
            state["message"] = message
            state["error"] = error

    def _update_repo(self) -> str:
        return getattr(self.cfg, "update_repo", "") or None

    def update_status(self) -> dict:
        current = app_version.current_version()
        with self._update_lock:
            state = dict(getattr(self, "_update_state", None) or {
                "phase": "idle", "version": "", "message": "", "error": ""})
            latest = getattr(self, "_update_latest", None)
            if isinstance(latest, dict):
                latest = dict(latest)
                latest["current"] = current
                if not app_version.is_newer(str(latest.get("latest") or ""), current):
                    latest["available"] = False
            else:
                latest = None
        try:
            last = updater.last_result(state_root(self.cfg))
        except Exception:
            last = None
        slug = updater.repo_slug(self._update_repo())
        return {
            "current_version": current,
            "state": state,
            "last_result": last,
            "latest": latest,
            "repo": slug,
            "repo_url": f"https://github.com/{slug}" if slug else "",
        }

    def check_update(self) -> dict:
        result = updater.check_update(repo=self._update_repo())
        with self._update_lock:
            self._update_latest = result
        return result

    def start_update(self, version: str) -> dict:
        if not _supervised():
            raise ValueError("请通过启动控制台入口运行后再更新")
        wanted = str(version or "")
        with self._update_lock:
            current = getattr(self, "_update_state", None)
            if not isinstance(current, dict):
                current = {"phase": "idle", "version": "", "message": "", "error": ""}
            if current.get("phase") in ("downloading", "waiting", "applying", "restarting"):
                raise ValueError("更新正在进行")
            latest = getattr(self, "_update_latest", None)
            if (not isinstance(latest, dict) or not latest.get("available")
                    or str(latest.get("latest") or "") != wanted):
                raise ValueError("请先检查更新")
            current.update({"phase": "downloading", "version": wanted,
                            "message": "开始下载更新…", "error": ""})
            self._update_state = current
            info = dict(latest)
        threading.Thread(target=self._update_worker, args=(info,),
                         name="console-update", daemon=True).start()
        return {"ok": True, "message": "开始下载更新…"}

    def _update_python(self) -> str:
        # 依赖必须装到正在运行控制台的同一套 Python 环境，而不是猜默认工作区的 venv。
        return sys.executable

    def _update_worker(self, info: dict | None = None) -> None:
        latest = info if isinstance(info, dict) else getattr(self, "_update_latest", None)
        if not isinstance(latest, dict):
            self._set_update_phase("failed", message="请先检查更新", error="请先检查更新")
            return
        version = str(latest.get("latest") or "")
        try:
            self._set_update_phase("downloading", version=version, message="正在下载更新…")
            staged = updater.download_and_stage(latest, state_root(self.cfg))
            self._set_update_phase("waiting", version=version,
                                   message="更新包已校验，等待当前款处理完成…")
            if not self.begin_exit(
                    restart=True,
                    after_service_stop=lambda: self._apply_update(staged)):
                raise RuntimeError("控制台正在退出，无法应用更新")
        except Exception as exc:
            self._set_update_phase("failed", version=version,
                                   message=f"更新失败：{exc}", error=str(exc))
            sys.stderr.write(f"更新下载或校验失败：{type(exc).__name__}: {exc}\n")

    def _apply_update(self, staged: dict) -> None:
        version = str(staged.get("version") or "")
        self._set_update_phase("applying", version=version, message="正在应用更新…")
        try:
            updater.apply_staged(
                staged["stage_dir"], staged["manifest"], ROOT,
                state_root(self.cfg), self._update_python())
        except Exception as exc:
            self._set_update_phase("failed", version=version,
                                   message=f"更新失败：{exc}", error=str(exc))
            sys.stderr.write(f"应用更新失败：{type(exc).__name__}: {exc}\n")
            return
        self._set_update_phase("restarting", version=version,
                               message="更新完成，正在重启控制台…")

    def save_public_base(self, base: str) -> dict:
        """保存公网固定域名：填了所有分享链接都走它，留空回到隧道/局域网自动地址。"""
        value = str(base or "").strip().rstrip("/")
        if value:
            parsed = urlsplit(value)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError("固定域名需形如 https://images.example.com")
        old = str(self.cfg.review.base_url or "").strip().rstrip("/")
        if value == old:
            return {"ok": True, "changed": False, "restarting": False,
                    "message": "固定域名未变化"}
        if self.config_path is None:
            raise ValueError("控制台未绑定 config.yaml，无法保存固定域名")

        def mutate(data: dict) -> None:
            review = data.setdefault("review", {})
            review["base_url"] = value
            if value:
                # 固定域名作为首选方案：配置后停用临时隧道，避免地址变化还要重发链接
                review["tunnel_enabled"] = False

        backup = self._save_config(mutate)
        running = bool(self.service and self.service.status()["running"])
        if running:
            # 发卡链接由执行器按自己的配置生成，改了域名要让它重载
            self.service.restart()
        link = console_launcher.access_url(self.cfg)
        message = (f"已保存固定域名，分享链接改为 {link}（临时隧道已关闭）" if value
                   else f"已清空，分享链接恢复自动地址 {link}")
        if running:
            message += "；执行器将在当前款完成后重启"
        return {"ok": True, "changed": True, "restarting": running,
                "backup": str(backup), "access_url": link, "message": message}

    def save_chat_id(self, chat_id: str) -> dict:
        value = str(chat_id or "").strip()
        if not CHAT_ID_PATTERN.match(value):
            raise ValueError("chat_id 格式不对，应形如 oc_ 开头的群 ID")
        old = self.cfg.feishu.chat_id
        if value == old:
            return {"ok": True, "changed": False, "restarting": False,
                    "message": "chat_id 未变化"}

        def mutate(data: dict) -> None:
            data.setdefault("feishu", {})["chat_id"] = value

        backup = self._save_config(mutate)
        running = bool(self.service and self.service.status()["running"])
        if running:
            self.service.restart()
        return {
            "ok": True, "changed": True, "restarting": running, "backup": str(backup),
            "message": ("已保存；执行器将在当前款完成后自动重启"
                        if running else "已保存，下次启动执行器时生效"),
        }

    def test_chat_id(self, chat_id: str) -> dict:
        value = str(chat_id or "").strip()
        if not CHAT_ID_PATTERN.match(value):
            raise ValueError("chat_id 格式不对，应形如 oc_ 开头的群 ID")
        lark = resolve_cli(self.cfg.feishu.lark_cli)
        identity = getattr(self.cfg.feishu, "identity", "")
        as_args = ["--as", identity] if identity else []
        text = f"【商品图控制台】测试消息 {time.strftime('%Y-%m-%d %H:%M:%S')}"
        command = [lark, "im", "+messages-send", *as_args,
                   "--chat-id", value, "--text", text]
        job_id = self.jobs.start("feishu-test", command, cwd=str(ROOT), timeout=60)
        return {"ok": True, "job_id": job_id}

    def account_job(self, kind: str, action: str) -> dict:
        if action not in ACCOUNT_ACTIONS:
            raise ValueError("未知账号操作")
        if kind == "doubao":
            cli = self.cfg.doubao.cli
        elif kind in ("lark", "feishu"):
            cli = self.cfg.feishu.lark_cli
        else:
            raise ValueError("未知账号类型")
        exe = resolve_cli(cli)
        if kind == "doubao":
            # 控制台没有 TTY，doubao login 必须加 --qr=png 才会输出临时二维码图片路径。
            command = [exe, "login", "--qr=png"] if action == "login" else (
                [exe, "logout"] if action == "logout" else [exe, "auth", "status"])
        else:
            if action == "login":
                # lark-cli 首次使用要先 config init --new（输出授权链接并阻塞）
                command = [sys.executable, str(ROOT / "scripts" / "lark_login.py"), "--cli", exe]
                if self.config_path is not None:
                    # 登录成功后由 lark_login 自动补建审核群并写回 chat_id
                    command += ["--config", str(self.config_path)]
            else:
                command = [exe, "auth", action]
        # 只有登录可能长时间等待扫码；状态/退出超时即终止，避免任务永远 running。
        timeout = None if action == "login" else 30
        on_done = None
        if kind in ("lark", "feishu") and action == "login" and self.config_path is not None:
            before = str(self.cfg.feishu.chat_id or "")

            def _after_login(_returncode: int) -> None:
                """登录成功后 lark_login 会补建群并写回 chat_id，这里同步到内存与执行器。"""
                try:
                    self._reload_config()
                except Exception as exc:
                    sys.stderr.write(f"登录后重载配置失败：{exc!r}\n")
                    return
                after = str(self.cfg.feishu.chat_id or "")
                if after and after != before and self.service is not None:
                    try:
                        if self.service.status()["running"]:
                            self.service.restart()
                    except Exception as exc:
                        sys.stderr.write(f"登录后重启执行器失败：{exc!r}\n")

            on_done = _after_login

        job_id = self.jobs.start(f"{kind}-{action}", command, cwd=str(ROOT),
                                 timeout=timeout, on_done=on_done)
        return {"ok": True, "job_id": job_id}

    def env_install(self) -> dict:
        """一键安装：Python 依赖 + 工作区 + 外部 CLI（Node/豆包/检测 lark-cli）。"""
        # 工作区根以 config.yaml 所在目录为准；监听目录可能被改成网络共享盘
        workspace_root = (self.config_path.parent if self.config_path is not None
                          else Path(self.cfg.watch_root).parent)
        script = ROOT / "scripts" / "install_all.py"
        command = [sys.executable, str(script), "--root", str(workspace_root)]
        job_id = self.jobs.start("env-install", command, cwd=str(ROOT), timeout=None)
        return {"ok": True, "job_id": job_id,
                "command": f'python "{script}" --root "{workspace_root}"'}

def _token_match(given: str, expected: str) -> bool:
    try:
        return bool(expected) and hmac.compare_digest(given, expected)
    except TypeError:
        return False


def _accept_token(server, given: str) -> bool:
    """校验控制台口令；不匹配时按口令文件重读一次。

    控制台在启动时缓存了口令，暂存目录被清空重建后文件里会换成新口令，
    此时页面拿新链接进来会一直 401；这里发现对不上就改用文件里的口令。
    """
    if _token_match(given, server.token):
        return True
    try:
        fresh = console_launcher.console_token(server.cfg)
    except Exception:
        fresh = ""
    if fresh and _token_match(given, fresh):
        server.token = fresh
        return True
    return False


def _handler(server: ConsoleServer):
    class Handler(BaseHTTPRequestHandler):
        server_version = "product-image-console/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args) -> None:
            sys.stderr.write(f"[console] {redact(fmt % args)}\n")

        def handle_one_request(self) -> None:
            # 同一个 handler 实例会在 HTTP/1.1 长连接上复用；请求体缓存只在单次请求内有效，
            # 每次读新请求前必须清空，否则下一次 POST 会复用旧 body、新 body 残留在 socket 里。
            self._body = None
            super().handle_one_request()

        def _send(self, code: int, body: bytes, content_type: str,
                  cache: str = "no-store", extra: dict | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, data) -> None:
            self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _read_body(self) -> dict:
            """读取并缓存 JSON 请求体。

            HTTP/1.1 长连接下必须把请求体读干净，否则 `{}` 这类残留字节会被当成
            下一个请求的请求行，解析出 `{}GET` 这种假方法并返回 501。
            """
            if getattr(self, "_body", None) is not None:
                return self._body
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                self._body = {}
                return self._body
            route = getattr(self, "path", "").split("?", 1)[0]
            if route == "/api/settings/fonts":
                limit, too_large = MAX_FONT_BODY, "字体文件不能超过 30MB"
            elif route == "/api/settings/brands":
                limit, too_large = MAX_BRAND_BODY, "商标图片不能超过 8MB"
            else:
                limit, too_large = MAX_BODY, "请求体过大"
            if length > limit:
                raise ValueError(too_large)
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            self._body = data if isinstance(data, dict) else {}
            return self._body

        def _media(self, raw: str, width: int) -> None:
            path = Path(raw)
            try:
                path = path.resolve()
            except OSError:
                pass
            root = Path(server.cfg.watch_root).resolve()
            if (not path.is_file()
                    or path.suffix.lower() not in IMAGE_SUFFIXES
                    or not path.is_relative_to(root)):
                self._json(404, {"error": "not found"})
                return
            if 0 < width <= THUMB_MAX_WIDTH:
                got = server._thumb(path, width)
                if got is not None:
                    self._send(200, got[0], got[1], "private, max-age=300")
                    return
            try:
                body = path.read_bytes()
            except OSError:
                self._json(404, {"error": "not found"})
                return
            ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            self._send(200, body, ctype, "private, max-age=300")

        def _given_token(self, query) -> str:
            given = (query.get("token") or [""])[0]
            if given:
                return given
            cookie = SimpleCookie()
            try:
                cookie.load(self.headers.get("Cookie") or "")
            except CookieError:
                return ""
            morsel = cookie.get(COOKIE_NAME)
            return morsel.value if morsel else ""

        def _authorized(self, query) -> bool:
            if not server.require_token:
                return True
            return _accept_token(server, self._given_token(query))

        def _deny(self) -> None:
            if not server.token:
                self._send(503, "面板口令未生成，请检查工作区写入权限。".encode("utf-8"),
                           "text/plain; charset=utf-8")
                return
            body = ("需要访问口令：在地址后追加 ?token=…；"
                    "口令见暂存目录（staging.root）的 console_token.txt。\n").encode("utf-8")
            self._send(401, body, "text/plain; charset=utf-8")

        def _review_round(self, query) -> int | None:
            raw = (query.get("round") or [""])[0].strip()
            return int(raw) if raw.isdigit() else None

        def _review_get(self, path: str, query) -> None:
            """审核路由：固定款标识（或旧版 token）在路径里，免口令直接打开。"""
            if path.startswith("/r/"):
                body, error = server.review_page(unquote(path[len("/r/"):]))
                if body is None:
                    message = "链接已过期" if error == "expired" else "链接无效"
                    self._send(410 if error == "expired" else 404,
                               message.encode("utf-8"), "text/plain; charset=utf-8")
                    return
                self._send(200, body, "text/html; charset=utf-8")
                return
            if path.startswith("/api/r/"):
                data, error = server.review_manifest(
                    unquote(path[len("/api/r/"):]), self._review_round(query))
                if data is None:
                    self._json(410 if error == "expired" else 404,
                               {"error": "链接已过期" if error == "expired" else "链接无效"})
                    return
                self._json(200, data)
                return
            bits = path[len("/media/"):].split("/", 2)
            if len(bits) != 3:
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            ident, kind, name = unquote(bits[0]), bits[1], unquote(bits[2])
            file = server.review_media(ident, kind, name)
            if file is None:
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            try:
                width = int((query.get("w") or ["0"])[0] or 0)
            except ValueError:
                width = 0
            if 0 < width <= 1600:
                try:
                    file = _review_thumbnail(file, width)
                except Exception:
                    pass  # 缩略失败时退回原图
            try:
                body = file.read_bytes()
            except OSError:
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            ctype = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
            self._send(200, body, ctype, "private, max-age=300",
                       {"Content-Disposition": f"inline; filename*=UTF-8''{quote(file.name, safe='')}"})

        def _static(self, path: str) -> None:
            name = path[len("/static/"):]
            static_file = STATIC_DIR / name
            if ("/" in name or "\\" in name or name not in STATIC_FILES
                    or not static_file.is_file()):
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            self._send(200, static_file.read_bytes(), STATIC_FILES[name],
                       "private, max-age=60")

        def _service(self):
            if server.service is None:
                self._json(503, {"error": "服务管理未启用（启动时需提供 --config）"})
                return None
            return server.service

        def do_GET(self) -> None:
            parts = urlsplit(self.path)
            query = parse_qs(parts.query)
            path = parts.path
            if path == "/healthz":
                self._send(200, b"ok", "text/plain; charset=utf-8")
                return
            if (path.startswith("/static/")
                    and path[len("/static/"):] in PUBLIC_STATIC):
                self._static(path)
                return
            if path.startswith(("/r/", "/api/r/")) or path.startswith("/media/"):
                try:
                    self._review_get(path, query)
                except Exception as exc:
                    self._json(500, {"error": f"{type(exc).__name__}: {exc}"})
                return
            if not self._authorized(query):
                self._deny()
                return
            try:
                if path.startswith("/static/"):
                    self._static(path)
                    return
                if path in ("/", "/index.html"):
                    extra = None
                    if server.token:
                        extra = {"Set-Cookie": (
                            f"{COOKIE_NAME}={server.token}; Path=/; "
                            "HttpOnly; SameSite=Lax; Max-Age=2592000")}
                    self._send(200, CONSOLE_HTML.read_bytes(),
                               "text/html; charset=utf-8", extra=extra)
                    return
                if path == "/api/summary":
                    self._json(200, server.summary())
                    return
                if path == "/api/health":
                    force = (query.get("refresh") or [""])[0] in ("1", "true")
                    self._json(200, server.health(force=force))
                    return
                if path == "/api/gallery":
                    text = (query.get("q") or [""])[0]
                    self._json(200, server.gallery(text))
                    return
                if path == "/media":
                    raw = (query.get("path") or [""])[0]
                    try:
                        width = int((query.get("w") or ["0"])[0] or 0)
                    except ValueError:
                        width = 0
                    self._media(raw, width)
                    return
                if path == "/api/tasks":
                    group = (query.get("group") or [""])[0]
                    text = (query.get("q") or [""])[0]
                    self._json(200, {"items": server.tasks(group, text)})
                    return
                if path == "/api/service":
                    service = self._service()
                    if service is not None:
                        self._json(200, service.status())
                    return
                if path == "/api/console/info":
                    self._json(200, {
                        "ok": True, "boot_id": server.boot_id, "pid": os.getpid(),
                        "restarting": bool(server.restart_requested),
                        "exiting": bool(server._exit_started),
                        "supervised": _supervised(),
                    })
                    return
                if path == "/api/settings":
                    self._json(200, server.settings())
                    return
                if path == "/api/brands/image":
                    try:
                        slot = int((query.get("slot") or ["0"])[0])
                    except (TypeError, ValueError):
                        slot = -1
                    got = server.brand_image((query.get("id") or [""])[0], slot)
                    if got is None:
                        self._json(404, {"error": "not found"})
                        return
                    self._send(200, got[0], got[1], "private, max-age=300")
                    return
                if path == "/api/update/status":
                    self._json(200, server.update_status())
                    return
                if path == "/api/prompts":
                    self._json(200, server.prompts_state((query.get("category") or [""])[0]))
                    return
                if path == "/api/prompts/template":
                    self._json(200, server.prompt_template(
                        (query.get("name") or [""])[0]))
                    return
                if path == "/api/tunnel":
                    self._json(200, server.tunnel_status())
                    return
                if path == "/api/doubao/sessions":
                    self._json(200, server.doubao_session_state())
                    return
                if path == "/api/reviews":
                    try:
                        self._json(200, server.reviews((query.get("day") or [""])[0]))
                    except ValueError as exc:
                        self._json(400, {"error": str(exc)})
                    return
                if path.startswith("/api/jobs/") and path.endswith("/qr"):
                    job_id = path[len("/api/jobs/"):-len("/qr")]
                    file = server.jobs.qr_file(job_id)
                    if file is None:
                        self._json(404, {"error": "二维码已失效"})
                        return
                    try:
                        body = file.read_bytes()
                    except OSError:
                        self._json(404, {"error": "二维码已失效"})
                        return
                    ctype = mimetypes.guess_type(file.name)[0] or "image/png"
                    self._send(200, body, ctype)
                    return
                if path.startswith("/api/jobs/"):
                    task_id = path[len("/api/jobs/"):]
                    job = server.jobs.get(task_id)
                    if job is None:
                        self._json(404, {"error": "任务不存在"})
                    else:
                        job["qr"] = server.jobs.qr_file(task_id) is not None
                        job.pop("qr_path", None)
                        self._json(200, job)
                    return
                self._json(404, {"error": "not found"})
            except Exception as exc:
                self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

        def do_POST(self) -> None:
            parts = urlsplit(self.path)
            path = parts.path
            try:
                # 先把请求体读干净并缓存：长连接下没读完的 `{}` 会被当成下一行请求
                self._read_body()
            except (ValueError, UnicodeDecodeError) as exc:
                self.close_connection = True
                self._json(400, {"error": f"请求格式错误：{exc}"})
                return
            if path.startswith("/api/r/"):
                try:
                    body = self._read_body()
                    if not isinstance(body, dict):
                        self._json(400, {"error": "请求体必须是 JSON 对象"})
                        return
                    code, data = server.review_submit(
                        unquote(path[len("/api/r/"):]), body,
                        self._review_round(parse_qs(parts.query)))
                    self._json(code, data)
                except (ValueError, UnicodeDecodeError) as exc:
                    self._json(400, {"error": f"请求格式错误：{exc}"})
                except Exception as exc:
                    self._json(500, {"error": f"{type(exc).__name__}: {exc}"})
                return
            if not self._authorized(parse_qs(parts.query)):
                self._deny()
                return
            try:
                if path in ("/api/console/restart", "/api/console/stop", "/api/console/shutdown"):
                    # 供启动器/托盘调用：先让执行器处理完当前款，再关闭服务；
                    # 重启时 console.py 以约定退出码退出，由 supervisor 重新拉起。
                    restart = path == "/api/console/restart"
                    server.begin_exit(restart=restart)
                    self._json(200, {"ok": True, "restarting": restart,
                                     "stopping": not restart})
                    return
                if path == "/api/tasks/run-all":
                    self._json(200, server.run_all_unfinished())
                    return
                if path == "/api/tasks/clear-invalid":
                    body = self._read_body()
                    self._json(200, server.clear_invalid_tasks(
                        str(body.get("task_id") or "")))
                    return
                if path.startswith("/api/tasks/") and path.endswith("/run-now"):
                    # 款名可能是中文，前端按 URL 编码传过来，先解码再查任务
                    task_id = unquote(path[len("/api/tasks/"):-len("/run-now")])
                    body = self._read_body()
                    self._json(200, server.run_task_now(task_id,
                                                        str(body.get("mode") or "resume")))
                    return
                if path.startswith("/api/tasks/") and path.endswith("/retry"):
                    task_id = unquote(path[len("/api/tasks/"):-len("/retry")])
                    self._json(200, server.retry(task_id))
                    return
                if path.startswith("/api/tasks/") and path.endswith("/review-decision"):
                    task_id = unquote(path[len("/api/tasks/"):-len("/review-decision")])
                    body = self._read_body()
                    self._json(200, server.review_decision(
                        task_id, str(body.get("action") or "")))
                    return
                if path.startswith("/api/tasks/") and path.endswith("/review-again"):
                    task_id = unquote(path[len("/api/tasks/"):-len("/review-again")])
                    self._json(200, server.review_again(task_id))
                    return
                if path == "/api/open":
                    body = self._read_body()
                    server.open_dir(Path(str(body.get("path") or "")))
                    self._json(200, {"ok": True})
                    return
                if path == "/api/scan":
                    try:
                        self._json(200, server.scan_watch())
                    except ValueError as exc:
                        self._json(400, {"ok": False, "error": str(exc)})
                    return
                if path == "/api/service/resume-queue":
                    store = self._store()
                    try:
                        resumed = self._orchestrator(store).resume_queue()
                    finally:
                        store.close()
                    self._json(200, {"ok": True, "resumed": resumed})
                    return
                if path == "/api/service/start":
                    service = self._service()
                    if service is not None:
                        status, state_name = service.start()
                        self._json(200, {"ok": True, "state": state_name, **status})
                    return
                if path == "/api/service/stop":
                    service = self._service()
                    if service is not None:
                        body = self._read_body()
                        status, state_name = service.request_stop(
                            force=bool(body.get("force")))
                        self._json(200, {"ok": True, "state": state_name, **status})
                    return
                if path == "/api/service/restart":
                    service = self._service()
                    if service is not None:
                        status, state_name = service.restart()
                        self._json(200, {"ok": True, "state": state_name, **status})
                    return
                if path == "/api/service/run-now":
                    service = self._service()
                    if service is not None:
                        status, state_name = service.run_now()
                        self._json(200, {"ok": True, "state": state_name, **status})
                    return
                if path == "/api/service/settings":
                    service = self._service()
                    if service is not None:
                        self._json(200, server.save_service_settings(self._read_body()))
                    return
                if path == "/api/tunnel/start":
                    self._json(200, {"ok": True, **server.tunnel_start()})
                    return
                if path == "/api/tunnel/stop":
                    self._json(200, {"ok": True, **server.tunnel_stop()})
                    return
                if path == "/api/doubao/sessions/delete":
                    self._json(200, {"ok": True,
                                     **server.delete_doubao_sessions(self._read_body())})
                    return
                if path == "/api/settings/base-url":
                    body = self._read_body()
                    self._json(200, server.save_public_base(str(body.get("base_url") or "")))
                    return
                if path == "/api/settings/chat-id":
                    body = self._read_body()
                    self._json(200, server.save_chat_id(str(body.get("chat_id") or "")))
                    return
                if path == "/api/settings/watermark":
                    self._json(200, server.save_watermark(self._read_body()))
                    return
                if path == "/api/settings/fonts":
                    self._json(200, server.save_font(self._read_body()))
                    return
                if path == "/api/settings/size-font":
                    self._json(200, server.save_size_font(self._read_body()))
                    return
                if path == "/api/settings/detail":
                    self._json(200, server.save_detail(self._read_body()))
                    return
                if path == "/api/settings/brands":
                    self._json(200, server.save_brand(self._read_body()))
                    return
                if path == "/api/update/check":
                    self._json(200, server.check_update())
                    return
                if path == "/api/update/install":
                    body = self._read_body()
                    self._json(200, server.start_update(str(body.get("version") or "")))
                    return
                if path == "/api/settings/chat-id/test":
                    body = self._read_body()
                    self._json(200, server.test_chat_id(str(body.get("chat_id") or "")))
                    return
                if path == "/api/prompts":
                    self._json(200, server.save_prompts(self._read_body()))
                    return
                if path == "/api/prompts/template":
                    self._json(200, server.save_prompt_template(self._read_body()))
                    return
                if path == "/api/prompts/suggest":
                    self._json(200, server.suggest_prompts(self._read_body()))
                    return
                if path == "/api/prompts/restore":
                    self._json(200, server.restore_prompts(self._read_body()))
                    return
                if path == "/api/env/install":
                    self._json(200, server.env_install())
                    return
                if path.startswith("/api/accounts/"):
                    bits = path[len("/api/accounts/"):].split("/", 1)
                    if len(bits) != 2:
                        self._json(404, {"error": "not found"})
                        return
                    self._json(200, server.account_job(bits[0], bits[1]))
                    return
                self._json(404, {"error": "not found"})
            except KeyError as exc:
                self._json(404, {"error": str(exc.args[0]) if exc.args else "任务不存在"})
            except (ValueError, FileNotFoundError, PermissionError, RuntimeError) as exc:
                self._json(400, {"error": str(exc)})
            except Exception as exc:
                self._json(500, {"error": f"{type(exc).__name__}: {exc}"})


    return Handler
