"""编排器：入队与指纹、单款流水线（选图→精修→排版→验收）、送审/待处理卡与决策回调、启动恢复与队列暂停。

时间约定：所有 `now` 为本地时钟秒（见 `local_now`），`in_window` 取 `now % 86400` 作为本地当日秒数。
外部依赖全部经 `Deps` 注入；`build_deps` 把 cfg/rules 绑成真实实现。
所有状态写入都经 `_move`（即 state.transition 校验）；队列暂停与恢复记在 `__queue__` 的事件流水里。
"""

import hashlib
import json
import shutil
import sqlite3
import sys
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime, time as TimeOfDay
from pathlib import Path
from typing import Callable

from pipeline import (audit, classify, doubao_sessions, feishu, intake, layout,
                      progress as progress_file, refine, size_chart, staging, state, verify)
from pipeline import prompts as prompt_store
from pipeline.callbacks import CardAction, available, handle_action
from pipeline.config import Config
from pipeline.doubao import (DailyLimit, DailyLimitReached, _default_exec, command,
                             is_occupied, is_quota_exhausted, run_task)
from pipeline.feishu import build_blocked_card, build_reject_form
from pipeline.refine import RefineResult, variant_label
from pipeline.review_dashboard import UNLABELED_REASON
from pipeline.rules import load_rule, rules_fingerprint
from pipeline.select import Selection, parse_selection, render_prompt
from pipeline.settle import has_ready_flag, input_root
from pipeline.store import Store, Task
from pipeline.verify import Verdict, summarize
from pipeline.versioning import version_label

ROOT = Path(__file__).resolve().parents[2]
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png")
RETRY_LIMIT = 2
APPROVED_RETRY_SECONDS = 300
FAIL_PAUSE = 3
# enqueue 对这些状态不改动：运行中、归档中/待归档重试、人工接手中
ENQUEUE_REFUSED = state.RUNNING | {state.APPROVED, state.ARCHIVING,
                                   state.MANUAL_REQUIRED, state.HANDED_OFF}
QUEUE_TASK_ID = "__queue__"
OCCUPIED_ATTEMPTS = 3
OCCUPIED_WAIT_SECONDS = 10
SEND_ATTEMPTS = 3          # 飞书发送失败最多尝试 3 次（即重试 2 次）
SEND_RETRY_DELAY = 1.0
MAIN_OUTPUT = "主图.png"
DAILY_LIMIT_FILE = "daily_limit.json"  # 豆包每日出图计数，落在 staging.root 下
_HASH_CHUNK = 1 << 20


def batch_of(version: int) -> str:
    """批次号：<YYYYMMDD>-<两位版本号>。"""
    return f"{datetime.now():%Y%m%d}-{version:02d}"


class DoubaoOccupied(RuntimeError):
    """豆包连续被占用、选图放弃；该款记 failed，原因 doubao_occupied，计入连续失败暂停。"""


def local_now() -> float:
    """本地时钟秒：time.time() 减去 time.timezone（东八区为 +8 小时），使 now % 86400 即本地当日秒数。"""
    return time.time() - time.timezone


def in_window(now: float, window: tuple[TimeOfDay, TimeOfDay]) -> bool:
    """now % 86400 是否落在 [start, end) 内；start > end 视为跨午夜。"""
    start, end = window
    lo = start.hour * 3600 + start.minute * 60
    hi = end.hour * 3600 + end.minute * 60
    tod = now % 86400
    if lo <= hi:
        return lo <= tod < hi
    return tod >= lo or tod < hi


def task_id_of(product_dir: Path) -> str:
    """任务 ID 为 <日期>_<款名>，不随版本变化。"""
    product_dir = Path(product_dir)
    return f"{product_dir.parent.name}_{product_dir.name}"


def product_key(product_dir: Path) -> Path:
    """暂存目录的款键 <日期>/<款名>（spec §5.4），用于 staging、_work、_select 三处。"""
    product_dir = Path(product_dir)
    return Path(product_dir.parent.name) / product_dir.name


def _is_input_image(path: Path) -> bool:
    return (path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES
            and not path.name.startswith(("~$", ".")))


def _inputs(product_dir: Path, input_subdir: str = "") -> list[Path]:
    """款的原图输入目录下的图片，按文件名排序；不递归进 新建文件夹/抖音。"""
    source = input_root(product_dir, input_subdir)
    return sorted((p for p in source.iterdir() if _is_input_image(p)),
                  key=lambda p: p.name)


def _input_files(product_dir: Path, input_subdir: str = "") -> list[Path]:
    """输入目录下的全部有效文件（含表格），用于指纹。"""
    source = input_root(product_dir, input_subdir)
    return sorted((p for p in source.iterdir()
                   if p.is_file() and not p.name.startswith(("~$", "."))),
                  key=lambda p: p.name)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_HASH_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fingerprint(product_dir: Path, rules_fp: str, input_subdir: str = "") -> str:
    """输入指纹：文件名 + 大小 + 修改时间，排序后连同规则指纹再取 sha256。

    早先用内容 sha256，扫描时要把每张原图完整读一遍；几十款、每款十几张大图时
    一次扫描要读几个 GB，控制台点刷新就能明显卡住。文件名/大小/mtime 足够判断
    「资料有没有变」（复制、重新导出都会刷新 mtime），且一次扫描只做 stat。
    """
    digest = hashlib.sha256()
    for path in _input_files(product_dir, input_subdir):
        try:
            stat = path.stat()
        except OSError:
            continue
        digest.update(f"{path.name}\n{stat.st_size}\n{stat.st_mtime_ns}\n".encode("utf-8"))
    digest.update(rules_fp.encode("utf-8"))
    return digest.hexdigest()


def _reason(verdict: Verdict) -> str:
    """未通过原因的中文短句，复用 verify.summarize 的指标名映射。"""
    return summarize([verdict]).split("：", 1)[-1]


def _refined_names(refined: RefineResult) -> list[str]:
    paths = [a.path for a in refined.assets] or (
        ([refined.main_png] if refined.main_png is not None else []) + list(refined.detail_jpgs))
    return [p.name for p in paths]


def _purpose_names(selection: Selection, purpose: str) -> list[str]:
    """分类结果里指定用途的原图名，按文件名排序（与原始资料顺序一致）。"""
    return sorted(Path(name).name for name, value in selection.purposes.items()
                  if value == purpose)


def _size_status(vdir: Path, generated: bool, error: str) -> str:
    """送审卡上的尺码表状态：带置信度与识别警告，提醒对着原图核对。"""
    if not generated:
        return "生成失败，请核对原图" if error else "未提供"
    path = Path(vdir) / "size" / "尺码表数据.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "已生成"
    try:
        confidence = float(data.get("confidence") or 0)
    except (TypeError, ValueError):
        confidence = 0.0
    text = "已生成"
    if 0 < confidence < 0.95:
        text += f"（置信度 {confidence:.2f}）"
    warnings = "；".join(str(w) for w in (data.get("warnings") or []) if w)
    if warnings:
        text += "，请核对：" + (warnings[:70] + "…" if len(warnings) > 70 else warnings)
    else:
        note = str(data.get("notes") or "").strip()
        if note:
            text += "：" + (note[:60] + "…" if len(note) > 60 else note)
    return text


def _fresh_dir(path: Path) -> Path:
    """每次调用都得到一个空目录，避免豆包产物串款或串版。"""
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)
    return path


def review_keys(selection: Selection) -> dict[str, str]:
    """看板分组键 → 原图文件名：main[:颜色]、detail:<序号>、wash:<序号>。"""
    keys: dict[str, str] = {}
    groups = selection.colors if selection.multi_color and selection.colors \
        else [type("G", (), {"name": "", "main": selection.main})()]
    for group in groups:
        keys[f"main:{group.name}" if group.name else "main"] = Path(group.main).name
    for index, name in enumerate(selection.details, start=1):
        keys[f"detail:{index}"] = Path(name).name
    for index, name in enumerate(_purpose_names(selection, "wash_label"), start=1):
        keys[f"wash:{index}"] = Path(name).name
    return keys


def _exec_doubao(cmd: list[str], cwd: Path, timeout: int, remind: Callable[[], None],
                 stdin_text: str | None = None,
                 limit: DailyLimit | None = None) -> tuple[int, str]:
    """调用豆包；被占用则等待 10 秒重试，共 3 次仍占用则提醒群并抛 DoubaoOccupied。

    limit 非空时先取一个当日额度，今天的出图次数已用完则抛 DailyLimitReached。
    """
    if limit is not None and not limit.take():
        raise DailyLimitReached("今天的出图次数已达上限")
    for attempt in range(1, OCCUPIED_ATTEMPTS + 1):
        code, output = _default_exec(cmd, cwd, timeout, stdin_text)
        if not is_occupied(output):
            return code, output
        if attempt < OCCUPIED_ATTEMPTS:
            time.sleep(OCCUPIED_WAIT_SECONDS)
            if limit is not None and not limit.take():
                raise DailyLimitReached("今天的出图次数已达上限")
    remind()
    raise DoubaoOccupied("豆包连续被占用")


@dataclass
class Deps:
    """编排器的外部依赖，真实实现见 build_deps，测试替换为桩。

    select_fn(product_dir, version) -> Selection（豆包占用由它内部重试，仍占用则抛 DoubaoOccupied）
    refine_fn(product_dir, selection, version, *, feedback, only, progress, reuse) -> RefineResult
        （逐图失败记入 failures，不抛；progress(done, total, current) 上报逐张进度；
          reuse 为真时复用已有成品，只补缺失的图）
    verify_main_fn(product, original, category) -> Verdict
    verify_detail_fn(product, original) -> Verdict
    layout_fn(refined, out_dir, category, material) -> list[Path]
    size_fn(product_dir, selection, out_dir) -> list[Path]
        （无尺码表返回 []；识别/渲染失败抛异常，由编排器记录后继续送审）
    archive_fn(staging_dir, product_dir, backup_dir, category) -> 任意（归档由它完成，不写 .status）
    notify_fn(card) -> message_id（发送卡片）
    run_doubao: 豆包执行函数，真实实现把它交给 refine/select 作为 run_fn；编排器本身不调用
    upload_fn(path) -> img_key
    send_images_fn(paths) -> 成功发送的 message_id 列表
    send_text_fn(text) -> message_id
    """

    select_fn: Callable[[Path, int], Selection]
    refine_fn: Callable[..., RefineResult]
    verify_main_fn: Callable[[Path, Path, str], Verdict]
    verify_detail_fn: Callable[[Path, Path], Verdict]
    layout_fn: Callable[[RefineResult, Path, str, str], list[Path]]
    archive_fn: Callable[[Path, Path, Path, str | None], object]
    notify_fn: Callable[[dict], str]
    run_doubao: Callable[..., object]
    upload_fn: Callable[[Path], str]
    send_images_fn: Callable[[list[Path]], list[str]]
    send_text_fn: Callable[[str], str]
    archive_selected_fn: Callable[..., object] | None = None
    archive_finals_fn: Callable[..., object] | None = None
    size_fn: Callable[[Path, Selection, Path], list[Path]] | None = None


class Orchestrator:
    """单机单槽编排：豆包同一时刻只跑一款，run_cycle 每次推进一款到下一个停靠点。"""

    def __init__(self, cfg: Config, store: Store, deps: Deps, rules_fp: str | None = None,
                 send_retry_delay: float = SEND_RETRY_DELAY,
                 clock: Callable[[], float] = local_now,
                 run_now_flag: Path | None = None):
        self.cfg = cfg
        self.store = store
        self.deps = deps
        self.send_retry_delay = send_retry_delay
        self.clock = clock
        self.run_now_flag = run_now_flag  # 存在即允许窗口外跑一款（spec §5.1 越窗单次）
        self._current_immediate = False  # 本次 _process 是否由立即处理/打回触发（重试要沿用）
        self.rules_fp = (rules_fp if rules_fp is not None
                         else rules_fingerprint(ROOT / "assets" / "rules",
                                                prompt_store.root_of(self.cfg)))

    # ------------------------------------------------------------------ 入队与登记

    def enqueue(self, product_dir: Path, now: float) -> str | None:
        """登记或更新款的输入。指纹相同或任务运行中返回 None；指纹变化则新版本并回到 queued。

        历史款仅在目录存在 _ready.flag 时入队，且标记为 staging_only。
        数据库或文件系统错误只记 stderr 并返回 None，不影响其他款。
        """
        try:
            return self.enqueue_strict(product_dir, now)
        except (sqlite3.Error, OSError) as exc:
            self._log(f"入队失败 {product_dir}: {exc!r}")
            return None

    def enqueue_strict(self, product_dir: Path, now: float) -> str | None:
        """同 enqueue，但错误向上抛出：None 只表示"无变化"，调用方据异常重试（如监听循环）。"""
        return self._enqueue(Path(product_dir), now)

    def _enqueue(self, product_dir: Path, now: float) -> str | None:
        tid = task_id_of(product_dir)
        task = self.store.get_task(tid)
        if task is None:
            fp = fingerprint(product_dir, self.rules_fp, self.cfg.input_dir)
            self.store.upsert_task(Task(tid, product_dir.name, str(product_dir),
                                        state.QUEUED, 0, fp, now))
            return tid
        if task.status in ENQUEUE_REFUSED:
            return None  # 运行中、待归档、人工接手中的款不改状态，等其自身流程结束再入队
        if task.status == state.ARCHIVED and self._has_finals(task):
            # 已验收归档的款不因提示词/规则变化自动重做，避免静默覆盖已交付成品
            return None

        ready = has_ready_flag(product_dir)
        if task.status == state.HISTORY and not ready:
            return None  # 历史款无放行标记：不必计算指纹（全量哈希）
        fp = fingerprint(product_dir, self.rules_fp, self.cfg.input_dir)
        if task.status != state.HISTORY and task.fingerprint == fp:
            return None

        if task.fingerprint != fp:
            self.store.new_version(tid, fp, "")
        staging_only = task.staging_only or (task.status == state.HISTORY and ready)
        self._move(tid, state.QUEUED, now, staging_only=staging_only)
        return tid

    def register_history(self, products: list[Path], now: float) -> int:
        """把启动前已存在的款登记为 history，已登记的跳过（幂等）。返回新登记数。"""
        count = 0
        for product_dir in products:
            product_dir = Path(product_dir)
            tid = task_id_of(product_dir)
            if self.store.get_task(tid) is not None:
                continue
            self.store.upsert_task(Task(tid, product_dir.name, str(product_dir), state.HISTORY,
                                        0, fingerprint(product_dir, self.rules_fp, self.cfg.input_dir), now))
            count += 1
        return count

    def requeue(self, task_id: str, now: float | None = None) -> None:
        """人工入口：failed 的款重新排队（同版本，已选图则复用选图结果）。非 failed 时 IllegalTransition。"""
        now = self._now() if now is None else now
        task = self.store.get_task(task_id)
        if task is None or task.status != state.FAILED:
            raise state.IllegalTransition(f"requeue 仅适用于 failed，当前：{task and task.status}")
        self._move(task_id, state.QUEUED, now)
        self._event(task_id, "requeued", now, {})
        self._text_safe(f"已重新排队：{self._product_name(task_id)}")

    def reopen(self, task_id: str, now: float | None = None) -> None:
        """人工入口：manual_required 或 handed_off 的款重新排队。这是 enqueue 之外回到 queued 的唯一途径。"""
        now = self._now() if now is None else now
        task = self.store.get_task(task_id)
        if task is None or task.status not in (state.MANUAL_REQUIRED, state.HANDED_OFF):
            raise state.IllegalTransition(f"reopen 仅适用于 manual_required/handed_off，当前：{task and task.status}")
        self._move(task_id, state.QUEUED, now)
        self._event(task_id, "reopened", now, {})
        self._text_safe(f"已重新排队：{self._product_name(task_id)}")

    def start_task(self, task_id: str, now: float | None = None,
                   fresh: bool = False) -> bool:
        """控制台「立即处理」：把任意未完成款拉回队列并标记优先执行；不向群里发消息。

        支持 queued/retrying（只加标记）、failed（requeue）、manual/handed_off（reopen）、
        expired（直接回队列）、history 无成品（强制入队）、archived 无成品（重新排队）。
        已完成且有成品的款不允许重跑，避免覆盖已验收成品。
        """
        now = self._now() if now is None else now
        task = self.store.get_task(task_id)
        if task is None:
            raise KeyError("任务不存在")
        if task.status in (state.QUEUED, state.RETRYING):
            pass
        elif task.status == state.FAILED:
            self._move(task_id, state.QUEUED, now)
            self._event(task_id, "requeued", now, {})
        elif task.status in (state.MANUAL_REQUIRED, state.HANDED_OFF):
            self._move(task_id, state.QUEUED, now)
            self._event(task_id, "reopened", now, {})
        elif task.status == state.EXPIRED:
            self._move(task_id, state.QUEUED, now)
            self._event(task_id, "reopened", now, {"from": state.EXPIRED})
        elif task.status == state.HISTORY:
            self._move(task_id, state.QUEUED, now, staging_only=False)
            self._event(task_id, "force_enqueued", now,
                        {"version": task.version, "reason": "history"})
        elif task.status == state.ARCHIVED:
            if task.staging_only or self._has_finals(task):
                raise ValueError("该款已有成品，不能重新处理")
            self._move(task_id, state.QUEUED, now)
            self._event(task_id, "force_enqueued", now,
                        {"version": task.version, "reason": "archived_without_finals"})
        else:
            raise ValueError(f"当前状态不能立即处理：{task.status}")

        payload = json.dumps({"version": task.version}, ensure_ascii=False)
        self.store.append_event(task_id, "run_now", payload, now)
        self.store.append_event(task_id, "fresh_request" if fresh else "resume_request",
                                payload, now)
        return True

    def _has_finals(self, task: Task) -> bool:
        """款目录的 03_成图 下是否已有任意成品文件。"""
        finals = Path(task.dir) / staging.FINALS_SUBDIR
        if not finals.is_dir():
            return False
        for path in finals.rglob("*"):
            if (path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES
                    and "review_cache" not in path.parts):
                return True
        return False

    def recover(self, now: float) -> list[str]:
        """启动恢复：运行中、重试中、rejected 回到 queued；归档中回到 approved（由 _retry_approved 重试）。"""
        recovered: list[str] = []
        for task in self.store.list_tasks():
            if task.status in state.RUNNING | {state.RETRYING, state.REJECTED}:
                target = state.QUEUED
            elif task.status == state.ARCHIVING:
                target = state.APPROVED
            else:
                continue
            previous = task.status
            self._move(task.task_id, target, now)
            self._event(task.task_id, "recovered", now, {
                "from": previous, "version": task.version,
                # 运行中被中断的款续跑：保留已生成的成品，只补缺失的图
                "resume": previous in state.RUNNING,
            })
            recovered.append(task.task_id)
        return recovered

    # ------------------------------------------------------------------ 超时与暂停

    def expire_cycle(self, now: float) -> list[str]:
        """待审超时提醒（不改 updated_at），再超时置 expired 并通知；时长取 feishu 配置。单款错误只记日志。"""
        remind_hours = self.cfg.feishu.review_timeout_hours
        expire_hours = self.cfg.feishu.expire_hours
        handled: list[str] = []
        for task in self.store.list_tasks(state.AWAITING_REVIEW) + self.store.list_tasks(state.REMINDED):
            try:
                age = now - task.updated_at
                if age > expire_hours * 3600:
                    self._move(task.task_id, state.EXPIRED, now)
                    self._text_safe(f"已过期未归档：{task.product} {version_label(task.version)}"
                                    f"（超过 {expire_hours} 小时无操作）")
                elif task.status == state.AWAITING_REVIEW and age > remind_hours * 3600:
                    self._move(task.task_id, state.REMINDED, now, touch=False)
                    self._text_safe(f"提醒：{task.product} {version_label(task.version)} "
                                    f"已超过 {remind_hours} 小时未处理，请尽快审核")
                else:
                    continue
            except (sqlite3.Error, OSError) as exc:
                self._log(f"过期检查失败 {task.task_id}: {exc!r}")
                continue
            handled.append(task.task_id)
        return handled

    def should_pause(self) -> bool:
        """自上次 resume 之后连续 3 款 failed 即应暂停（是否已暂停见 _is_paused）。"""
        return self._failure_streak() >= FAIL_PAUSE

    def resume_queue(self, now: float | None = None) -> bool:
        """唯一的恢复入口：清除暂停标记。未处于暂停时返回 False。"""
        if not self._is_paused():
            return False
        now = self._now() if now is None else now
        self._queue_event("resumed", now)
        self._text_safe("队列已恢复，继续处理待办款")
        return True

    # ------------------------------------------------------------------ 运行

    def run_cycle(self, now: float) -> str:
        """推进一款：先重试已批准未归档的款，队列暂停时停止；否则在窗口内处理一款 queued/retrying。

        `run_now_flag` 存在时窗口外也可处理一款，该款跑完本步后删除标记（越窗单次）。
        用户打回（reject / reject_items）的款带 immediate 标记，窗口外也立即重做。
        返回 task_id，无事可做为 ""。
        """
        self._retry_approved(now)
        self._pause_if_needed(now)
        if self._is_paused():
            return ""

        run_now = self._run_now_requested()
        pending = self.store.list_tasks(state.QUEUED) + self.store.list_tasks(state.RETRYING)
        if not pending:
            return ""
        # 「立即处理」优先于队列顺序：用户点了某一款，就先把那一款跑掉。
        immediate = next((t for t in pending if self._immediate_requested(t)), None)
        if immediate is not None:
            tid = immediate.task_id
        elif run_now or in_window(now, self.cfg.run_window):
            tid = pending[0].task_id
        else:
            return ""  # 窗口外只放行用户明确要求立即处理的款
        # 豆包没有「项目」概念：记下本款开始前已有的会话，跑完差集就是这款的会话
        sessions_before = doubao_sessions.snapshot()
        try:
            self._process(tid, now)
        except DailyLimitReached:
            # 今天的出图次数用完：款回到队列（已选的图保留），等下一天额度重置再跑
            self._defer_for_limit(tid, now)
            progress_file.clear_progress(self.cfg.staging_root)
            return tid
        except DoubaoOccupied:
            self._fail(tid, now, "doubao_occupied")
        except Exception as exc:  # 单款异常只让该款 failed，不中断监听循环
            self._fail(tid, now, f"{type(exc).__name__}: {exc}")
        finally:
            task = self.store.get_task(tid)
            doubao_sessions.record(self.cfg.staging_root, tid,
                                   task.product if task else "", sessions_before)
            progress_file.clear_progress(self.cfg.staging_root)
        if run_now:
            self._consume_run_now()
        return tid

    def _defer_for_limit(self, tid: str, now: float) -> None:
        """出图上限：款回到 queued；仍带立即处理标记时清掉，避免执行器为它一直空转。"""
        self._move(tid, state.QUEUED, now)
        self._event(tid, "daily_limit_deferred", now,
                    {"version": self.store.get_task(tid).version})
        if self._run_now_pending(self.store.get_task(tid)):
            self._event(tid, "run_now_consumed", now,
                        {"version": self.store.get_task(tid).version})
        self._text_safe(f"今天的出图次数已达上限，{self._product_name(tid)} 已放回队列，"
                        "明天自动继续")

    def _run_now_pending(self, task: Task) -> bool:
        """用户是否在控制台对这款点了「立即处理」且尚未被消费。"""
        requested = consumed = 0
        for event in self.store.list_events(task.task_id):
            if event.kind == "run_now":
                requested += 1
            elif event.kind == "run_now_consumed":
                consumed += 1
        return requested > consumed

    def _resume_pending(self, task: Task) -> bool:
        """本版本是否有未消费的「继续处理」标记：崩溃中断的续跑或控制台手动请求。"""
        requested = consumed = 0
        for event in self.store.list_events(task.task_id):
            payload = json.loads(event.payload or "{}")
            if payload.get("version") != task.version:
                continue
            if event.kind == "resume_consumed":
                consumed += 1
            elif event.kind == "resume_request":
                requested += 1
            elif event.kind == "recovered" and payload.get("resume"):
                requested += 1
        return requested > consumed

    def _fresh_pending(self, task: Task) -> bool:
        """本版本是否有未消费的「重新处理」标记：清空中间产物整款重做。"""
        requested = consumed = 0
        for event in self.store.list_events(task.task_id):
            payload = json.loads(event.payload or "{}")
            if payload.get("version") != task.version:
                continue
            if event.kind == "fresh_consumed":
                consumed += 1
            elif event.kind == "fresh_request":
                requested += 1
        return requested > consumed

    def _immediate_requested(self, task: Task) -> bool:
        """本任务是否要求立即处理（控制台按钮或用户打回），忽略执行窗口。"""
        if self._run_now_pending(task):
            return True
        for event in reversed(self.store.list_events(task.task_id)):
            if event.kind == "rejected":
                payload = json.loads(event.payload or "{}")
                if payload.get("new_version") == task.version:
                    return bool(payload.get("immediate"))
                continue
            if event.kind == "reject_items":
                payload = json.loads(event.payload or "{}")
                if payload.get("version") == task.version:
                    return bool(payload.get("immediate"))
                continue
        return False

    def _run_now_requested(self) -> bool:
        return self.run_now_flag is not None and self.run_now_flag.exists()

    def _consume_run_now(self) -> None:
        try:
            self.run_now_flag.unlink(missing_ok=True)
        except OSError as exc:
            self._log(f"删除 _run_now.flag 失败，下一轮仍会越窗执行: {exc!r}")

    def _process(self, tid: str, now: float) -> None:
        task = self.store.get_task(tid)
        product_dir = Path(task.dir)
        if task.version == 0:
            self.store.new_version(tid, task.fingerprint, "")
            task = self.store.get_task(tid)
        version = task.version
        self._current_immediate = (self._immediate_requested(task)
                                   or self._run_now_requested())
        # 一经开始处理就消费掉「立即处理」，避免这款之后再回到 queued 时继续越窗。
        if self._run_now_pending(task):
            self._event(tid, "run_now_consumed", now, {"version": version})
        # 崩溃恢复 / 控制台「继续处理」：复用已有成品，只补缺失的图；「重新处理」则清空重做
        resume = self._resume_pending(task)
        fresh = self._fresh_pending(task)
        if resume:
            self._event(tid, "resume_consumed", now, {"version": version})
        if fresh:
            self._event(tid, "fresh_consumed", now, {"version": version})
        resume = resume and not fresh
        vdir = staging.new_version_dir(self.cfg.staging_root, product_key(product_dir), version)
        self.store.record_staging(tid, version, str(vdir))

        # 进度文件：控制台据此显示处理中横幅；run_cycle 在退出时统一清理。
        # 时间戳用真实 epoch（time.time），不能用调度用的 local_now——后者带时区偏移，
        # 前端拿 Date.now() 相减会算出负数，"已耗时"永远停在 00:00。
        begun = time.time()
        snapshot = {"task_id": tid, "product": task.product, "stage": task.status,
                    "current": "", "done": 0, "total": 0,
                    "started_at": begun, "updated_at": begun}

        def flush(**changes) -> None:
            snapshot.update(changes)
            snapshot["updated_at"] = time.time()
            progress_file.write_progress(self.cfg.staging_root, snapshot)

        def refine_progress(done: int, total: int, current: str) -> None:
            flush(done=done, total=total, current=current)

        flush()

        if task.status == state.QUEUED and not self._has_selection(tid, version):
            self._move(tid, state.SELECTING, now)
            flush(stage=state.SELECTING)
            selection = self.deps.select_fn(product_dir, version)
            self._event(tid, "selected", now, {"version": version, "selection": asdict(selection)})
        else:
            selection = self._load_selection(tid, version)
        if (not selection.category
                or (selection.multi_color and len(selection.colors) > 4)):
            # 品类判不出、颜色数超过平台槽位上限：转人工，不进精修
            self._move(tid, state.MANUAL_REQUIRED, now)
            reason = ("品类未识别" if not selection.category
                      else "颜色数超过 4" if selection.multi_color else selection.category)
            self._text_safe(f"{task.product} {version_label(version)} 需人工处理（{reason}）")
            return
        self._move(tid, state.REFINING, now)
        flush(stage=state.REFINING)

        names, feedback = self._rerun_scope(tid, version, selection)
        if fresh:
            names, feedback = None, None  # 重新处理：忽略局部重跑范围，整款重做
        refined_dir = vdir / "refined"
        if names is None and not resume:
            shutil.rmtree(refined_dir, ignore_errors=True)  # 整款重跑：清空上次产物
        elif names is not None:
            self._delete_refined_products(vdir, selection, names)

        result = self.deps.refine_fn(product_dir, selection, version, feedback=feedback,
                                     only=names, progress=refine_progress, reuse=resume)
        refined, issues = self._stage_refined(result, vdir, selection)
        audit.append(product_dir, batch_of(version), task.product, "refine", {
            "outputs": _refined_names(refined),
            "variants": sorted({a.variant for a in refined.assets}),
            "failures": result.failures,
        })

        self._move(tid, state.LAYING_OUT, now)
        flush(stage=state.LAYING_OUT, current="")
        layout_dir = vdir / "layout"
        if names is None:
            layout_dir = _fresh_dir(layout_dir)  # 整款重跑：清空上次排版产物
        else:
            layout_dir.mkdir(parents=True, exist_ok=True)  # 部分重跑：保留未重跑的排版图
        outputs = self.deps.layout_fn(refined, layout_dir, selection.category,
                                      selection.material)
        audit.append(product_dir, batch_of(version), task.product, "layout", {
            "outputs": [p.name for p in outputs],
        })

        size_outputs: list[Path] = []
        size_error = ""
        if self.deps.size_fn is not None:
            size_outputs, size_error = self._run_size(tid, product_dir, selection, vdir, now)
            audit.append(product_dir, batch_of(version), task.product, "size_chart", {
                "outputs": [p.name for p in size_outputs], "error": size_error,
            })
        self._move(tid, state.VERIFYING, now)
        flush(stage=state.VERIFYING, current="")

        verdicts = self._verify(product_dir, selection, refined)
        audit.append(product_dir, batch_of(version), task.product, "verify", {
            "verdicts": {name: verdict.passed for name, verdict in verdicts},
        })
        issues += [{"file": name, "reason": _reason(verdict)}
                   for name, verdict in verdicts if not verdict.passed]
        if issues:
            self._failed_round(task, selection, vdir, verdicts, issues, now)
        else:
            self._review(task, selection, verdicts, vdir, now,
                         size_outputs, size_error)

    def _size_signature(self, product_dir: Path, selection: Selection) -> str:
        """尺码表输入签名：手写原图内容 + 规则/提示词指纹；任一变化才需要重新识别。"""
        source = input_root(product_dir, self.cfg.input_dir)
        digest = hashlib.sha256(self.rules_fp.encode("utf-8"))
        for name in sorted(size_chart.size_sources(selection)):
            path = source / Path(name).name
            digest.update(f"{path.name}\n{_file_sha256(path)}\n".encode("utf-8"))
        return digest.hexdigest()

    def _run_size(self, tid: str, product_dir: Path, selection: Selection, vdir: Path,
                  now: float) -> tuple[list[Path], str]:
        """生成尺码图；输入没变时沿用已核对过的成品，不再调豆包，也不覆盖 03_成图。

        失败不缓存：下次仍会重试。返回 (成品路径, 错误文本)。
        """
        size_dir = Path(vdir) / "size"
        marker = size_dir / ".reuse.json"
        try:
            signature = self._size_signature(product_dir, selection)
        except OSError:
            signature = ""
        if signature and marker.is_file():
            try:
                cached = json.loads(marker.read_text(encoding="utf-8"))
                paths = [size_dir / name for name in cached.get("outputs", [])]
                if (cached.get("signature") == signature and paths
                        and all(p.is_file() for p in paths)):
                    return paths, ""
            except (OSError, ValueError):
                pass
        outputs: list[Path] = []
        error = ""
        try:
            outputs = self.deps.size_fn(product_dir, selection, _fresh_dir(size_dir))
        except Exception as exc:  # 尺码表失败不阻断主图送审，但要在卡片上标出来
            error = f"{type(exc).__name__}: {exc}"
            self._event(tid, "size_failed", now, {"version": self.store.get_task(tid).version,
                                                  "error": error})
        if outputs and signature and not error:
            marker.write_text(json.dumps({"signature": signature,
                                          "outputs": [Path(p).name for p in outputs]},
                                         ensure_ascii=False), encoding="utf-8")
        return outputs, error

    def _rerun_scope(self, tid: str, version: int,
                     selection: Selection) -> tuple[list[str] | None, str | None]:
        """返回 (只重跑的原图名，反馈文本)；None 表示整款重跑。"""
        valid = {Path(selection.main).name, *(Path(d).name for d in selection.details),
                 *(Path(c.main).name for c in selection.colors),
                 *_purpose_names(selection, "wash_label")}
        pending = self._pending_issues(tid, version)
        issues = [i for i in pending if i["file"] in valid]
        if not issues:
            return None, None
        names = [i["file"] for i in issues]
        feedback = "；".join(f"{i['file']}：{i['reason']}" for i in issues)
        return names, feedback

    def _delete_refined_products(self, vdir: Path, selection: Selection,
                                 names: list[str]) -> None:
        """只重跑未通过的图：删掉它们在 refined/ 与 layout/ 的旧产物。"""
        details = [Path(d).name for d in selection.details]
        washes = _purpose_names(selection, "wash_label")
        groups = selection.colors if selection.multi_color and selection.colors \
            else [type("G", (), {"name": "", "main": selection.main})()]
        by_main = {Path(g.main).name: g.name for g in groups}
        primary = selection.primary_color or (groups[0].name if groups else "")
        for name in names:
            name = Path(name).name
            patterns: list[str] = []
            if name in by_main:
                color = by_main[name]
                if color:
                    patterns.append(f"主图-{color}-*.png")
                    patterns.append(f"规格图-{color}-*.jpg")
                    if color == primary:
                        patterns.append("白底图-*.jpg")
                        patterns.append("主图-组合-*.png")
                else:
                    patterns += ["主图-*.png", "白底图-*.jpg", "规格图-*.jpg"]
            if name in details:
                index = details.index(name) + 1
                patterns.append(f"细节图-{index}-*.*")
            if name in washes:
                index = washes.index(name) + 1
                patterns.append(f"水洗标-{index}-*.*")
            for sub in ("refined", "layout"):
                folder = Path(vdir) / sub
                for pattern in patterns:
                    for path in folder.glob(pattern):
                        path.unlink(missing_ok=True)

    def _verify(self, product_dir: Path, selection: Selection,
                refined: RefineResult) -> list[tuple[str, Verdict]]:
        results: list[tuple[str, Verdict]] = []
        source = input_root(product_dir, self.cfg.input_dir)
        if refined.assets:
            for asset in refined.assets:
                original = source / asset.original if asset.original else None
                if asset.kind == "main" and original is not None:
                    results.append((asset.original, self.deps.verify_main_fn(
                        asset.path, original, selection.category)))
                elif asset.kind == "detail" and original is not None:
                    results.append((asset.original,
                                    self.deps.verify_detail_fn(asset.path, original)))
                elif asset.kind == "wash":
                    # 水洗标是干净的 1:1 成品，只做基础尺寸/画幅检查
                    results.append((asset.original or asset.path.name,
                                    verify.verify_static(asset.path)))
                else:
                    results.append((asset.path.name, verify.verify_static(asset.path)))
            return results
        if refined.main_png is not None:
            main_name = Path(selection.main).name
            results.append((main_name, self.deps.verify_main_fn(
                refined.main_png, source / main_name, selection.category)))
        by_name = {p.name: p for p in refined.detail_jpgs}
        for index, name in enumerate(selection.details, start=1):
            target = by_name.get(f"细节图-{index}.jpg")
            if target is None:  # 缺产物的图已在 issues 中
                continue
            detail_name = Path(name).name
            results.append((detail_name, self.deps.verify_detail_fn(target, source / detail_name)))
        return results

    def _failed_round(self, task: Task, selection: Selection, vdir: Path,
                      verdicts: list[tuple[str, Verdict]], issues: list[dict], now: float) -> None:
        tid, version = task.task_id, task.version
        failures = [f"{item['file']}：{item['reason']}" for item in issues]
        rounds = self._retry_count(tid, version)
        self._preserve_rejected(task, vdir, f"round-{rounds + 1}")
        if rounds < RETRY_LIMIT:
            self._write_report(vdir, self._report(task, selection, verdicts, failures, rounds,
                                                  "retrying", now))
            self._event(tid, "retry", now, {"version": version, "round": rounds + 1,
                                            "failures": failures, "issues": issues})
            if self._current_immediate:
                # 立即处理已在 _process 开头消费；重试要继续越窗，否则卡到下个运行窗口
                self._event(tid, "run_now", now, {"version": version})
            self._move(tid, state.RETRYING, now)
            return

        if task.staging_only:
            self._finish_staging(task, selection, verdicts, failures, rounds, vdir, now)
            return
        self._write_report(vdir, self._report(task, selection, verdicts, failures, rounds,
                                              "blocked", now))
        review_round = self._next_round(tid)
        self._write_round(tid, review_round)  # 发卡前落盘：轮次一旦用于发卡即不复用
        self._call(self.deps.notify_fn, build_blocked_card(
            task.product, version, failures, tid,
            review_round=review_round, console_url=self._console_url(),
            callbacks=False))  # 卡片回调不可用，不挂按钮
        self._move(tid, state.AWAITING_REVIEW, now)
        # 必须是本轮最后一条事件：测试与排障以此判断已进入待处理
        self._event(tid, "blocked", now, {"version": version, "failures": failures, "issues": issues})

    def _preserve_rejected(self, task: Task, vdir: Path, tag: str) -> None:
        """把当前版本的产物复制到 04_存档/驳回/<批次>/<tag>/；失败只记日志，不阻断主流程。"""
        dest = Path(task.dir) / "04_存档" / "驳回" / batch_of(task.version) / tag
        try:
            for sub in ("refined", "layout", "preview", "size"):
                src_dir = Path(vdir) / sub
                if not src_dir.is_dir():
                    continue
                dst_dir = dest / sub
                dst_dir.mkdir(parents=True, exist_ok=True)
                for src in src_dir.iterdir():
                    if src.is_file():
                        shutil.copy2(src, dst_dir / src.name)
            report = Path(vdir) / "report.json"
            if report.exists():
                dest.mkdir(parents=True, exist_ok=True)
                shutil.copy2(report, dest / "report.json")
        except OSError as exc:
            self._log(f"驳回存档失败 {dest}: {exc!r}")

    def _review(self, task: Task, selection: Selection,
                verdicts: list[tuple[str, Verdict]], vdir: Path,
                now: float, size_outputs: list[Path] | None = None,
                size_error: str = "") -> None:
        tid, version = task.task_id, task.version
        product_dir = Path(task.dir)
        if task.staging_only:
            self._finish_staging(task, selection, verdicts, [], 0, vdir, now)
            return

        source = input_root(product_dir, self.cfg.input_dir)
        mains = [selection.main] if not selection.colors else [c.main for c in selection.colors]
        originals = [source / Path(name).name for name in mains]
        originals += [source / Path(name).name for name in selection.details]
        # 手写尺码表原图一并送审，方便对着数字核对
        originals += [source / Path(name).name for name in size_chart.size_sources(selection)]
        # 水洗标原图一并送审，方便逐字核对文字有没有被改写
        originals += [source / Path(name).name for name in _purpose_names(selection, "wash_label")]
        # 每轮送审都是全量：成品取磁盘上的全部产物，而不是本次重跑的子集
        refined_files = sorted(p for p in (vdir / "refined").iterdir() if p.is_file())
        extras = [*(size_outputs or []),
                  *(p for p in refined_files
                    if p.name.startswith(("主图", "白底图", "规格图", "水洗标")))]
        layout_files = sorted(p for p in (vdir / "layout").iterdir()
                              if p.is_file() and p.suffix.lower() in staging.IMAGE_SUFFIXES)

        stats = {"orig": len(_inputs(product_dir, self.cfg.input_dir)), "refined": len(refined_files),
                 "douyin": len(layout_files),
                 "size": _size_status(vdir, bool(size_outputs), size_error)}
        review_round = self._next_round(tid)
        self._write_round(tid, review_round)  # 发卡前落盘：轮次一旦用于发卡即不复用
        review_url = self._review_url(task, review_round)
        self._write_report(vdir, self._report(task, selection, verdicts, [], 0,
                                              "awaiting_review", now))

        # 自动归档：复核链接发出前先落盘到 03_成图，任务此时即可视为「已完成·可复核」。
        # 归档成功后即便预览/发卡失败也不回退状态，用户仍可从控制台复核。
        archived = False
        if self.cfg.review.auto_archive:
            chosen = self._load_review_selection(tid, version, review_round)
            try:
                report = self._archive_current(task, selection, chosen)
                self._validate_archived(task, selection, chosen)
            except Exception as exc:
                self._event(tid, "auto_archive_failed", now, {
                    "version": version, "round": review_round,
                    "error": f"{type(exc).__name__}: {exc}",
                })
                self._log(f"自动归档失败 {tid}: {exc!r}")
            else:
                archived = True
                (product_dir / ".status").write_text("archived", encoding="utf-8")
                report_path = vdir / "report.json"
                data = (json.loads(report_path.read_text(encoding="utf-8"))
                        if report_path.exists() else {})
                data.update(task_id=tid, status="archived", archived_at=now,
                            auto_archived=True)
                self._write_report(vdir, data)
                audit.append(product_dir, batch_of(version), task.product, "auto_archive", {
                    "round": review_round,
                    "copied": getattr(report, "copied", []),
                    "backed_up": getattr(report, "backed_up", []),
                })
                self._move(tid, state.ARCHIVED, now)
                self._event(tid, "auto_archived", now, {
                    "version": version, "round": review_round,
                    "copied": getattr(report, "copied", []),
                    "backed_up": getattr(report, "backed_up", []),
                })

        try:
            # 只发通知文本 + 审核链接：不再传预览图，也没有卡片按钮（卡片回调不可用）
            lines = [f"{task.product} · {version_label(version)} "
                     + ("已完成并归档，请复核" if archived else "已完成，请审核")]
            # 尺码表识别有警告/失败时补一行；正常「已生成」或本就没有尺码表时不打扰
            if stats["size"] not in ("", "已生成", "未提供"):
                lines.append(f"尺码表：{stats['size']}")
            if review_url:
                lines.append(f"逐图审核：{review_url}")
            message_id = self._call(self.deps.send_text_fn, "\n".join(lines))
        except Exception as exc:
            self._event(tid, "notify_failed", now, {
                "version": version, "round": review_round,
                "error": f"{type(exc).__name__}: {exc}",
            })
            if archived:
                self._log(f"送审通知失败（成品已归档）{tid}: {exc!r}")
                return
            raise

        audit.append(product_dir, batch_of(version), task.product, "review", {
            "message_id": message_id, "round": review_round,
            "stats": stats,
        })
        if not archived:
            self._move(tid, state.AWAITING_REVIEW, now)
        self._event(tid, "reviewed", now, {"version": version,
                                           "images": [p.name for p in refined_files],
                                           "message_id": message_id})

    def _finish_staging(self, task: Task, selection: Selection,
                        verdicts: list[tuple[str, Verdict]], failures: list[str], rounds: int,
                        vdir: Path, now: float) -> None:
        """历史试跑：只写 report.json 并置 archived，不推卡、不写目标目录、不写 .status。"""
        self._write_report(vdir, self._report(task, selection, verdicts, failures, rounds,
                                              "staging_only", now))
        self._move(task.task_id, state.ARCHIVED, now)

    def _fail(self, tid: str, now: float, reason: str) -> None:
        try:
            task = self.store.get_task(tid)
            product = task.product if task is not None else tid
        except sqlite3.Error as exc:
            product = tid
            reason = f"{reason}（读取任务失败：{exc!r}）"
        try:
            self._move(tid, state.FAILED, now)
        except state.IllegalTransition as exc:
            reason = f"{reason}（状态机拒绝置为 failed：{exc}）"
        except sqlite3.Error as exc:
            reason = f"{reason}（写入失败状态失败：{exc!r}）"
        try:
            self._event(tid, "failed", now, {"reason": reason})
            self._pause_if_needed(now)
        except sqlite3.Error as exc:
            self._log(f"记录失败事件失败 {tid}: {exc!r}")
        self._text_safe(f"款 {product} 处理失败：{reason}")

    # ------------------------------------------------------------------ 决策回调

    def handlers(self) -> dict[str, Callable[[CardAction], None]]:
        return {
            "approve": self._on_approve,
            "approve_selected": self._on_approve_selected,
            "reject": self._on_reject,
            "reject_items": self._on_reject_items,
            "reject_open": self._on_reject_open,
            "retry": self._on_retry,
            "manual": self._on_manual,
            "skip": self._on_skip,
        }

    def handle_card_action(self, action: CardAction) -> str:
        """经 handle_action：先点生效，handler 自行捕获异常；过期轮次提示卡片已失效。"""
        result = handle_action(action, self.store, self.handlers())
        if result == "stale":
            self._text_safe(f"该卡片已失效（已处理或已有新版本），未执行「{action.action}」")
        return result

    def _on_approve(self, action: CardAction) -> None:
        try:
            task = self._pending_task(action)
            if task is None:
                return
            now = self._now()
            if task.status == state.ARCHIVED:
                # 自动归档的款：复核通过只记决策；若用户选了非默认版本，再按选择重归档一次。
                self._event(action.task_id, "approved", now,
                            {"version": action.version, "operator": action.operator})
                chosen = self._load_review_selection(action.task_id, action.version,
                                                     action.review_round)
                if chosen:
                    selection = self._load_selection(action.task_id, action.version)
                    try:
                        self._archive_current(task, selection, chosen)
                        self._validate_archived(task, selection, chosen)
                    except Exception as exc:
                        self._handler_failed(action, exc)
                        return
            else:
                self._move(action.task_id, state.APPROVED, now)
                self._event(action.task_id, "approved", now,
                            {"version": action.version, "operator": action.operator})
                self._archive(action.task_id, now)
        except Exception as exc:
            # 状态停在 approved，由 _retry_approved 定时重试
            self._handler_failed(action, exc)
            return
        self._text_safe(f"已归档：{task.product} {version_label(task.version)}"
                        f"（已由 {self._who(action)} 处理）")

    def _on_approve_selected(self, action: CardAction) -> None:
        """看板提交：先落盘逐图选择，再走正常批准与按选择归档。"""
        form = action.form_value or {}
        selections = form.get("selections")
        if not isinstance(selections, dict) or not selections:
            self._handler_failed(action, ValueError("缺少逐图选择"))
            return
        task = self._pending_task(action)
        if task is None:
            return
        self._event(action.task_id, "review_selection", self._now(), {
            "version": action.version,
            "round": action.review_round,
            "selections": {str(k): str(v) for k, v in selections.items()},
        })
        self._on_approve(action)

    def _on_reject_items(self, action: CardAction) -> None:
        """看板提交：只重做被标为不合格的图，版本号不变。"""
        form = action.form_value or {}
        rejections = form.get("rejections")
        if not isinstance(rejections, dict) or not rejections:
            self._handler_failed(action, ValueError("缺少不合格图与理由"))
            return
        task = self._pending_task(action)
        if task is None:
            return
        try:
            selection = self._load_selection(action.task_id, action.version)
            by_key = review_keys(selection)
            issues: list[dict] = []
            for key, reason in rejections.items():
                name = by_key.get(key)
                if name is None:
                    continue
                issues.append({"file": name, "reason": str(reason or "审核不合格")})
            if not issues:
                self._rollback_decision(action)
                self._text_safe("看板提交的图不在本版本选图中，未重做")
                return
            now = self._now()
            kept = form.get("selections")
            if isinstance(kept, dict) and kept:
                # 未标不合格的图沿用的版本选择要留住，下一轮批准归档时才不会再问/走默认
                self._event(action.task_id, "review_selection", now, {
                    "version": action.version,
                    "round": action.review_round,
                    "selections": {str(k): str(v) for k, v in kept.items()},
                })
            vdir = self._version_dir(Path(task.dir), action.version)
            moved = self._move_rejected_finals(task, selection, rejections.keys(),
                                               action.review_round)
            if moved:
                self._event(action.task_id, "rejected_files_moved", now, {
                    "version": action.version,
                    "round": action.review_round,
                    "files": moved,
                })
            self._preserve_rejected(task, vdir, f"manual-r{action.review_round}")
            self._event(action.task_id, "reject_items", now, {
                "version": action.version,
                "round": action.review_round,
                "category": prompt_store.canonical(selection.category),
                "issues": issues,
                "immediate": True,
            })
            self._move(action.task_id, state.QUEUED, now)
        except Exception as exc:
            self._handler_failed(action, exc)
            return
        self._text_safe(f"已提交重做：{task.product} {version_label(action.version)}，"
                        f"{len(issues)} 张（已由 {self._who(action)} 处理）")

    def _on_reject(self, action: CardAction) -> None:
        try:
            task = self._pending_task(action)
            if task is None:
                return
            now = self._now()
            form = action.form_value or {}
            selection = self._load_selection(action.task_id, action.version)
            keys = list(staging.final_targets_by_key(selection, self.cfg.variants))
            moved = self._move_rejected_finals(task, selection, keys, action.review_round)
            if moved:
                self._event(action.task_id, "rejected_files_moved", now, {
                    "version": action.version,
                    "round": action.review_round,
                    "files": moved,
                    "all": True,
                })
            self._preserve_rejected(task, self._version_dir(Path(task.dir), action.version), "final")
            # 先建新版本再迁移：new_version 失败时状态保持原值
            new_version = self.store.new_version(action.task_id, task.fingerprint, "")
            self._move(action.task_id, state.QUEUED, now)
            self._event(action.task_id, "rejected", now, {
                "version": action.version,
                "new_version": new_version,
                "checker": form.get("checker", []),
                "input": form.get("input", ""),
                "category": prompt_store.canonical(selection.category),
                # 飞书一键打回没有逐图原因：记未标注，统计常用原因时跳过
                "issues": [{"file": key, "reason": UNLABELED_REASON} for key in keys],
                "immediate": True,
            })
        except Exception as exc:
            self._handler_failed(action, exc)
            return
        self._text_safe(f"已打回：{task.product} {version_label(action.version)} 进入 "
                        f"{version_label(new_version)} 重跑（已由 {self._who(action)} 处理）")

    def _on_reject_open(self, action: CardAction) -> None:
        try:
            task = self._pending_task(action)
            if task is None:
                return
            images = self._review_images(action.task_id, action.version)
            self._call(self.deps.notify_fn, build_reject_form(task.product, action.version, images,
                                                              action.task_id,
                                                              review_round=action.review_round))
        except Exception as exc:
            self._handler_failed(action, exc)

    def _on_retry(self, action: CardAction) -> None:
        """待处理卡【继续重跑】：回到 queued，重试次数清零，只重跑未通过的图。"""
        try:
            task = self._pending_task(action)
            if task is None:
                return
            now = self._now()
            self._move(action.task_id, state.QUEUED, now)
            self._event(action.task_id, "retry_reset", now,
                        {"version": action.version, "operator": action.operator})
        except Exception as exc:
            self._handler_failed(action, exc)
            return
        self._text_safe(f"已继续重跑：{task.product} {version_label(action.version)}"
                        f"（已由 {self._who(action)} 处理）")

    def _on_manual(self, action: CardAction) -> None:
        """待处理卡【人工接手】：转 manual_required，不再自动处理。"""
        try:
            task = self._pending_task(action)
            if task is None:
                return
            now = self._now()
            self._move(action.task_id, state.MANUAL_REQUIRED, now)
            self._event(action.task_id, "manual", now,
                        {"version": action.version, "operator": action.operator})
        except Exception as exc:
            self._handler_failed(action, exc)
            return
        vdir = self._version_dir(Path(task.dir), action.version)
        self._text_safe(f"已转人工接手：{task.product} {version_label(action.version)}"
                        f"（已由 {self._who(action)} 处理），暂存目录：{vdir}")

    def _on_skip(self, action: CardAction) -> None:
        """待处理卡【暂不处理】：转 manual_required 并记 skipped 事件。"""
        try:
            task = self._pending_task(action)
            if task is None:
                return
            now = self._now()
            self._move(action.task_id, state.MANUAL_REQUIRED, now)
            self._event(action.task_id, "skipped", now,
                        {"version": action.version, "operator": action.operator})
        except Exception as exc:
            self._handler_failed(action, exc)
            return
        self._text_safe(f"已暂不处理：{task.product} {version_label(action.version)}"
                        f"（已由 {self._who(action)} 处理）")

    def _pending_task(self, action: CardAction) -> Task | None:
        """仅当卡片版本仍是当前版本且仍待决策时返回任务，否则提示卡片已失效。"""
        task = self.store.get_task(action.task_id)
        if (task is None or task.version != action.version
                or task.review_round != action.review_round
                or task.status not in (state.AWAITING_REVIEW, state.REMINDED,
                                       state.ARCHIVED)):
            self._text_safe(f"该卡片已失效（已处理或已有新版本），未执行「{action.action}」")
            return None
        return task

    def _handler_failed(self, action: CardAction, exc: Exception) -> None:
        self._event(action.task_id, "handler_failed", self._now(), {
            "action": action.action,
            "version": action.version,
            "error": f"{type(exc).__name__}: {exc}",
        })
        self._rollback_decision(action)
        self._text_safe(f"卡片操作「{action.action}」执行失败（{exc}），请人工核对")

    def _rollback_decision(self, action: CardAction) -> None:
        """动作未生效（任务仍在待审核）时撤销占位决策，否则看板里这一款会永久消失。"""
        try:
            task = self.store.get_task(action.task_id)
            if (task is not None and task.review_round == action.review_round
                    and task.status in (state.AWAITING_REVIEW, state.REMINDED,
                                        state.ARCHIVED)):
                self.store.delete_decision(action.task_id, action.version,
                                           review_round=action.review_round)
        except sqlite3.Error as exc:
            self._log(f"撤销决策占位失败 {action.task_id}: {exc!r}")

    def _archive_current(self, task: Task, selection: Selection,
                         chosen: dict[str, str] | None = None) -> object:
        """把当前版本按所选版本归档到 03_成图，返回归档报告。"""
        if self.deps.archive_finals_fn is None:
            raise RuntimeError("缺少 archive_finals_fn，无法自动归档")
        vdir = self._version_dir(Path(task.dir), task.version)
        backup = vdir / "overwritten" / str(int(self._now() * 1000))
        return self.deps.archive_finals_fn(vdir, Path(task.dir), backup,
                                           selection, chosen or {})

    def _validate_archived(self, task: Task, selection: Selection,
                           chosen: dict[str, str] | None = None) -> None:
        """校验除尺码图外的必需成品都已落盘且与暂存源 md5 一致。"""
        vdir = self._version_dir(Path(task.dir), task.version)
        finals = Path(task.dir) / staging.FINALS_SUBDIR
        selected = chosen or {}
        sources = {rel: (sub, src) for sub, src, rel
                   in staging.final_targets(selection, selected, self.cfg.variants)}
        missing: list[str] = []
        for rel in staging.required_finals(selection, self.cfg.variants):
            pair = sources.get(rel)
            if pair is None:
                missing.append(rel)
                continue
            sub, src_name = pair
            src = vdir / sub / src_name
            dst = finals / rel
            if (not src.is_file() or not dst.is_file()
                    or staging.md5(src) != staging.md5(dst)):
                missing.append(rel)
        if missing:
            raise RuntimeError("自动归档校验失败：" + "、".join(missing[:5]))

    def _move_rejected_finals(self, task: Task, selection: Selection,
                              keys, review_round: int) -> list[str]:
        """把本轮不合格图的成品从 03_成图 移到 04_存档/不合格/<批次>-r<轮次>/。"""
        by_key = staging.final_targets_by_key(selection, self.cfg.variants)
        dest = (Path(task.dir) / "04_存档" / "不合格"
                / f"{batch_of(task.version)}-r{review_round}")
        return staging.move_rejected_finals(Path(task.dir), by_key, keys, dest)

    def _archive(self, tid: str, now: float) -> None:
        """归档已批准版本；成功后写 .status=archived 并置 archived。失败抛出，由调用方处理。"""
        task = self.store.get_task(tid)
        product_dir = Path(task.dir)
        vdir = self._version_dir(product_dir, task.version)
        if task.status == state.APPROVED:
            self._move(tid, state.ARCHIVING, now)
        try:
            selection = self._load_selection(tid, task.version)
            backup = vdir / "overwritten" / str(int(now * 1000))
            chosen = self._load_review_selection(tid, task.version, task.review_round)
            if self.deps.archive_finals_fn is not None:
                report = self.deps.archive_finals_fn(vdir, product_dir, backup,
                                                    selection, chosen or {})
                # 自动归档路径会校验；手动/回退归档同样不能把缺图的 03_成图 标成已完成
                self._validate_archived(task, selection, chosen)
            elif chosen and self.deps.archive_selected_fn is not None:
                report = self.deps.archive_selected_fn(
                    vdir, product_dir, backup, selection.category or None, chosen, selection)
            else:
                report = self.deps.archive_fn(vdir, product_dir, backup,
                                              selection.category or None)
            (product_dir / ".status").write_text("archived", encoding="utf-8")
            audit.append(product_dir, batch_of(task.version), task.product, "archive", {
                "copied": getattr(report, "copied", []),
                "backed_up": getattr(report, "backed_up", []),
            })

            report_path = vdir / "report.json"
            data = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else {}
            data.update(task_id=tid, status="archived", archived_at=now)
            self._write_report(vdir, data)
        except Exception as exc:
            try:
                self._move(tid, state.APPROVED, now)  # 归档失败回到 approved，由 _retry_approved 重试
            except Exception as revert_exc:
                # 回退也失败：停在 archiving，由 recover 在重启时回到 approved
                self._event(tid, "archive_revert_failed", now,
                            {"error": f"{type(revert_exc).__name__}: {revert_exc}"})
            raise exc
        self._move(tid, state.ARCHIVED, now)

    def _retry_approved(self, now: float) -> None:
        """approved 停留超过 5 分钟即重试归档，失败只记事件并顺延。"""
        for task in self.store.list_tasks(state.APPROVED):
            if now - task.updated_at < APPROVED_RETRY_SECONDS:
                continue
            try:
                self._archive(task.task_id, now)
            except Exception as exc:
                self._touch(task.task_id, now)
                self._event(task.task_id, "handler_failed", now, {
                    "action": "archive_retry", "error": f"{type(exc).__name__}: {exc}"})
                continue
            self._text_safe(f"已归档（自动重试）：{task.product} {version_label(task.version)}")

    # ------------------------------------------------------------------ 内部工具

    def _version_dir(self, product_dir: Path, version: int) -> Path:
        return Path(self.cfg.staging_root) / product_key(product_dir) / f"v{version}"

    def _move(self, tid: str, nxt: str, now: float, *, touch: bool = True, **extra) -> None:
        """唯一的状态写入口：先经 state.transition 校验（同状态视为仅更新字段），再整行写回。"""
        task = self.store.get_task(tid)
        if nxt != task.status:
            state.transition(task.status, nxt)
        changes = dict(extra, status=nxt)
        if touch:
            changes["updated_at"] = now
        self.store.upsert_task(replace(task, **changes))

    def _touch(self, tid: str, now: float) -> None:
        """只刷新 updated_at（用于 approved 归档重试顺延），不改状态。"""
        task = self.store.get_task(tid)
        self.store.upsert_task(replace(task, updated_at=now))

    def _event(self, tid: str, kind: str, now: float, payload: dict) -> None:
        self.store.append_event(tid, kind, json.dumps(payload, ensure_ascii=False, default=str), now)

    def _events(self, tid: str, kind: str) -> list[dict]:
        return [json.loads(e.payload) for e in self.store.list_events(tid) if e.kind == kind]

    def _has_selection(self, tid: str, version: int) -> bool:
        return any(p["version"] == version for p in self._events(tid, "selected"))

    def _load_selection(self, tid: str, version: int) -> Selection:
        for payload in reversed(self._events(tid, "selected")):
            if payload["version"] == version:
                return Selection.from_dict(payload["selection"])
        raise RuntimeError(f"找不到 {version_label(version)} 的选图记录")

    def _load_review_selection(self, tid: str, version: int,
                               review_round: int | None = None) -> dict[str, str]:
        """看板提交的逐图版本选择；无则返回空字典（走整版归档）。"""
        for payload in reversed(self._events(tid, "review_selection")):
            if payload.get("version") != version:
                continue
            if review_round is not None and payload.get("round") != review_round:
                continue
            return dict(payload.get("selections") or {})
        return {}

    def _retry_count(self, tid: str, version: int) -> int:
        """本版本自上次 retry_reset（继续重跑）以来的重试次数。"""
        count = 0
        for event in self.store.list_events(tid):
            payload = json.loads(event.payload)
            if payload.get("version") != version:
                continue
            if event.kind == "retry_reset":
                count = 0
            elif event.kind == "retry":
                count += 1
        return count

    def _pending_issues(self, tid: str, version: int) -> list[dict]:
        """本版本最近一次 retry/blocked/reject_items 记下的未通过项；无则为空（整款重跑）。

        retry_reset 只清掉更早的看板不合格项；自动验收的 retry/blocked 仍用于局部重跑。
        """
        skip_manual = False
        for event in reversed(self.store.list_events(tid)):
            if event.kind == "retry_reset":
                skip_manual = True
                continue
            if event.kind not in ("retry", "blocked", "reject_items"):
                continue
            if event.kind == "reject_items" and skip_manual:
                continue
            payload = json.loads(event.payload)
            if payload.get("version") != version:
                continue
            return list(payload.get("issues") or [])
        return []

    def _review_images(self, tid: str, version: int) -> list[str]:
        for payload in reversed(self._events(tid, "reviewed")):
            if payload["version"] == version:
                return list(payload["images"])
        raise RuntimeError("找不到本版审核图片列表")

    def _queue_state(self) -> str:
        """队列当前状态：paused / resumed / ""（从未暂停过）。"""
        events = [e for e in self.store.list_events(QUEUE_TASK_ID) if e.kind in ("paused", "resumed")]
        return events[-1].kind if events else ""

    def _is_paused(self) -> bool:
        return self._queue_state() == "paused"

    def _last_resume_at(self) -> float:
        resumes = [e.at for e in self.store.list_events(QUEUE_TASK_ID) if e.kind == "resumed"]
        return resumes[-1] if resumes else float("-inf")

    def _failure_streak(self) -> int:
        """从最近更新的任务往回数连续 failed 的款，只统计上次 resume 之后更新的。"""
        since = self._last_resume_at()
        streak = 0
        for task in sorted(self.store.list_tasks(), key=lambda t: (-t.updated_at, t.task_id)):
            if task.status != state.FAILED or task.updated_at <= since:
                break
            streak += 1
        return streak

    def _pause_if_needed(self, now: float) -> None:
        """连续失败达到阈值即写入暂停标记（粘性：仅 resume_queue 清除）。"""
        if self._is_paused() or self._failure_streak() < FAIL_PAUSE:
            return
        self._queue_event("paused", now)
        self._text_safe("队列已暂停：连续 3 款处理失败，请负责人检查后调用恢复")

    def _queue_event(self, kind: str, now: float) -> None:
        self.store.append_event(QUEUE_TASK_ID, kind, "{}", now)

    def _product_name(self, tid: str) -> str:
        task = self.store.get_task(tid)
        return task.product if task is not None else tid

    @staticmethod
    def _who(action: CardAction) -> str:
        return action.operator or "未知操作人"

    def _now(self) -> float:
        return self.clock()

    def _next_round(self, tid: str) -> int:
        return self.store.get_task(tid).review_round + 1

    def _review_url(self, task: Task, review_round: int) -> str | None:
        """生成本轮看板链接并落盘 token；未启用看板时返回 None。"""
        if not self.cfg.review.enabled:
            return None
        from pipeline.review_dashboard import create_review_token, review_base_url
        token = create_review_token(self.store, task, review_round,
                                    self.cfg.review.token_hours)
        return f"{review_base_url(self.cfg)}/r/{token}"

    def _console_url(self) -> str | None:
        """统一控制台链接；关闭时不发。审核页与控制台现在是同一个 8765 应用。"""
        if not self.cfg.console.enabled:
            return None
        from pipeline.console_launcher import access_url
        return access_url(self.cfg)

    def _feishu_callbacks(self) -> bool:
        """卡片按钮是否可用：配置开启，且执行器探测到回调订阅正常。

        飞书应用没在后台订阅 card.action.trigger 时自动降级：卡片只做通知，
        审核走控制台，客户不需要再做任何配置。
        """
        if not getattr(getattr(self.cfg, "feishu", None), "callbacks", False):
            return False
        return available(self.cfg.staging_root)

    def _write_round(self, tid: str, review_round: int) -> None:
        """同状态写入轮次（不改状态、不刷新 updated_at）。"""
        task = self.store.get_task(tid)
        self.store.upsert_task(replace(task, review_round=review_round))

    def _log(self, text: str) -> None:
        sys.stderr.write(text + "\n")

    def _call(self, fn: Callable, *args):
        """飞书发送：异常时最多重试 2 次（共 3 次），仍失败则抛出。"""
        for attempt in range(1, SEND_ATTEMPTS + 1):
            try:
                return fn(*args)
            except Exception:
                if attempt == SEND_ATTEMPTS:
                    raise
                time.sleep(self.send_retry_delay)

    def _text_safe(self, text: str) -> None:
        """文本通知失败只写 stderr，不影响状态流转。"""
        try:
            self._call(self.deps.send_text_fn, text)
        except Exception as exc:
            self._log(f"飞书文本发送失败: {exc!r} {text!r}")

    def _stage_refined(self, result: RefineResult, vdir: Path,
                       selection: Selection) -> tuple[RefineResult, list[dict]]:
        """把本次精修产物复制进 vdir/refined/，再与已有产物合并，返回 (合并结果, 未通过项)。

        合并后仍缺的图（本次未失败也无产物）补记为未通过，保证不会静默漏图。
        """
        dest = vdir / "refined"
        dest.mkdir(parents=True, exist_ok=True)
        if result.assets:
            copied = []
            for asset in result.assets:
                target = dest / asset.path.name
                if asset.path.resolve() != target.resolve():
                    shutil.copy2(asset.path, target)
                copied.append(replace(asset, path=target))
            issues = [dict(item) for item in result.failures]
            failed = {(Path(item["file"]).name, item.get("variant", "")) for item in issues}
            groups = selection.colors if selection.multi_color and selection.colors \
                else [type("G", (), {"name": "", "main": selection.main})()]
            for group in groups:
                for variant in self.cfg.variants:
                    stem = (f"主图-{variant_label(variant)}" if not group.name
                            else f"主图-{group.name}-{variant_label(variant)}")
                    if not (dest / f"{stem}.png").exists() \
                            and (Path(group.main).name, variant) not in failed:
                        issues.append({"file": Path(group.main).name, "variant": variant,
                                       "reason": "主图精修产物缺失"})
            for index, name in enumerate(selection.details, start=1):
                for variant in self.cfg.variants:
                    if not (dest / f"细节图-{index}-{variant_label(variant)}.jpg").exists() \
                            and (Path(name).name, variant) not in failed:
                        issues.append({"file": Path(name).name, "variant": variant,
                                       "reason": "精修产物缺失"})
            for index, name in enumerate(_purpose_names(selection, "wash_label"), start=1):
                for variant in self.cfg.variants:
                    if not (dest / f"水洗标-{index}-{variant_label(variant)}.jpg").exists() \
                            and (Path(name).name, variant) not in failed:
                        issues.append({"file": Path(name).name, "variant": variant,
                                       "reason": "水洗标产物缺失"})
            main_png = next((a.path for a in copied if a.kind == "main"), None)
            detail_jpgs = [a.path for a in copied if a.kind == "detail"]
            return RefineResult(main_png, detail_jpgs, issues, copied), issues

        for src in [result.main_png, *result.detail_jpgs]:
            if src is None:
                continue
            target = dest / Path(src).name
            if Path(src).resolve() != target.resolve():
                shutil.copy2(src, target)

        issues = [dict(item) for item in result.failures]
        failed = {item["file"] for item in issues}
        main_target = dest / MAIN_OUTPUT
        main = main_target if main_target.exists() else None
        main_name = Path(selection.main).name
        if main is None and main_name not in failed:
            issues.insert(0, {"file": main_name, "reason": "主图精修失败"})

        details: list[Path] = []
        for index, name in enumerate(selection.details, start=1):
            target = dest / f"细节图-{index}.jpg"
            if target.exists():
                details.append(target)
            elif Path(name).name not in failed:
                issues.append({"file": Path(name).name, "reason": "精修产物缺失"})
        return RefineResult(main, details, issues), issues

    def _report(self, task: Task, selection: Selection, verdicts: list[tuple[str, Verdict]],
                failures: list[str], rounds: int, status: str, now: float) -> dict:
        return {
            "task_id": task.task_id,
            "product": task.product,
            "version": task.version,
            "status": status,
            "staging_only": task.staging_only,
            "category": selection.category,
            "material": selection.material,
            "multi_color": selection.multi_color,
            "main": selection.main,
            "details": selection.details,
            "dropped": selection.dropped,
            "duplicates": selection.duplicates,
            "retry_rounds": rounds,
            "failures": failures,
            "verdicts": [
                {"image": name, "passed": v.passed, "failed": v.failed, "skipped": v.skipped,
                 "metrics": [asdict(r) for r in v.results]}
                for name, v in verdicts
            ],
            "generated_at": now,
        }

    def _write_report(self, vdir: Path, data: dict) -> None:
        (Path(vdir) / "report.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def build_deps(cfg: Config, rules_root: Path | None = None,
               prompts_root: Path | None = None,
               limit: DailyLimit | None = None) -> Deps:
    """真实依赖：cfg/rules 在此绑定，Orchestrator 只看到 Deps 的签名。

    limit 为豆包每日出图计数；不传时按 cfg 在暂存目录下新建，分类选图、尺码识别与
    精修生图共用同一个计数。rules_root/prompts_root 不传时按 cfg 取：规则随技能，
    提示词在工作区（客户可改）。
    """
    if limit is None:
        limit = DailyLimit(Path(cfg.staging_root) / DAILY_LIMIT_FILE,
                           cfg.doubao.daily_task_limit)
    rules_root = Path(rules_root or ROOT / "assets" / "rules")
    prompts_root = Path(prompts_root or prompt_store.root_of(cfg))
    # 升级上来的工作区可能还没有 prompts/：缺什么补什么，已改过的文件不覆盖
    try:
        prompt_store.ensure_prompts(prompts_root)
    except OSError as exc:  # 工作区不可写时退回技能默认模板，别让控制台起不来
        sys.stderr.write(f"提示词初始化失败，改用默认模板：{exc!r}\n")
        prompts_root = prompt_store.DEFAULT_ROOT

    def limited(work_dir: Path, prompt: str, doubao_cfg, *args, **kwargs):
        return run_task(work_dir, prompt, doubao_cfg, *args, limit=limit, **kwargs)
    select_rules = load_rule("select", rules_root)
    layout_rules = load_rule("layout", rules_root)
    size_rules = load_rule("size", rules_root)
    chat_id = cfg.feishu.chat_id
    lark_cli = cfg.feishu.lark_cli
    identity = getattr(cfg.feishu, "identity", "")

    def remind_occupied() -> None:
        try:
            feishu.send_text(chat_id, "豆包连续被占用，选图已放弃，请有人在豆包端释放后再处理",
                             lark_cli=lark_cli, identity=identity)
        except Exception as exc:
            sys.stderr.write(f"豆包占用提醒发送失败: {exc!r}\n")

    def select_fn(product_dir: Path, version: int) -> Selection:
        """前处理 + 分类选图：表格归类、缩略图、一次视觉调用、分类副本落盘。"""
        source = input_root(product_dir, cfg.input_dir)
        batch = batch_of(version)
        report = intake.run(product_dir, source, cfg.intake)
        audit.append(product_dir, batch, product_dir.name, "intake", {
            "tables": report.tables,
            "images": [{k: v for k, v in item.items() if k != "sha256"}
                       for item in report.images],
            "skipped": report.skipped,
        })
        if not report.images:
            raise RuntimeError("原始资料里没有可用的图片")

        thumbs = [Path(item["thumb"]) for item in report.images]
        work = _fresh_dir(Path(cfg.staging_root) / "_classify"
                          / product_key(product_dir) / f"v{version}")
        (work / "in").mkdir()
        for thumb in thumbs:
            shutil.copy2(thumb, work / "in" / thumb.name)

        inputs = [source / item["file"] for item in report.images]
        feedback = ""
        selection: Selection | None = None
        for attempt in range(1, 3):  # 校验失败重试 1 次，仍失败即报错（不猜）
            prompt = render_prompt(prompt_store.read(prompts_root, "classify.md"),
                                   thumbs, select_rules, feedback=feedback)
            code, output = _exec_doubao(command(work, cfg.doubao),
                                        work, cfg.doubao.timeout_seconds, remind_occupied,
                                        stdin_text=prompt, limit=limit)
            raw_path = work / f"classify-attempt-{attempt}.txt"
            raw_path.write_text(output, encoding="utf-8")
            if code != 0:
                raise RuntimeError(f"分类调用失败（code={code}）")
            if is_quota_exhausted(output):
                raise RuntimeError("豆包额度用尽，分类无法完成")
            try:
                selection = parse_selection(output)
            except ValueError as exc:
                feedback = f"上次输出无法解析：{exc}"
                audit.append(product_dir, batch, product_dir.name, "classify_attempt", {
                    "attempt": attempt, "raw": str(raw_path), "error": feedback,
                })
                continue
            classify.canonicalize_selection(selection, inputs)
            rule = select_rules.get(selection.category) or {"details": [4, 7]}
            errors = classify.validate_classification(selection, inputs, rule)
            if not errors:
                break
            feedback = "；".join(errors)
            audit.append(product_dir, batch, product_dir.name, "classify_attempt", {
                "attempt": attempt, "raw": str(raw_path), "errors": errors,
                "main": selection.main, "details": selection.details,
                "category": selection.category,
            })
        if selection is None or feedback:
            raise RuntimeError(f"分类校验未通过：{feedback}")

        identified, classified = classify.materialize(
            product_dir, batch, selection, report, source)
        audit.append(product_dir, batch, product_dir.name, "materialize", {
            "identified": str(identified),
            "classify": {
                "main": selection.main,
                "details": selection.details,
                "category": selection.category,
                "material": selection.material,
                "multi_color": selection.multi_color,
                "primary_color": selection.primary_color,
                "colors": [{"name": c.name, "main": c.main} for c in selection.colors],
                "duplicates": selection.duplicates,
                "unknown": sorted(n for n, p in selection.purposes.items() if p == "unknown"),
            },
            "classified": classified,
        })
        return selection

    def refine_fn(product_dir: Path, selection: Selection, version: int, *,
                  feedback: str | None = None, only: list[str] | None = None,
                  progress: Callable[[int, int, str], None] | None = None,
                  reuse: bool = False) -> RefineResult:
        work = _fresh_dir(Path(cfg.staging_root) / "_work" / product_key(product_dir) / f"v{version}")
        if only is not None or reuse:
            # 部分重跑或续跑：把本版本已有成品带入工作目录，refine 只重做缺失/指定的图，
            # 其余由 add_existing 回填。
            prior = (Path(cfg.staging_root) / product_key(product_dir)
                     / f"v{version}" / "refined")
            if prior.is_dir():
                seeded = work / "refined"
                seeded.mkdir(parents=True, exist_ok=True)
                for src in prior.iterdir():
                    if src.is_file():
                        shutil.copy2(src, seeded / src.name)
        rule = select_rules.get(selection.category, {})
        return refine.refine_product(input_root(product_dir, cfg.input_dir), selection, work,
                                     cfg.doubao, rule, run_fn=limited,
                                     feedback=feedback, only=only,
                                     variants=cfg.variants,
                                     prompts_root=prompts_root,
                                     progress=progress, reuse=reuse)

    def size_fn(product_dir: Path, selection: Selection, out_dir: Path) -> list[Path]:
        """识别手写尺码表并按模板渲染；没有 model_size 原图时直接返回空。"""
        names = size_chart.size_sources(selection)
        if not names:
            return []
        source = input_root(product_dir, cfg.input_dir)
        work = _fresh_dir(out_dir / "work")
        table = size_chart.recognize(
            [source / Path(name).name for name in names], work,
            prompt_store.read(prompts_root, "size.md"), size_rules,
            run=lambda prompt: _exec_doubao(command(work, cfg.doubao), work,
                                            cfg.doubao.timeout_seconds, remind_occupied,
                                            stdin_text=prompt, limit=limit))
        table = size_chart.normalize_size_table(table, size_rules)
        blocker = size_chart.render_blocker(table)
        if blocker:
            raise size_chart.SizeChartError(blocker)
        outputs = size_chart.render(table, size_rules, out_dir)
        (out_dir / "尺码表数据.json").write_text(
            json.dumps(size_chart.describe(table, size_rules), ensure_ascii=False, indent=2),
            encoding="utf-8")
        return outputs

    def verify_main_fn(product: Path, original: Path, category: str) -> Verdict:
        return verify.verify_main(product, original, cfg.verify, category)

    def verify_detail_fn(product: Path, original: Path) -> Verdict:
        return verify.verify_detail(product, original, cfg.verify)

    def layout_fn(refined: RefineResult, out_dir: Path, category: str, material: str) -> list[Path]:
        return layout.render_all(refined, out_dir, category, material, layout_rules)

    def archive_fn(staging_dir: Path, product_dir: Path, backup_dir: Path,
                   category: str | None) -> object:
        return staging.archive(staging_dir, product_dir, backup_dir, category=category)

    def archive_selected_fn(staging_dir: Path, product_dir: Path, backup_dir: Path,
                            category: str | None, selected: dict[str, str],
                            selection: Selection) -> object:
        return staging.archive_selected(staging_dir, product_dir, backup_dir, category,
                                        selection, selected, cfg.variants)

    def archive_finals_fn(staging_dir: Path, product_dir: Path, backup_dir: Path,
                          selection: Selection, selected: dict[str, str]) -> object:
        return staging.archive_finals(staging_dir, product_dir, backup_dir,
                                      selection, selected, cfg.variants)

    def notify_fn(card: dict) -> str:
        return feishu.send_card(chat_id, card, lark_cli=lark_cli, identity=identity)

    def upload_fn(path: Path) -> str:
        return feishu.upload_image(path, lark_cli=lark_cli, identity=identity)

    def send_images_fn(paths: list[Path]) -> list[str]:
        return feishu.send_images(chat_id, paths, lark_cli=lark_cli, identity=identity)

    def send_text_fn(text: str) -> str:
        return feishu.send_text(chat_id, text, lark_cli=lark_cli, identity=identity)

    return Deps(
        select_fn=select_fn,
        refine_fn=refine_fn,
        verify_main_fn=verify_main_fn,
        verify_detail_fn=verify_detail_fn,
        layout_fn=layout_fn,
        archive_fn=archive_fn,
        archive_selected_fn=archive_selected_fn,
        archive_finals_fn=archive_finals_fn,
        size_fn=size_fn,
        notify_fn=notify_fn,
        run_doubao=limited,
        upload_fn=upload_fn,
        send_images_fn=send_images_fn,
        send_text_fn=send_text_fn,
    )
