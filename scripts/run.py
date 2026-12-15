"""商品图自动处理执行器（不再启动任何 HTTP 服务）。

控制台统一由 `scripts/console.py` 常驻在 8765；本进程只负责扫描、排队、执行与心跳。
config.yaml 中的相对路径以仓库根为基准解析，因此在任意工作目录执行均可。

  python scripts/run.py                   常驻：扫描入队、窗口内执行、心跳、卡片回调
  python scripts/run.py --once            扫描+入队+执行一轮+过期检查后退出
  python scripts/run.py --scan-only       常驻只扫描入队，不执行、不写心跳、不收回调
  python scripts/run.py --manual          启动前写 _run_now.flag，放行一次越窗处理
  python scripts/run.py --requeue TASK    failed 的款重新排队后退出
  python scripts/run.py --reopen TASK     manual_required/handed_off 的款重新排队后退出
  python scripts/run.py --resume-queue    清除连续失败暂停后退出
  python scripts/run.py --check-heartbeat 心跳过期退出码 1

优雅停止：
  控制台写 staging/service_stop.flag 后，执行器在当前款处理完成后退出；
  正在处理的款不会被中断。退出前清理该标记。force 停止由控制台直接终止进程树。

线程模型（每个线程各自创建 Store 与 Orchestrator，sqlite3 连接不跨线程）：
  主线程      每 5 秒扫描落定目录，把待入队的款交给工作线程
  worker      入队、过期检查、run_cycle（豆包执行可能很久）
  heartbeat   每 30 秒写一次心跳，不受 run_cycle 阻塞
  callbacks   消费飞书卡片回调

心跳只反映进程存活（心跳线程仍在写），不反映 worker 进度：豆包长任务期间心跳照常更新，
worker 卡死不会触发守护重启。心跳线程先于启动登记/恢复启动，登记大量历史款期间也不会被判死。
"""

import argparse
import contextlib
import dataclasses
import json
import queue
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from PIL import Image  # noqa: E402

from pipeline import state  # noqa: E402
from pipeline import prompts as prompt_store  # noqa: E402
from pipeline.callbacks import (CallbacksNotSubscribed, consume,  # noqa: E402
                                mark_available, parse_action)
from pipeline.config import Config, load_config  # noqa: E402
from pipeline.feishu import _run_in  # noqa: E402
from pipeline.health import heartbeat_stale, write_heartbeat  # noqa: E402
from pipeline.orchestrator import (ENQUEUE_REFUSED, Deps, Orchestrator,  # noqa: E402
                                   build_deps, local_now, task_id_of)
from pipeline.rules import rules_fingerprint  # noqa: E402
from pipeline.settle import (Snapshot, SettleTracker, has_ready_flag,  # noqa: E402
                             input_root, iter_products, snapshot)
from pipeline.store import Store  # noqa: E402
from pipeline.workspace import default_config_path  # noqa: E402

EXCLUDE_DIRS = {"新建文件夹", "抖音", "03_成图"}  # 产物子目录，不参与落定统计
EXCLUDE_EXT = {".psd", ".tmp", ".crdownload"}  # 设计稿与临时下载文件
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png")
MIN_IMAGE_EDGE = 600                           # 落定所需的最小长边（像素）
SCAN_SECONDS = 5.0
HEARTBEAT_SECONDS = 30.0
HEARTBEAT_MAX_AGE = 120
WORKER_IDLE_SECONDS = 5.0
CONSUME_RETRY_SECONDS = 10.0
THREAD_JOIN_SECONDS = 5.0
DB_FILE = "state.db"
HEARTBEAT_FILE = "heartbeat.json"
RUN_NOW_FLAG = "_run_now.flag"
STOP_FLAG = "service_stop.flag"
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
    """常驻服务。各线程自行创建 Store/Orchestrator；跨线程只通过 work 队列与 stop 事件通信。"""

    def __init__(self, cfg: Config, db_path: Path, deps: Deps, *, heartbeat_path: Path,
                 run_now_path: Path, stop_flag_path: Path | None = None,
                 rules_fp: str | None = None,
                 clock: Callable[[], float] = local_now,
                 scan_seconds: float = SCAN_SECONDS,
                 heartbeat_seconds: float = HEARTBEAT_SECONDS,
                 idle_seconds: float = WORKER_IDLE_SECONDS,
                 consume_fn: Callable = consume,
                 consume_retry_seconds: float = CONSUME_RETRY_SECONDS):
        self.cfg = cfg
        self.db_path = Path(db_path)
        self.deps = deps
        self.heartbeat_path = Path(heartbeat_path)
        self.run_now_path = Path(run_now_path)
        self.stop_flag_path = (Path(stop_flag_path) if stop_flag_path is not None
                               else self.heartbeat_path.with_name(STOP_FLAG))

        self.rules_fp = rules_fp if rules_fp is not None else rules_fingerprint(
            ROOT / "assets" / "rules", prompt_store.root_of(cfg))
        self.clock = clock
        self.scan_seconds = scan_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self.idle_seconds = idle_seconds
        self.consume_fn = consume_fn
        self.consume_retry_seconds = consume_retry_seconds
        self.watcher = Watcher(cfg.watch_root, cfg.settle_seconds,
                               layout=cfg.watch_layout, input_dir=cfg.input_dir)
        self.work: queue.Queue[Path] = queue.Queue()
        self.stop = threading.Event()

    def init_store(self) -> None:
        """建库与建表（幂等）。"""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        store = Store(self.db_path)
        try:
            store.init()
        finally:
            store.close()

    def orchestrator(self) -> Orchestrator:
        """新建一个带独立 Store 连接的 Orchestrator，调用方须在使用它的线程中创建。"""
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

    def _stop_requested(self) -> bool:
        try:
            return self.stop_flag_path.exists()
        except OSError:
            return False

    def _clear_stop_flag(self) -> None:
        try:
            self.stop_flag_path.unlink(missing_ok=True)
        except OSError as exc:
            _log(f"清理停止标记失败: {exc!r}")

    def _take_all(self) -> list[Path]:
        items: list[Path] = []
        while True:
            try:
                items.append(self.work.get_nowait())
            except queue.Empty:
                return items

    def _worker(self) -> None:
        """工作线程：入队、过期检查、逐款执行。

        每轮 run_cycle 最多推进一款；停止标记只在两款之间检查，因此正在处理的款
        不会被中断。run_cycle 无事可做时等待 idle_seconds。
        """
        with self._open() as orch:
            retained: list[Path] = []
            while not self.stop.is_set() and not self._stop_requested():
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

    def _heartbeat(self) -> None:
        store = Store(self.db_path)
        try:
            while True:
                queue_len, current = 0, ""
                try:
                    tasks = store.list_tasks()
                    queue_len = sum(1 for t in tasks if t.status in (state.QUEUED, state.RETRYING))
                    current = next((t.product for t in tasks if t.status in state.RUNNING), "")
                except sqlite3.Error as exc:
                    _log(f"心跳读取队列失败（仍写心跳）: {exc!r}")
                try:
                    write_heartbeat(self.heartbeat_path, queue_len, current, self.clock())
                except OSError as exc:
                    _log(f"心跳写入失败: {exc!r}")
                if self.stop.wait(self.heartbeat_seconds):
                    return
        finally:
            store.close()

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
                                    on_ready=lambda: mark_available(self.cfg.staging_root, True))
                except CallbacksNotSubscribed as exc:
                    # 飞书应用没订阅 card.action.trigger：永久性配置问题，重试没有意义。
                    # 卡片改为不带按钮、审核走控制台，客户不需要做任何配置。
                    mark_available(self.cfg.staging_root, False)
                    _log(f"卡片按钮不可用（{exc}），审核请走控制台")
                    return
                except Exception as exc:
                    _log(f"卡片回调监听异常: {exc!r}")
                if self.stop.wait(self.consume_retry_seconds):
                    return

    def serve(self, *, worker: bool = True) -> None:
        """常驻运行直到 Ctrl+C 或 service_stop.flag。

        worker=False（--scan-only）时主线程直接入队，不启动执行/心跳/回调线程。
        优雅停止时先等工作线程把当前款跑完，再停止心跳与回调，最后清理标记。
        """
        threads: list[threading.Thread] = []
        worker_thread: threading.Thread | None = None

        def start(name: str, target: Callable[[], None]) -> threading.Thread:
            thread = threading.Thread(target=target, name=name, daemon=True)
            threads.append(thread)
            thread.start()
            return thread

        interrupted = False
        try:
            if worker:
                start("heartbeat", self._heartbeat)  # 先于启动登记/恢复，避免长时间登记被守护判死
            with self._open() as main_orch:
                self._startup(main_orch)
                if worker:
                    worker_thread = start("worker", self._worker)  # 必须在 recover 之后
                    if getattr(self.cfg.feishu, "callbacks", False):
                        # 先按「不可用」处理：上次运行的探测结果不可信，等 ready 标记再写回，
                        # 免得把带按钮的卡片发出去却收不到点击
                        mark_available(self.cfg.staging_root, False)
                        start("callbacks", self._consume)
                retained: list[Path] = []
                while not self.stop.is_set() and not self._stop_requested():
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
            _log("收到中断，正在停止")
        finally:
            graceful = self._stop_requested() and not interrupted
            if not graceful:
                self.stop.set()
            # 优雅停止：stop 事件尚未置位，心跳继续写；工作线程在两款之间看到标记后退出。
            if worker_thread is not None:
                if graceful:
                    worker_thread.join()  # 不设超时：等当前款处理完成，不中途强杀
                else:
                    worker_thread.join(THREAD_JOIN_SECONDS)
            self.stop.set()
            for thread in threads:
                if thread is worker_thread:
                    continue
                thread.join(THREAD_JOIN_SECONDS)
                if thread.is_alive():
                    _log(f"线程 {thread.name} 未在 {THREAD_JOIN_SECONDS} 秒内退出，进程结束时强制终止")
            if graceful:
                self._clear_stop_flag()
                _log("执行器已按请求停止")

    def run_once(self) -> str:
        """单轮：启动检查、扫描入队、过期检查、执行一款。返回执行的 task_id，无事可做为空串。"""
        # 单次运行没有“下一轮扫描”，已静置够 settle_seconds 的款当轮就要入队
        self.watcher.tracker.allow_mtime_seed = True
        with self._open() as orch:
            self._startup(orch)
            now = self.clock()
            self._drain(orch, self.watcher.scan(now), now)
            orch.expire_cycle(now)
            return orch.run_cycle(now)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="商品图自动处理服务")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="跑一轮后退出")
    mode.add_argument("--scan-only", action="store_true", help="常驻只扫描与入队，不执行")
    mode.add_argument("--requeue", metavar="TASK", help="failed 的款重新排队后退出")
    mode.add_argument("--reopen", metavar="TASK", help="manual_required/handed_off 的款重新排队后退出")
    mode.add_argument("--resume-queue", action="store_true", help="清除连续失败暂停后退出")
    mode.add_argument("--check-heartbeat", action="store_true", help="心跳过期返回退出码 1")
    parser.add_argument("--config", help="配置文件路径；默认工作区的 config.yaml")
    parser.add_argument("--manual", action="store_true",
                        help="启动前写 _run_now.flag，放行一次越窗处理（也可由控制台写该标记）")
    parser.add_argument("--max-tasks", type=int, default=1,
                        help="与 --once 同用：最多处理几款（默认 1）")
    return parser


def run_cli(argv: list[str], svc: Service) -> int:
    args = build_parser().parse_args(argv)
    if args.check_heartbeat:
        return 1 if heartbeat_stale(svc.heartbeat_path, svc.clock(), HEARTBEAT_MAX_AGE) else 0

    svc.init_store()
    if args.requeue is not None or args.reopen is not None:
        task_id = args.requeue if args.requeue is not None else args.reopen
        with svc._open() as orch:
            try:
                if args.requeue is not None:
                    orch.requeue(task_id)
                else:
                    orch.reopen(task_id)
            except state.IllegalTransition as exc:
                print(f"无法重新排队 {task_id}：{exc}")
                return 1
        print(f"已重新排队 {task_id}")
        return 0
    if args.resume_queue:
        with svc._open() as orch:
            resumed = orch.resume_queue()
        print("队列已恢复" if resumed else "队列未处于暂停状态，无需恢复")
        return 0
    if args.once:
        for _ in range(max(1, args.max_tasks)):
            task_id = svc.run_once()
            print(f"本轮执行：{task_id or '（无可执行的款）'}")
            if not task_id:
                break
        return 0
    svc.serve(worker=not args.scan_only)
    return 0


def resolve_paths(cfg: Config) -> Config:
    """相对路径以仓库根解析。"""
    def absolute(path: Path) -> Path:
        return path if path.is_absolute() else REPO_ROOT / path

    return dataclasses.replace(
        cfg,
        watch_root=absolute(cfg.watch_root),
        staging_root=absolute(cfg.staging_root),
        reference=dataclasses.replace(cfg.reference, archive_root=absolute(cfg.reference.archive_root)),
    )


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = build_parser().parse_args(argv)
    config_path = Path(args.config) if args.config else default_config_path()
    cfg = resolve_paths(load_config(config_path))
    # 执行窗口以 service.run_window 为准；旧配置没有 service 段时它回退到 watch.run_window。
    cfg = dataclasses.replace(cfg, run_window=cfg.service.run_window)
    staging = cfg.staging_root
    maintenance = bool(args.requeue or args.reopen or args.resume_queue or args.check_heartbeat)
    if args.manual and not maintenance:
        # 与控制台 /api/service/run-now 使用同一标记：窗口外也放行一款。
        flag = staging / RUN_NOW_FLAG
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.touch()
    # 守护任务每 5 分钟调用一次 --check-heartbeat：只读心跳，不构造真实依赖
    deps = None if args.check_heartbeat else build_deps(cfg)
    svc = Service(cfg, staging / DB_FILE, deps,
                  heartbeat_path=staging / HEARTBEAT_FILE,
                  run_now_path=staging / RUN_NOW_FLAG,
                  stop_flag_path=staging / STOP_FLAG,
                  scan_seconds=cfg.service.scan_seconds)
    return run_cli(argv, svc)


if __name__ == "__main__":
    sys.exit(main())
