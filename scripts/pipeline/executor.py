"""进程内执行器：扫描监听目录、入队、按运行窗口逐款执行、消费飞书卡片回调。

由统一控制台的 ServiceManager 在控制台进程内以线程启动，也可由 scripts/run.py
单独运行（单次/常驻调试）。不再使用子进程、PID 文件、心跳文件或停止标记：
停止通过内存里的 stop 事件请求，当前款处理完成后线程退出。

线程模型（每个线程各自创建 Store 与 Orchestrator，sqlite3 连接不跨线程）：
  主线程      定时扫描落定目录，把待入队的款交给工作线程
  worker      入队、过期检查、run_cycle（豆包执行可能很久）
  callbacks   消费飞书卡片回调
"""

from __future__ import annotations

import contextlib
import json
import queue
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from PIL import Image

from . import state
from .callbacks import CallbacksNotSubscribed, consume, mark_available, parse_action
from .config import Config
from . import intake
from .exec_lock import ExecutionLock, ExecutorBusy
from .feishu import _run_in
from .orchestrator import ENQUEUE_REFUSED, Deps, Orchestrator, local_now, task_id_of
from .prompts import root_of
from .rules import rules_fingerprint
from .settle import Snapshot, SettleTracker, has_ready_flag, input_root, iter_products, snapshot
from .state_paths import EXEC_LOCK_FILE, state_root

ROOT = Path(__file__).resolve().parents[2]
EXCLUDE_DIRS = {"新建文件夹", "抖音", "03_成图"}  # 产物子目录，不参与落定统计
EXCLUDE_EXT = {".psd", ".tmp", ".crdownload"}  # 设计稿与临时下载文件
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png")
MIN_IMAGE_EDGE = 600                           # 落定所需的最小长边（像素）
SCAN_SECONDS = 5.0
WORKER_IDLE_SECONDS = 5.0
CONSUME_RETRY_SECONDS = 10.0
THREAD_JOIN_SECONDS = 5.0
DB_FILE = "state.db"
HISTORY_TASK_ID = "__history__"
BASELINE_EVENT = "baseline_done"


def _log(text: str) -> None:
    sys.stderr.write(f"[{time.strftime('%H:%M:%S')}] {text}\n")


def has_valid_image(product_dir: Path) -> bool:
    """款目录直属原图中是否有长边 ≥600px 的 jpg/png（只读文件头，不解码像素）。"""
    for path in Path(product_dir).iterdir():
        if (not path.is_file() or path.suffix.lower() not in IMAGE_SUFFIXES
                or path.name.startswith(("~$", "."))):
            continue
        try:
            with Image.open(path) as img:
                if max(img.size) >= MIN_IMAGE_EDGE:
                    return True
        except (OSError, ValueError):
            continue  # 损坏或未写完的图不算有效图
    return False


class Watcher:
    """目录扫描与落定判定，只在主线程使用。

    同一快照只返回一次：已处理过的快照（无论是否有效图）不再重复返回，直到目录内容变化。
    """

    def __init__(self, root: Path, settle_seconds: int, layout: str = "dated",
                 input_dir: str = "", allow_mtime_seed: bool = False):
        self.root = Path(root)
        self.layout = layout
        self.input_dir = input_dir
        self.tracker = SettleTracker(settle_seconds, allow_mtime_seed=allow_mtime_seed)
        self._handled: dict[Path, Snapshot] = {}

    def scan(self, now: float) -> list[Path]:
        """返回本轮新落定、应入队的款目录；根目录或单个款目录的 OSError 只记日志。"""
        try:
            products = list(iter_products(self.root, self.layout))
        except Exception as exc:
            _log(f"扫描监听根目录失败 {self.root}: {exc!r}")
            return []
        ready: list[Path] = []
        for product in products:
            try:
                # 扫描到款目录时幂等补齐 02_图片处理（老款/升级前已选图的款也不会缺目录）
                try:
                    intake.ensure_layout(product)
                except OSError as exc:
                    _log(f"补齐款目录结构失败 {product}: {exc!r}")
                if self._settled(product, now):
                    ready.append(product)
            except Exception as exc:  # 任何单款异常都不能中断整轮扫描
                _log(f"扫描款目录失败 {product}: {exc!r}")
        return ready

    def forget(self, product: Path) -> None:
        """清除该款的已处理快照，下一轮扫描会重新返回它（入队失败后重试用）。线程安全：单次 dict 操作。"""
        self._handled.pop(Path(product), None)

    def _settled(self, product: Path, now: float) -> bool:
        source = input_root(product, self.input_dir)
        if not source.is_dir():
            return False
        # 只统计原始资料目录，避免 02_图片处理 等自写目录触发重新入队
        snap = snapshot(source, set(), EXCLUDE_EXT)
        observed = self.tracker.observe(product, snap, now)
        if not (has_ready_flag(product) or observed):  # _ready.flag 优先：立即落定
            return False
        if self._handled.get(product) == snap:
            return False
        valid = has_valid_image(source)  # OSError 时不登记，下一轮重试
        self._handled[product] = snap
        return valid


class Service:
    """执行器服务。各线程自行创建 Store/Orchestrator；跨线程只通过 work 队列与 stop 事件通信。"""

    def __init__(self, cfg: Config, db_path: Path, deps: Deps, *,
                 run_now_path: Path | None = None,
                 rules_fp: str | None = None,
                 clock: Callable[[], float] = local_now,
                 scan_seconds: float = SCAN_SECONDS,
                 idle_seconds: float = WORKER_IDLE_SECONDS,
                 consume_fn: Callable = consume,
                 consume_retry_seconds: float = CONSUME_RETRY_SECONDS):
        self.cfg = cfg
        self.db_path = Path(db_path)
        self.deps = deps
        self.run_now_path = run_now_path
        self.rules_fp = rules_fp if rules_fp is not None else rules_fingerprint(
            ROOT / "assets" / "rules", root_of(cfg))
        self.clock = clock
        self.scan_seconds = scan_seconds
        self.idle_seconds = idle_seconds
        self.consume_fn = consume_fn
        self.consume_retry_seconds = consume_retry_seconds
        self.watcher = Watcher(cfg.watch_root, cfg.settle_seconds,
                               layout=cfg.watch_layout, input_dir=cfg.input_dir)
        self.work: queue.Queue[Path] = queue.Queue()
        self.stop = threading.Event()
        self._exec_lock = ExecutionLock(self.db_path.parent / EXEC_LOCK_FILE)
        self._lock_held = False

    @property
    def stop_requested(self) -> bool:
        return self.stop.is_set()

    def request_stop(self) -> None:
        """请求优雅停止：当前款处理完后 worker 退出。"""
        self.stop.set()

    def acquire_lock(self) -> None:
        """占用状态库执行锁；已被其他执行器占用时抛 ExecutorBusy。"""
        if self._lock_held:
            return
        if not self._exec_lock.acquire():
            raise ExecutorBusy(
                "已有执行器在运行（控制台执行器或 run.py），请先停止当前执行器后再试")
        self._lock_held = True

    def release_lock(self) -> None:
        if not self._lock_held:
            return
        self._lock_held = False
        self._exec_lock.release()

    def init_store(self) -> None:
        """建库与建表（幂等）。"""
        from .store import Store

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        store = Store(self.db_path)
        try:
            store.init()
        finally:
            store.close()

    def orchestrator(self) -> Orchestrator:
        """新建一个带独立 Store 连接的 Orchestrator，调用方须在使用它的线程中创建。"""
        from .store import Store

        return Orchestrator(self.cfg, Store(self.db_path), self.deps, rules_fp=self.rules_fp,
                            clock=self.clock, run_now_flag=self.run_now_path)

    @contextlib.contextmanager
    def _open(self):
        """在当前线程打开 Orchestrator，退出时关闭其 Store 连接。"""
        orch = self.orchestrator()
        try:
            yield orch
        finally:
            orch.store.close()

    def _startup(self, orch: Orchestrator) -> None:
        now = self.clock()
        if not self._baseline_done(orch):
            self._register_baseline(orch, now)
        recovered = orch.recover(now)
        if recovered:
            _log(f"启动恢复：{len(recovered)} 款回到待处理状态")

    def _baseline_done(self, orch: Orchestrator) -> bool:
        """基线标记按监听根隔离；旧库只有空 payload，按 dated 布局视为已登记。"""
        current = Path(self.cfg.watch_root).resolve()
        for event in orch.store.list_events(HISTORY_TASK_ID):
            if event.kind != BASELINE_EVENT:
                continue
            try:
                payload = json.loads(event.payload or "{}")
            except ValueError:
                payload = {}
            root = payload.get("root")
            if root is None:
                if self.cfg.watch_layout == "dated":
                    return True
                continue
            try:
                if Path(root).resolve() == current:
                    return True
            except OSError:
                continue
        return False

    def _register_baseline(self, orch: Orchestrator, now: float) -> None:
        """历史基线登记：逐款登记（每款一次提交，已登记的跳过），全部成功后写完成标记。

        中途中断或单款失败时不写标记，下次启动继续登记剩余的款，已登记的不受影响；
        完成后新出现的目录按新款处理（停机期间上传的款不会被误当历史）。
        """
        try:
            products = list(iter_products(self.cfg.watch_root, self.cfg.watch_layout))
        except OSError as exc:
            # 读不到监听目录时拒绝启动：否则已存在的历史款会在目录恢复后被当作新款处理
            raise RuntimeError(f"启动时无法读取监听目录 {self.cfg.watch_root}，拒绝启动") from exc
        added = failed = 0
        for product in products:
            try:
                added += orch.register_history([product], now)
            except Exception as exc:
                failed += 1
                _log(f"登记历史款失败 {product}: {exc!r}")
        if failed:
            _log(f"历史基线未登记完（失败 {failed} 个），下次启动继续")
            return
        orch.store.append_event(HISTORY_TASK_ID, BASELINE_EVENT,
                                json.dumps({"root": str(Path(self.cfg.watch_root).resolve())},
                                           ensure_ascii=False), now)
        _log(f"历史基线登记完成：新登记 {added} 个（不自动处理）")

    def _drain(self, orch: Orchestrator, products: list[Path], now: float) -> list[Path]:
        """把落定的款交给 enqueue。运行中、待归档、人工接手中的款暂不入队，返回留待下一轮重试的款。

        入队出错（含 OSError）时记日志并清除该款的已处理快照，下一轮扫描会重新返回它。
        """
        retained: list[Path] = []
        for product in products:
            try:
                task = orch.store.get_task(task_id_of(product))
                if task is not None and task.status in ENQUEUE_REFUSED:
                    retained.append(product)
                    continue
                orch.enqueue_strict(product, now)
            except Exception as exc:
                _log(f"入队失败，下一轮重试 {product}: {exc!r}")
                self.watcher.forget(product)
        return retained

    def _take_all(self) -> list[Path]:
        items: list[Path] = []
        while True:
            try:
                items.append(self.work.get_nowait())
            except queue.Empty:
                return items

    def _worker(self) -> None:
        """工作线程：入队、过期检查、逐款执行。

        每轮 run_cycle 最多推进一款；停止事件只在两款之间检查，因此正在处理的款
        不会被中断。run_cycle 无事可做时等待 idle_seconds。
        """
        with self._open() as orch:
            retained: list[Path] = []
            while not self.stop.is_set():
                tid = ""
                # 先并入 retained：_drain 抛出任何异常时，已取出的款仍留在 retained，不丢
                batch = retained + self._take_all()
                retained = batch
                try:
                    now = self.clock()
                    retained = self._drain(orch, batch, now)
                    orch.expire_cycle(now)
                    tid = orch.run_cycle(now)
                except Exception as exc:  # 轮次级兜底，工作线程不能因单次异常退出
                    _log(f"执行轮次异常: {exc!r}")
                if not tid:
                    self.stop.wait(self.idle_seconds)

    def _consume(self) -> None:
        with self._open() as orch:
            def on_event(event: dict) -> None:
                action = parse_action(event)
                if action is not None:
                    orch.handle_card_action(action)

            while not self.stop.is_set():
                try:
                    # consume 不使用 run_fn 与 chat_id（lark-cli 无按群过滤），按签名传入
                    self.consume_fn(self.cfg.feishu.chat_id, on_event, _run_in(None),
                                    lark_cli=self.cfg.feishu.lark_cli,
                                    identity=getattr(self.cfg.feishu, "identity", ""),
                                    on_ready=lambda: mark_available(state_root(self.cfg), True))
                except CallbacksNotSubscribed as exc:
                    # 飞书应用没订阅 card.action.trigger：永久性配置问题，重试没有意义。
                    # 待处理卡改为不带按钮、审核走控制台，客户不需要做任何配置。
                    mark_available(state_root(self.cfg), False)
                    _log(f"卡片按钮不可用（{exc}），审核请走控制台")
                    return
                except Exception as exc:
                    _log(f"卡片回调监听异常: {exc!r}")
                if self.stop.wait(self.consume_retry_seconds):
                    return

    def serve(self, *, worker: bool = True) -> None:
        """常驻运行直到 stop 事件或 Ctrl+C。

        worker=False（--scan-only）时主线程直接入队，不启动执行/回调线程。
        优雅停止时先等工作线程把当前款跑完，再停止回调线程。
        """
        if worker:
            self.acquire_lock()
        threads: list[threading.Thread] = []
        worker_thread: threading.Thread | None = None

        def start(name: str, target: Callable[[], None]) -> threading.Thread:
            thread = threading.Thread(target=target, name=name, daemon=True)
            threads.append(thread)
            thread.start()
            return thread

        interrupted = False
        try:
            with self._open() as main_orch:
                self._startup(main_orch)
                if worker:
                    worker_thread = start("worker", self._worker)  # 必须在 recover 之后
                    if getattr(self.cfg.feishu, "callbacks", False):
                        # 先按「不可用」处理：上次运行的探测结果不可信，等 ready 标记再写回，
                        # 免得把带按钮的卡片发出去却收不到点击
                        mark_available(state_root(self.cfg), False)
                        start("callbacks", self._consume)
                retained: list[Path] = []
                while not self.stop.is_set():
                    try:
                        now = self.clock()
                        found = self.watcher.scan(now)
                        if worker:
                            for product in found:
                                self.work.put(product)
                        else:
                            retained = self._drain(main_orch, retained + found, now)
                    except Exception as exc:  # 扫描轮次级兜底：任何异常只记日志，监听不停
                        _log(f"扫描轮次异常: {exc!r}")
                    self.stop.wait(self.scan_seconds)
        except KeyboardInterrupt:
            interrupted = True
            self.stop.set()
            _log("收到中断，正在停止")
        finally:
            graceful = self.stop.is_set() and not interrupted
            if not graceful:
                self.stop.set()
            # 优雅停止：工作线程在看到停止事件后退出，先等当前款处理完成，不中途强杀。
            if worker_thread is not None:
                if graceful:
                    worker_thread.join()
                else:
                    worker_thread.join(THREAD_JOIN_SECONDS)
            for thread in threads:
                if thread is worker_thread:
                    continue
                thread.join(THREAD_JOIN_SECONDS)
                if thread.is_alive():
                    _log(f"线程 {thread.name} 未在 {THREAD_JOIN_SECONDS} 秒内退出，进程结束时强制终止")
            if graceful:
                _log("执行器已停止")
            if worker:
                self.release_lock()

    def run_once(self) -> str:
        """单轮：启动检查、扫描入队、过期检查、执行一款。返回执行的 task_id，无事可做为空串。"""
        # 单次运行没有“下一轮扫描”，已静置够 settle_seconds 的款当轮就要入队
        self.watcher.tracker.allow_mtime_seed = True
        self.acquire_lock()
        try:
            with self._open() as orch:
                self._startup(orch)
                now = self.clock()
                self._drain(orch, self.watcher.scan(now), now)
                orch.expire_cycle(now)
                return orch.run_cycle(now)
        finally:
            self.release_lock()
