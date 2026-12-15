"""统一控制台 HTTP 服务：队列、成品总览、逐图审核、系统设置（唯一端口 8765）。

页面路由：
  /                    四个页签的统一界面
  /r/<token>           逐图审核页（每轮一次性 token）
  /api/r/<token>       审核数据与提交
  /media/<token>/...   审核图片（缩略/原图）
  /media?path=...      成品总览缩略图
  /api/service*        执行器启停、调度与状态
  /api/scan            刷新按钮：立即扫描监听目录并登记落定新款
  /api/accounts/...    豆包/飞书登录状态、登录、退出（后台任务）
  /api/settings/...    飞书 chat_id 保存与测试
  /api/env/install     一键安装 Python 依赖、工作区与外部 CLI

`/healthz` 免鉴权；页面与其它 API 走控制台 token/cookie。审核路由使用链接内的
一次性 token 鉴权，保证飞书卡片链接无需额外口令即可打开。
"""

import dataclasses
import hmac
import io
import json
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

from . import console_launcher, envcheck, progress as progress_file, state
from . import doubao_sessions
from . import prompts as prompt_store
from .proc import resolve_cli
from .config import UNIFIED_PORT, load_config, patch_config_file, resolve_paths
from .callbacks import CardAction
from .jobs import JobManager
from .orchestrator import (Orchestrator, QUEUE_TASK_ID, build_deps, local_now,
                           task_id_of)
from .review_dashboard import (_thumbnail as _review_thumbnail,
                               build_manifest, create_review_token, media_path,
                               reason_stats, resolve_token)
from .service_manager import ServiceManager
from .settle import input_root, iter_products, snapshot
from .store import Store
from .tunnel_manager import TunnelManager

ROOT = Path(__file__).resolve().parents[2]
CONSOLE_HTML = Path(__file__).with_name("console_ui.html")
REVIEW_HTML = Path(__file__).with_name("review_ui.html")
HEARTBEAT_FILE = "heartbeat.json"
COOKIE_NAME = "ange_console"
MAX_BODY = 64 * 1024
FINALS_SUBDIR = "03_成图"
CATEGORY_ORDER = ("主图", "主图3x4", "白底图", "细节图", "细节图3x4", "模特尺码图",
                  "模特尺码图3x4", "规格图", "水洗标")
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
THUMB_MAX_WIDTH = 640
THUMB_CACHE_SIZE = 900
CHAT_ID_PATTERN = re.compile(r"^oc_[A-Za-z0-9]{6,}$")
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
STATUS_LABELS = {
    state.DISCOVERED: "待入库", state.SEALING: "封包", state.QUEUED: "排队中",
    state.SELECTING: "识别选图", state.REFINING: "生成中", state.LAYING_OUT: "排版",
    state.VERIFYING: "验收", state.AWAITING_REVIEW: "待审核", state.REMINDED: "已提醒",
    state.APPROVED: "已通过", state.ARCHIVING: "归档中", state.ARCHIVED: "已完成",
    state.RETRYING: "重试中", state.FAILED: "失败", state.MANUAL_REQUIRED: "需人工",
    state.HANDED_OFF: "已转人工", state.EXPIRED: "已过期", state.HISTORY: "历史",
}
RETRYABLE = {state.FAILED, state.MANUAL_REQUIRED, state.HANDED_OFF}


def _wall_time(ts: float) -> float:
    """把 local_now 口径的入库时间转回真实 epoch，供前端按本地时区显示。"""
    return float(ts) + time.timezone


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


def _row(store: Store, task) -> dict:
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
        "reason": _failed_reason(store, task.task_id) if task.status == state.FAILED else "",
        "retryable": task.status in RETRYABLE,
    }


class _ExclusiveHTTPServer(ThreadingHTTPServer):
    """端口独占：第二个实例直接 bind 失败退出，避免看门狗与手动启动撞出双份服务。"""

    allow_reuse_address = False

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class ConsoleServer:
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
        self.service = (ServiceManager(cfg, self.config_path, clock=self.clock)
                        if self.config_path is not None else None)
        self.tunnel = (TunnelManager(cfg, self.config_path, clock=self.clock)
                       if self.config_path is not None else None)
        self.jobs = JobManager()
        self.httpd: ThreadingHTTPServer | None = None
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
        if self.tunnel is not None and self.cfg.review.tunnel_enabled:
            try:
                self.tunnel.start()
            except Exception as exc:  # 隧道起不来不应挡住控制台
                sys.stderr.write(f"公网隧道启动失败：{exc!r}\n")
        if self.config_path is not None and not str(self.cfg.feishu.chat_id or ""):
            # 已有安装升级上来时，登录早于本次修复；启动时补建一次审核群。
            threading.Thread(target=self._auto_create_group, name="ensure-group",
                             daemon=True).start()
        sys.stderr.write(f"统一控制台已启动：{console_launcher.access_url(self.cfg)}\n")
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

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        # 只有成功 bind 的本实例才拥有服务/隧道进程；端口被占时另一个实例在跑，
        # 不能在这里停掉共享的 service.pid / tunnel.pid。
        owned = self.httpd is not None
        if owned:
            try:
                self.httpd.shutdown()
            except Exception:
                pass
        if owned and self.service is not None:
            self.service.shutdown()
        if owned and self.tunnel is not None:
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
                            clock=self.clock,
                            run_now_flag=Path(self.cfg.staging_root) / "_run_now.flag")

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
                self._health_cache = envcheck.check(self.cfg, now=now)
                self._health_at = now
            return self._health_cache

    def summary(self) -> dict:
        store = self._store()
        try:
            tasks = store.list_tasks()
            queue_events = [e for e in store.list_events(QUEUE_TASK_ID)
                            if e.kind in ("paused", "resumed")]
            queue_paused = bool(queue_events and queue_events[-1].kind == "paused")
        finally:
            store.close()
        counts = Counter(GROUP_OF.get(task.status, "other") for task in tasks)
        open_tasks = sorted(
            ({"task_id": task.task_id, "product": task.product,
              "status": task.status,
              "status_label": STATUS_LABELS.get(task.status, task.status)}
             for task in tasks if _open_task(task)),
            key=lambda item: item["product"])
        service = (self.service.status() if self.service is not None
                   else _service(self.cfg.staging_root, self.clock()))
        # 进度文件可能是崩溃残留：只有对应任务仍在运行态时才返回
        running = progress_file.read_progress(self.cfg.staging_root)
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
        from run import EXCLUDE_EXT, Watcher  # 复用执行器的落定规则（含有效图校验），一次性扫描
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
            rows = []
            for task in store.list_tasks():
                if group and group != "all" and GROUP_OF.get(task.status) != group:
                    continue
                if query and query.lower() not in task.product.lower():
                    continue
                rows.append(_row(store, task))
        finally:
            store.close()
        rows.sort(key=lambda item: (-item["updated_at"], item["product"]))
        return rows

    def retry(self, task_id: str) -> None:
        store = self._store()
        try:
            task = store.get_task(task_id)
            if task is None:
                raise KeyError("任务不存在")
            if task.status not in RETRYABLE:
                raise ValueError(f"当前状态不能重试：{STATUS_LABELS.get(task.status, task.status)}")
            orch = self._orchestrator(store)
            now = self.clock()
            if task.status == state.FAILED:
                orch.requeue(task_id, now)
            else:
                orch.reopen(task_id, now)
        finally:
            store.close()

    def run_task_now(self, task_id: str, mode: str = "resume") -> dict:
        """对指定款放行一次越窗处理；resume 复用已有成品，fresh 清空重做。执行器没在跑时顺带启动。"""
        if mode not in ("resume", "fresh"):
            raise ValueError(f"未知处理方式：{mode}")
        store = self._store()
        try:
            task = store.get_task(task_id)
            if task is None:
                raise KeyError("任务不存在")
            if not _open_task(task):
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
        """补上带口令的分享链接：配了固定域名就一直可用，不依赖隧道是否在跑。"""
        status = dict(status)
        pinned = bool(str(self.cfg.review.base_url or "").strip())
        usable = pinned or (status.get("running") and status.get("url"))
        status["access_url"] = console_launcher.access_url(self.cfg) if usable else ""
        return status

    def tunnel_start(self) -> dict:
        if self.tunnel is None:
            raise ValueError("控制台未绑定配置文件，无法启动隧道")
        return self._tunnel_payload(self.tunnel.start())

    def tunnel_stop(self) -> dict:
        if self.tunnel is None:
            raise ValueError("控制台未绑定配置文件，无法停止隧道")
        return self._tunnel_payload(self.tunnel.stop())

    def doubao_session_state(self) -> dict:
        """按款汇总豆包 CLI 会话数量，供设置页清理。"""
        store = self._store()
        try:
            statuses = {t.task_id: t.status for t in store.list_tasks()}
        finally:
            store.close()
        items = doubao_sessions.summary(self.cfg.staging_root, statuses)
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
            data = doubao_sessions.load(self.cfg.staging_root)
            task_ids = [tid for tid in data
                        if statuses.get(tid, "") not in doubao_sessions.ACTIVE]
        else:
            task_id = str(body.get("task_id") or "")
            if not task_id:
                raise ValueError("缺少 task_id")
            if statuses.get(task_id) in doubao_sessions.ACTIVE:
                raise ValueError("这款正在处理，结束后再清理")
            task_ids = [task_id]
        result = doubao_sessions.delete(self.cfg.staging_root, task_ids)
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
        if self.service is not None:
            self.service.set_config(cfg)

    def _save_config(self, mutate) -> Path:
        backup = patch_config_file(self._require_config(), mutate)
        self._reload_config()
        return backup

    def settings(self) -> dict:
        return {
            "chat_id": self.cfg.feishu.chat_id,
            "public_base_url": str(self.cfg.review.base_url or ""),
            "config_path": str(self.config_path) if self.config_path else "",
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
        }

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
            data.setdefault("review", {})["base_url"] = value

        backup = self._save_config(mutate)
        running = bool(self.service and self.service.status()["running"])
        if running:
            # 发卡链接由执行器按自己的配置生成，改了域名要让它重载
            self.service.restart()
        link = console_launcher.access_url(self.cfg)
        message = (f"已保存，分享链接改为 {link}" if value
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

    # ---------------------------------------------------------- 逐图审核路由

    def review_page(self, token: str) -> tuple[bytes | None, str]:
        store = self._store()
        try:
            task, _payload, error = resolve_token(store, token)
        finally:
            store.close()
        if task is None:
            return None, error
        return REVIEW_HTML.read_bytes(), ""

    def review_manifest(self, token: str) -> tuple[dict | None, str]:
        store = self._store()
        try:
            task, payload, error = resolve_token(store, token)
            if task is None:
                return None, error
            return build_manifest(self.cfg, store, task, payload), ""
        finally:
            store.close()

    def review_media(self, token: str, kind: str, name: str) -> Path | None:
        store = self._store()
        try:
            task, _payload, _error = resolve_token(store, token)
        finally:
            store.close()
        if task is None:
            return None
        path = media_path(self.cfg, task, kind, name)
        return path if path is not None and path.is_file() else None

    def review_submit(self, token: str, body: dict) -> tuple[int, dict]:
        from .callbacks import CardAction

        store = self._store()
        try:
            task, payload, error = resolve_token(store, token)
            if task is None:
                return (410 if error == "expired" else 404,
                        {"error": "链接已过期" if error == "expired" else "链接无效"})
            if (task.status not in (state.AWAITING_REVIEW, state.REMINDED, state.ARCHIVED)
                    or task.review_round != payload.get("round")
                    or store.get_decision(task.task_id, task.version,
                                          review_round=int(payload.get("round") or 0))
                    is not None):
                return 409, {"error": "本轮已处理或已过期，请使用最新卡片"}
            action_name = str(body.get("action") or "")
            if action_name == "approve":
                selections = body.get("selections")
                if not isinstance(selections, dict) or not selections:
                    return 400, {"error": "请至少为一张图选择版本后再提交"}
                action = CardAction(task.task_id, task.version, "approve_selected",
                                    "dashboard", time.time(),
                                    {"selections": selections},
                                    int(payload["round"]))
            elif action_name == "reject":
                rejections = body.get("rejections")
                if not isinstance(rejections, dict) or not rejections:
                    return 400, {"error": "请至少标出一张不合格的图"}
                action = CardAction(task.task_id, task.version, "reject_items",
                                    "dashboard", time.time(),
                                    {"rejections": rejections,
                                     "selections": body.get("selections") or {}},
                                    int(payload["round"]))
            else:
                return 400, {"error": "未知动作"}
            orch = Orchestrator(self.cfg, store, self.deps)
            result = orch.handle_card_action(action)
            if result in ("accepted", "form_opened"):
                if action_name == "reject":
                    # 打回后要有人跑，执行器没在跑就顺手启动，否则任务停在排队里
                    self._ensure_service()
                return 200, {"ok": True, "result": result}
            if result == "already_decided":
                return 409, {"error": "本轮已经提交过，请勿重复操作"}
            return 409, {"error": "操作未生效（页面可能已过期）"}
        finally:
            store.close()

    def reviews(self, day: str = "") -> dict:
        """审核看板：默认列最近 24 小时动过的款，也可以按本地日期翻历史批次。

        只列本轮还没决策的款；之前发出去的审核链接不受时间窗口影响，仍然可以直接打开。
        """
        now = self.clock()
        start, end = _review_window(now, day)
        store = self._store()
        try:
            items: list[dict] = []
            days: dict[str, int] = {}
            for task in store.list_tasks():
                if task.staging_only:
                    continue
                if task.status not in (state.AWAITING_REVIEW, state.REMINDED,
                                       state.ARCHIVED):
                    continue
                if store.get_decision(task.task_id, task.version,
                                      review_round=task.review_round) is not None:
                    continue
                # 待决策款按本地日期归档，作为历史批次下拉的候选项
                day_key = time.strftime("%Y-%m-%d", time.localtime(
                    _wall_time(task.updated_at)))
                days[day_key] = days.get(day_key, 0) + 1
                if not start <= task.updated_at < end:
                    continue
                token = create_review_token(store, task, task.review_round,
                                            self.cfg.review.token_hours)
                items.append({
                    "task_id": task.task_id,
                    "product": task.product,
                    "status": task.status,
                    "status_label": ("已完成·可复核" if task.status == state.ARCHIVED
                                     else STATUS_LABELS.get(task.status, task.status)),
                    "auto_archived": task.status == state.ARCHIVED,
                    # 自动重跑用尽仍未通过：才给「继续重跑 / 人工接手」入口
                    "pending": task.status == state.AWAITING_REVIEW and _is_blocked(store, task),
                    "version": task.version,
                    "round": task.review_round,
                    "updated_at": _wall_time(task.updated_at),
                    "url": f"/r/{token}" if token else "",
                })
        finally:
            store.close()
        items.sort(key=lambda item: (-item["updated_at"], item["product"]))
        return {
            "items": items,
            "scope": {"day": day, "start": _wall_time(start), "end": _wall_time(end)},
            "days": [{"date": key, "count": count}
                     for key, count in sorted(days.items(), reverse=True)],
        }

    def review_decision(self, task_id: str, action: str) -> dict:
        """控制台入口，对应待处理卡的两个按钮：继续重跑（retry）/ 人工接手（manual）。

        走与飞书卡片同一条决策通道（先点生效、按轮次去重），不会重复执行。
        """
        if action not in ("retry", "manual"):
            raise ValueError(f"未知动作：{action}")
        store = self._store()
        try:
            task = store.get_task(task_id)
            if task is None:
                raise KeyError("任务不存在")
            if task.status not in (state.AWAITING_REVIEW, state.REMINDED):
                raise ValueError(f"当前状态不能执行该操作：{STATUS_LABELS.get(task.status, task.status)}")
            if store.get_decision(task.task_id, task.version,
                                  review_round=task.review_round) is not None:
                raise ValueError("本轮已经处理过，请勿重复操作")
            if not _is_blocked(store, task):
                # 这两个按钮只对应「自动重跑用尽」的款；验收已通过的款重跑会白做合格的图
                raise ValueError("这款没有被阻塞，不需要继续重跑或人工接手")
            operator = "console"
            card = CardAction(task.task_id, task.version, action, operator, self.clock(),
                              None, task.review_round)
            result = self._orchestrator(store).handle_card_action(card)
            if result != "accepted":
                raise ValueError("操作未生效（页面可能已过期）")
            if action == "retry":
                self._ensure_service()  # 重跑要有人跑：执行器没在跑就顺手启动
        finally:
            store.close()
        return {"ok": True}


def _review_window(now: float, day: str = "") -> tuple[float, float]:
    """审核列表的时间窗口（local_now 口径）。

    默认最近 24 小时；给了 YYYY-MM-DD 就取那一天（本地自然日）。
    """
    if not day:
        return now - 24 * 3600, now
    try:
        start = datetime.strptime(day, "%Y-%m-%d").timestamp() - time.timezone
    except ValueError as exc:
        raise ValueError(f"日期格式应为 YYYY-MM-DD：{day}") from exc
    return start, start + 24 * 3600


def _is_blocked(store: Store, task) -> bool:
    """本版本是否停在「自动重跑用尽仍未通过」（待处理卡对应的那一步）。"""
    for event in reversed(store.list_events(task.task_id)):
        if event.kind == "retry_reset":
            return False  # 之后又点过「继续重跑」，不再是待处理
        if event.kind == "blocked":
            try:
                return json.loads(event.payload or "{}").get("version") == task.version
            except ValueError:
                return False
    return False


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
        server_version = "ange-console/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args) -> None:
            sys.stderr.write(f"[console] {fmt % args}\n")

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
            if length > MAX_BODY:
                raise ValueError("请求体过大")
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

        def _review_get(self, path: str, query) -> None:
            """审核路由：token 在链接里，独立于控制台口令。"""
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
                data, error = server.review_manifest(unquote(path[len("/api/r/"):]))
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
            token, kind, name = unquote(bits[0]), bits[1], unquote(bits[2])
            file = server.review_media(token, kind, name)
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
                if path == "/api/settings":
                    self._json(200, server.settings())
                    return
                if path == "/api/prompts":
                    self._json(200, server.prompts_state((query.get("category") or [""])[0]))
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
                    code, data = server.review_submit(unquote(path[len("/api/r/"):]), body)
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
                if path == "/api/tasks/run-all":
                    self._json(200, server.run_all_unfinished())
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
                    server.retry(task_id)
                    self._json(200, {"ok": True})
                    return
                if path.startswith("/api/tasks/") and path.endswith("/review-decision"):
                    task_id = unquote(path[len("/api/tasks/"):-len("/review-decision")])
                    body = self._read_body()
                    self._json(200, server.review_decision(
                        task_id, str(body.get("action") or "")))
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
                if path == "/api/settings/chat-id/test":
                    body = self._read_body()
                    self._json(200, server.test_chat_id(str(body.get("chat_id") or "")))
                    return
                if path == "/api/prompts":
                    self._json(200, server.save_prompts(self._read_body()))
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
