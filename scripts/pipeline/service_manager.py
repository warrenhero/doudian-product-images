"""执行器生命周期（进程内）：控制台常驻，执行器按需作为同进程后台线程启动/停止。

不再拉起 run.py 子进程，也不再使用 PID 文件、heartbeat.json、service_stop.flag、
service.manual、service.restart 等标记文件：执行器状态只存在内存里，队列/当前款
直接从状态库读取。停止先请求优雅退出（当前款完成后线程结束），force 也走同一路径
（单进程内无法强杀线程，正在调用的外部 CLI 返回后退出）。

调度线程每 5 秒根据「自动开关 + 运行窗口 + 手动启动/暂停 + 重启请求」决定是否启动执行器。
"""

from __future__ import annotations

import json
import threading
import sys
import time
from pathlib import Path

from . import state
from .executor import Service
from .orchestrator import Orchestrator, build_deps, local_now
from .state_paths import DB_FILE, state_file
from .prompts import root_of
from .rules import rules_fingerprint
from .store import Store

ROOT = Path(__file__).resolve().parents[2]
SCHEDULER_SECONDS = 5.0


class ServiceManager:
    """管理进程内执行器线程、调度线程与手动/自动启停状态。"""

    def __init__(self, cfg, config_path: Path, *, python: str | None = None,
                 clock=local_now, deps=None):
        self.cfg = cfg
        self.config_path = Path(config_path).resolve()
        self.staging = Path(cfg.staging_root)
        self.db_path = state_file(cfg, DB_FILE)
        self.python = python or sys.executable
        self.clock = clock
        self._deps = deps
        self._lock = threading.RLock()
        self._scheduler_stop = threading.Event()
        self._scheduler: threading.Thread | None = None
        self._paused = False
        self._restart_pending = False
        # 退出/更新期间禁止再启动执行器，避免与新版本文件替换交叉执行。
        self._exiting = False
        # 手动启动：不受自动开关与运行窗口约束，一直保持到用户停止或重启。
        self._manual_run = False
        self._service: Service | None = None
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------ 内部状态

    def _running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def _queue_state(self) -> tuple[int | None, str]:
        """从状态库读取排队数与当前处理中的款（失败时返回空）。"""
        db = self.db_path
        if not db.is_file():
            return 0, ""
        try:
            store = Store(db)
            try:
                tasks = store.list_tasks()
                queue_len = sum(1 for t in tasks if t.status in (state.QUEUED, state.RETRYING))
                current = next((t.product for t in tasks if t.status in state.RUNNING), "")
                return queue_len, current
            finally:
                store.close()
        except Exception:
            return None, ""

    def _stop_service(self) -> None:
        """向进程内执行器发出优雅停止请求（测试可替换此方法观察调用）。"""
        if self._service is not None:
            self._service.request_stop()

    # ------------------------------------------------------------ 状态

    def status(self) -> dict:
        with self._lock:
            running = self._running()
            stopping = bool(running and self._service is not None
                            and self._service.stop_requested)
            if not running and self._thread is not None:
                # 线程已自然退出：清理引用
                self._service = None
                self._thread = None
        queue, current = self._queue_state()
        return {
            "auto_enabled": bool(self.cfg.service.auto_enabled),
            "run_window": [t.strftime("%H:%M") for t in self.cfg.service.run_window],
            "scan_seconds": self.cfg.service.scan_seconds,
            "running": running,
            "pid": None,
            "tracked": running,
            "heartbeat_age": 0 if running else None,
            "queue": queue,
            "current": current if running else "",
            "stopping": stopping,
            "paused": self._paused,
            "manual_run": self._manual_run,
            "in_window": self._in_window(),
            "exiting": self._exiting,
            "config_path": str(self.config_path),
        }

    def _in_window(self) -> bool:
        try:
            now = self.clock()
            start, end = self.cfg.service.run_window
            lo = start.hour * 3600 + start.minute * 60
            hi = end.hour * 3600 + end.minute * 60
            tod = now % 86400
            return (lo <= tod < hi) if lo <= hi else (tod >= lo or tod < hi)
        except Exception:
            return False

    # ------------------------------------------------------------ 启动/停止

    def _ensure_active(self) -> None:
        if self._exiting:
            raise RuntimeError("控制台正在退出，无法启动或重启执行器")

    def begin_shutdown(self) -> None:
        """控制台开始退出/应用更新：永久禁止再拉起执行器，并请求当前款完成后停止。"""
        with self._lock:
            self._exiting = True
            self._paused = True
            self._manual_run = False
            self._restart_pending = False
            if self._service is not None:
                self._stop_service()

    def start(self, *, manual: bool = True) -> tuple[dict, str]:
        with self._lock:
            self._ensure_active()
            st = self.status()
            if st["running"]:
                return st, "already_running"
            self._paused = False
            self._restart_pending = False
            self._manual_run = manual
            self._spawn()
            return self.status(), "started"

    def _spawn(self) -> None:
        """在当前进程内启动执行器线程。"""
        self._ensure_active()
        if not self.config_path.is_file():
            raise FileNotFoundError(f"配置文件不存在：{self.config_path}")
        self.staging.mkdir(parents=True, exist_ok=True)
        deps = self._deps if self._deps is not None else build_deps(self.cfg)
        service = Service(
            self.cfg, self.db_path, deps,
            run_now_path=None,
            rules_fp=rules_fingerprint(ROOT / "assets" / "rules", root_of(self.cfg)),
            clock=self.clock,
            scan_seconds=getattr(self.cfg.service, "scan_seconds", 5),
        )
        thread = threading.Thread(target=self._run_service, args=(service,),
                                  name="executor-worker", daemon=True)
        try:
            service.acquire_lock()
            thread.start()
        except Exception:
            service.release_lock()
            raise
        self._service = service
        self._thread = thread

    def _run_service(self, service: Service) -> None:
        try:
            service.serve(worker=True)
        except Exception as exc:  # 线程级兜底：执行器退出不能让控制台崩掉
            sys.stderr.write(f"[service] 执行器异常退出: {type(exc).__name__}: {exc}\n")

    def request_stop(self, *, force: bool = False) -> tuple[dict, str]:
        """请求停止。进程内执行器在当前款完成后退出；force 加快返回但不强杀线程。"""
        with self._lock:
            self._paused = True
            self._manual_run = False
            self._restart_pending = False
            st = self.status()
            if not st["running"]:
                return st, "not_running"
            self._stop_service()
            return self.status(), "forced" if force else "stopping"

    def restart(self) -> tuple[dict, str]:
        """先让当前款跑完再在当前进程内重新启动执行器；由调度线程在旧线程退出后接续。"""
        with self._lock:
            self._ensure_active()
            st = self.status()
            if not st["running"]:
                self._paused = False
                self._restart_pending = False
                # 沿用原手动/自动语义：自动模式下重启不应变成"永久手动"，交给运行窗口管；
                # 关掉自动时只有手动运行才能常驻。
                self._manual_run = bool(st.get("manual_run")) or not self.cfg.service.auto_enabled
                self._spawn()
                return self.status(), "started"
            self._paused = False
            self._restart_pending = True
            self._stop_service()
            return self.status(), "restarting"

    def run_now(self) -> tuple[dict, str]:
        """确保执行器在跑，并给队列里的款写入立即处理标记（越窗优先执行）。"""
        with self._lock:
            self._ensure_active()
            self._mark_run_now()
            st = self.status()
            started = False
            if not st["running"]:
                self._paused = False
                self._restart_pending = False
                self._spawn()
                started = True
            else:
                self._paused = False
            return self.status(), "started" if started else "requested"

    def _mark_run_now(self) -> None:
        db = self.db_path
        if not db.is_file():
            return
        try:
            store = Store(db)
            try:
                orch = Orchestrator(self.cfg, store, self._deps, rules_fp="")
                now = self.clock()
                if orch._is_paused():
                    orch.resume_queue(now)
                for status in (state.QUEUED, state.RETRYING):
                    for task in store.list_tasks(status):
                        if not orch._immediate_requested(task):
                            store.append_event(task.task_id, "run_now",
                                               json.dumps({"version": task.version}), now)
            finally:
                store.close()
        except Exception:
            pass

    # ------------------------------------------------------------ 调度

    def set_config(self, cfg, deps=None) -> None:
        with self._lock:
            was_auto = bool(getattr(getattr(self.cfg, "service", None),
                                    "auto_enabled", False))
            self.cfg = cfg
            if deps is not None:
                self._deps = deps
            # 用户刚刚打开「自动处理」：清掉之前手动停止留下的暂停标记，
            # 否则调度线程会一直认为用户要停，到点也不会自动启动。
            if not was_auto and getattr(getattr(cfg, "service", None),
                                        "auto_enabled", False):
                self._paused = False

    def start_scheduler(self) -> None:
        if self._scheduler is not None and self._scheduler.is_alive():
            return
        self._scheduler_stop.clear()
        self._scheduler = threading.Thread(target=self._schedule_loop,
                                           name="service-scheduler", daemon=True)
        self._scheduler.start()

    def _schedule_loop(self) -> None:
        while not self._scheduler_stop.wait(SCHEDULER_SECONDS):
            try:
                self.tick()
            except Exception as exc:  # 调度异常只记日志，面板继续工作
                sys.stderr.write(f"[service] 调度异常: {type(exc).__name__}: {exc}\n")

    def tick(self) -> None:
        """自动开关 + 运行窗口 + 重启请求的单一决策点。"""
        with self._lock:
            if self._exiting:
                return
            st = self.status()
            if self._restart_pending:
                if not st["running"]:
                    self._restart_pending = False
                    self._paused = False
                    self._spawn()
                return
            want = (not self._paused
                    and (self._manual_run
                         or (self.cfg.service.auto_enabled and self._in_window())))
            if want and not st["running"]:
                self._paused = False
                self._spawn()
            elif (not want and st["running"] and not st["stopping"]
                  and not self._has_immediate_work()):
                self._stop_service()

    def _has_immediate_work(self) -> bool:
        """排队/重试中的款是否仍带未结束的立即处理请求（含验收未过后的重试）。"""
        db = self.db_path
        if not db.is_file():
            return False
        try:
            store = Store(db)
            try:
                orch = Orchestrator(self.cfg, store, None, rules_fp="")
                return any(orch._immediate_requested(task)
                           for status in (state.QUEUED, state.RETRYING)
                           for task in store.list_tasks(status))
            finally:
                store.close()
        except Exception:
            return False

    def shutdown(self, *, write_stop: bool = True) -> None:
        """停止调度线程；控制台退出时等当前款处理完再停止执行器。"""
        self._scheduler_stop.set()
        if self._scheduler is not None:
            self._scheduler.join(3)
        if write_stop and self.status()["running"]:
            self._manual_run = False
            self._stop_service()
            thread = self._thread
            if thread is not None and thread.is_alive():
                thread.join()
