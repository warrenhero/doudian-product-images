"""执行器生命周期：由统一控制台以 detached 子进程拉起 scripts/run.py。

控制台自身常驻；执行器可以随时启动/停止。停止一律先写 ``service_stop.flag``，
run.py 在当前款处理完成后退出，不中途强杀。只有显式 ``force`` 才终止进程树。

状态以 PID + 心跳共同判断：PID 用来判断本控制台拉起的进程是否还活着，心跳兼容
用户手工启动的 run.py。所有标记文件都在工作区 staging 目录下。
"""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import state
from .orchestrator import Orchestrator, local_now
from .store import Store
from .proc import no_window

ROOT = Path(__file__).resolve().parents[2]
SERVICE_PID_FILE = "service.pid"
SERVICE_STOP_FLAG = "service_stop.flag"
SERVICE_RESTART_FLAG = "service.restart"
SERVICE_MANUAL_FLAG = "service.manual"
RUN_NOW_FLAG = "_run_now.flag"
HEARTBEAT_FILE = "heartbeat.json"
EXECUTOR_LOG = "executor.log"
HEARTBEAT_MAX_AGE = 120
SCHEDULER_SECONDS = 5.0


def _pid_alive(pid: int | None) -> bool:
    """跨平台判断 PID 是否仍存活；Windows 用 OpenProcess + STILL_ACTIVE。"""
    if not pid or int(pid) <= 0:
        return False
    pid = int(pid)
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class ServiceManager:
    """管理 run.py 子进程、调度线程与 staging 标记。"""

    def __init__(self, cfg, config_path: Path, *, python: str | None = None,
                 clock=local_now):
        self.cfg = cfg
        # 子进程以技能根为 cwd 启动，配置路径必须先转绝对路径，否则相对路径会指错。
        self.config_path = Path(config_path).resolve()
        self.staging = Path(cfg.staging_root)
        self.python = python or sys.executable
        self.clock = clock
        self._lock = threading.RLock()
        self._scheduler_stop = threading.Event()
        self._scheduler: threading.Thread | None = None
        self._paused = False
        self._restart_pending = False
        # 手动启动：不受自动开关与运行窗口约束，一直保持到用户停止或重启。
        self._manual_run = False
        # 已退出执行器遗留的心跳文件不应再被当成"运行中"；只认此时间之后写入的心跳。
        self._ignore_heartbeat_before = 0.0
        self._startup_reconcile()
        # 手动启动状态跨控制台重启保留；进程已经退出则清掉残留标记，避免自动复活。
        if self._manual_flag().exists():
            if self.status()["running"]:
                self._manual_run = True
            else:
                self._clear_manual_flag()

    # ------------------------------------------------------------ 标记文件

    def _path(self, name: str) -> Path:
        return self.staging / name

    def _read_pid(self) -> int | None:
        try:
            return int(self._path(SERVICE_PID_FILE).read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None

    def _write_pid(self, pid: int) -> None:
        self.staging.mkdir(parents=True, exist_ok=True)
        path = self._path(SERVICE_PID_FILE)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(str(int(pid)), encoding="utf-8")
        os.replace(tmp, path)

    def _clear_pid(self) -> None:
        try:
            self._path(SERVICE_PID_FILE).unlink(missing_ok=True)
        except OSError:
            pass

    def _read_heartbeat(self) -> tuple[dict, int | None]:
        path = self._path(HEARTBEAT_FILE)
        try:
            stat = path.stat()
            if stat.st_mtime <= self._ignore_heartbeat_before:
                return {}, None
            data = json.loads(path.read_text(encoding="utf-8"))
            at = float(data.get("at", 0))
        except (OSError, ValueError, TypeError):
            return {}, None
        return data, max(0, round(self.clock() - at))

    def _stop_flag(self) -> Path:
        return self._path(SERVICE_STOP_FLAG)

    def _manual_flag(self) -> Path:
        return self._path(SERVICE_MANUAL_FLAG)

    def _set_manual_flag(self, enabled: bool) -> None:
        try:
            if enabled:
                self.staging.mkdir(parents=True, exist_ok=True)
                self._manual_flag().touch()
            else:
                self._manual_flag().unlink(missing_ok=True)
        except OSError:
            pass

    def _clear_manual_flag(self) -> None:
        self._set_manual_flag(False)

    def _startup_reconcile(self) -> None:
        """控制台启动时清理上一次遗留的停止标记；执行器还活着时保留。

        没有 PID 文件说明可能是用户手工启动的 run.py，此时不碰心跳，交由心跳判断。
        """
        pid = self._read_pid()
        if pid is None:
            return
        if not _pid_alive(pid):
            self._ignore_heartbeat_before = time.time()
            self._clear_pid()
            try:
                self._stop_flag().unlink(missing_ok=True)
            except OSError:
                pass

    # ------------------------------------------------------------ 状态

    def status(self) -> dict:
        pid = self._read_pid()
        heartbeat, age = self._read_heartbeat()
        if pid is not None:
            # 本控制台拉起过执行器：PID 一旦退出就以 PID 为准，避免残留心跳继续显示运行中。
            alive = _pid_alive(pid)
            if not alive:
                self._ignore_heartbeat_before = time.time()
                self._clear_pid()
                pid = None
            running = alive
        else:
            # 手工启动的 run.py 没有 PID 文件，用心跳兜底。
            running = age is not None and age <= HEARTBEAT_MAX_AGE
        stopping = running and self._stop_flag().exists()
        return {
            "auto_enabled": bool(self.cfg.service.auto_enabled),
            "run_window": [t.strftime("%H:%M") for t in self.cfg.service.run_window],
            "scan_seconds": self.cfg.service.scan_seconds,
            "running": running,
            "pid": pid,
            "tracked": pid is not None,
            "heartbeat_age": age,
            "queue": heartbeat.get("queue"),
            "current": heartbeat.get("current") or "",
            "stopping": stopping,
            "paused": self._paused,
            "manual_run": self._manual_run,
            "in_window": self._in_window(),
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

    def start(self, *, manual: bool = True) -> tuple[dict, str]:
        with self._lock:
            st = self.status()
            if st["running"]:
                return st, "already_running"
            self._paused = False
            self._restart_pending = False
            self._manual_run = manual
            self._clear_pid()
            try:
                self._stop_flag().unlink(missing_ok=True)
                self._path(SERVICE_RESTART_FLAG).unlink(missing_ok=True)
            except OSError:
                pass
            self._spawn()
            self._set_manual_flag(manual)
            return self.status(), "started"

    def _spawn(self) -> None:
        if not self.config_path.is_file():
            raise FileNotFoundError(f"配置文件不存在：{self.config_path}")
        self.staging.mkdir(parents=True, exist_ok=True)
        command = [str(self.python), str(ROOT / "scripts" / "run.py"),
                   "--config", str(self.config_path)]
        flags = 0
        if os.name == "nt":
            flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        log = open(self._path(EXECUTOR_LOG), "ab")
        env = os.environ.copy()
        env.setdefault("PYTHONIOENCODING", "utf-8")  # 执行器日志统一 UTF-8，避免中文乱码
        try:
            proc = subprocess.Popen(
                command, cwd=str(ROOT), stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, env=env,
                creationflags=flags, close_fds=True,
            )
        finally:
            log.close()
        self._write_pid(proc.pid)

    def request_stop(self, *, force: bool = False) -> tuple[dict, str]:
        """请求停止。默认优雅：当前款完成后退出；force 才终止进程树。"""
        with self._lock:
            self._paused = True
            self._manual_run = False
            self._clear_manual_flag()
            self._restart_pending = False
            st = self.status()
            if force:
                pid = st.get("pid")
                if not pid:
                    # 手工启动的 run.py 没有 PID：只能退回优雅停止。
                    if st["running"]:
                        try:
                            self._stop_flag().touch()
                        except OSError as exc:
                            raise RuntimeError(f"写入停止标记失败：{exc}") from exc
                        return self.status(), "stopping"
                    return self.status(), "not_running"
                self._terminate(pid)
                self._ignore_heartbeat_before = time.time()
                self._clear_pid()
                try:
                    self._stop_flag().unlink(missing_ok=True)
                except OSError:
                    pass
                return self.status(), "forced"
            if not st["running"]:
                return st, "not_running"
            try:
                self._stop_flag().touch()
            except OSError as exc:
                raise RuntimeError(f"写入停止标记失败：{exc}") from exc
            return self.status(), "stopping"

    def _terminate(self, pid: int) -> None:
        if os.name == "nt":
            try:
                subprocess.run(["taskkill", "/PID", str(int(pid)), "/T", "/F"],
                               capture_output=True, timeout=15,
                               creationflags=no_window())
                return
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            os.kill(int(pid), 9 if os.name != "nt" else 15)
        except OSError:
            pass

    def restart(self) -> tuple[dict, str]:
        """先让当前款跑完再启动新进程；由调度线程在旧进程退出后接续。"""
        with self._lock:
            st = self.status()
            if not st["running"]:
                self._paused = False
                self._restart_pending = False
                # 沿用原手动/自动语义：自动模式下重启不应变成"永久手动"，交给运行窗口管；
                # 关掉自动时只有手动运行才能常驻。
                self._manual_run = bool(st.get("manual_run")) or not self.cfg.service.auto_enabled
                try:
                    self._stop_flag().unlink(missing_ok=True)
                except OSError:
                    pass
                self._spawn()
                self._set_manual_flag(self._manual_run)
                return self.status(), "started"
            self._paused = False
            self._restart_pending = True
            try:
                self._stop_flag().touch()
            except OSError as exc:
                raise RuntimeError(f"写入停止标记失败：{exc}") from exc
            return self.status(), "restarting"

    def run_now(self) -> tuple[dict, str]:
        """确保执行器在跑，并放行一次越窗处理。"""
        with self._lock:
            st = self.status()
            started = False
            # 先写标记再启动：避免调度线程在子进程刚起来时抢先写入停止标记。
            try:
                self._path(RUN_NOW_FLAG).touch()
            except OSError as exc:
                raise RuntimeError(f"写入立即处理标记失败：{exc}") from exc
            if not st["running"]:
                self._paused = False
                self._restart_pending = False
                try:
                    self._stop_flag().unlink(missing_ok=True)
                except OSError:
                    pass
                try:
                    self._spawn()
                except Exception:
                    try:
                        self._path(RUN_NOW_FLAG).unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise
                started = True
            else:
                self._paused = False
                # 用户明确要求立即处理，撤销进行中的停止请求
                try:
                    self._stop_flag().unlink(missing_ok=True)
                except OSError:
                    pass
            return self.status(), "started" if started else "requested"

    # ------------------------------------------------------------ 调度

    def set_config(self, cfg) -> None:
        with self._lock:
            was_auto = bool(getattr(self.cfg.service, "auto_enabled", False))
            self.cfg = cfg
            # 用户刚刚打开「自动处理」：清掉之前手动停止留下的暂停标记，
            # 否则调度线程会一直认为用户要停，到点也不会自动启动。
            if not was_auto and cfg.service.auto_enabled:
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
            st = self.status()
            if self._restart_pending:
                if not st["running"]:
                    try:
                        self._stop_flag().unlink(missing_ok=True)
                    except OSError:
                        pass
                    self._restart_pending = False
                    self._paused = False
                    self._spawn()
                return
            want = (not self._paused
                    and (self._manual_run
                         or (self.cfg.service.auto_enabled and self._in_window())))
            if want and not st["running"]:
                self._paused = False
                try:
                    self._stop_flag().unlink(missing_ok=True)
                except OSError:
                    pass
                self._spawn()
            elif (not want and st["running"] and not st["stopping"]
                  and not self._path(RUN_NOW_FLAG).exists()
                  and not self._has_immediate_work()):
                # _run_now.flag 存在时不要停止：可能是“立即处理”刚启动，执行器还没跑到
                # 该标记；标记由 orchestrator 处理完一款后删除，之后调度才恢复自动停止。
                try:
                    self._stop_flag().touch()
                except OSError:
                    pass

    def _has_immediate_work(self) -> bool:
        """排队/重试中的款是否仍带未结束的立即处理请求（含验收未过后的重试）。

        立即处理的标记在款开跑时就被消费，重试轮次靠事件续记；此时不能停执行器。
        读库失败按无任务处理，退回原来的停止行为。
        """
        db = self._path("state.db")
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
        """停止调度线程；控制台退出时顺手请求执行器在当前款完成后停止。"""
        self._scheduler_stop.set()
        if self._scheduler is not None:
            self._scheduler.join(3)
        if write_stop and self.status()["running"]:
            self._manual_run = False
            self._clear_manual_flag()
            try:
                self._stop_flag().touch()
            except OSError:
                pass
