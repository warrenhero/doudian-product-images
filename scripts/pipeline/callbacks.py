"""飞书卡片回调：解析 card.action.trigger 事件，并以先点生效决定动作是否生效。

同一版本、同一轮次的审核决策由 Store.put_decision 的主键去重保证只生效一次；
轮次不是当前轮次的按钮（过期卡片）返回 "stale"，不做任何处理。

回调是否可用由程序自己探测（见 consume 的 on_ready / CallbacksNotSubscribed），
不在后台订阅 card.action.trigger 时自动降级为卡片不带按钮、审核走控制台。
"""

import json
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from pipeline.feishu import SubprocessFn
from pipeline.proc import no_window, resolve_cli
from pipeline.store import Store

# 探测结果落盘：执行器启动时清掉，收到 lark-cli 的 ready 标记后写回。
# 卡片发送方（执行器 / 控制台 / 补发脚本）据此决定带不带按钮。
CALLBACKS_FLAG = "lark_callbacks.enabled"


class CallbacksNotSubscribed(RuntimeError):
    """飞书应用没有在后台订阅 card.action.trigger，卡片按钮永远收不到点击。"""


def mark_available(root, available: bool) -> None:
    """记录回调是否可用；失败不影响主流程。"""
    path = Path(root) / CALLBACKS_FLAG
    try:
        if available:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("1", encoding="utf-8")
        elif path.exists():
            path.unlink()
    except OSError:
        pass


def available(root) -> bool:
    """上一次探测的结果：回调是否真的能收到点击。"""
    return (Path(root) / CALLBACKS_FLAG).is_file()


@dataclass
class CardAction:
    """一次卡片按钮点击。form_value 仅表单提交时存在。"""

    task_id: str
    version: int
    action: str
    operator: str
    ts: float
    form_value: dict | None = None
    review_round: int = 0


def parse_action(event: dict) -> CardAction | None:
    """取出卡片动作；非卡片事件或缺少必要字段返回 None。

    两种形状都认：飞书原始事件（event.action.value 嵌套）和 lark-cli event consume
    的扁平解码输出（action_value / form_value 是 JSON 字符串）。
    无 form_value 的 reject 是送审卡的【不合格】按钮，记为 reject_open（只打开表单，不决策）；
    带 form_value 的 reject 是表单【提交】，为正常决策。
    operator 与 event_time 非法或缺失时不报错：operator 取 ""，ts 取 0.0。
    """
    if not isinstance(event, dict):
        return None
    body = event.get("event")
    if isinstance(body, dict) and isinstance(body.get("action"), dict):
        return _parse_nested(body)
    return _parse_flat(event)


def _parse_nested(body: dict) -> CardAction | None:
    """飞书原始事件形状：{"event": {"action": {"value": {...}}}}。"""
    try:
        value = body["action"]["value"]
    except (KeyError, TypeError):
        return None
    form_value = body["action"].get("form_value")
    try:
        operator = body["operator"]["operator_id"]["open_id"]
    except (KeyError, TypeError):
        operator = ""
    try:
        ts = float(body["event_time"]) / 1000
    except (KeyError, TypeError, ValueError):
        ts = 0.0
    return _build(value, form_value, operator, ts)


def _parse_flat(event: dict) -> CardAction | None:
    """lark-cli 解码后的扁平形状：action_value / form_value 为 JSON 字符串。"""
    try:
        value = json.loads(event.get("action_value") or "")
    except (TypeError, ValueError):
        return None
    form_value = None
    try:
        raw = event.get("form_value")
        form_value = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        form_value = None
    operator = event.get("operator_id")
    if not isinstance(operator, str):
        operator = ""
    try:
        ts = float(event.get("timestamp") or 0) / 1000
    except (TypeError, ValueError):
        ts = 0.0
    return _build(value, form_value, operator, ts)


def _build(value, form_value, operator: str, ts: float) -> CardAction | None:
    """把动作值归一成 CardAction；缺 task_id / 版本 / 动作时返回 None。"""
    try:
        task_id, version, action = value["task_id"], value["version"], value["action"]
        review_round = value["round"]
    except (KeyError, TypeError):
        return None
    if not task_id:
        return None
    if not isinstance(operator, str):
        operator = ""
    if action == "reject" and form_value is None:
        action = "reject_open"
    return CardAction(task_id, version, action, operator, ts, form_value, review_round)


def handle_action(action: CardAction, store: Store,
                  handlers: dict[str, Callable[[CardAction], None]]) -> str:
    """执行动作：过期轮次返回 stale；reject_open 只回调不决策；其余先经 put_decision 占位，仅首次点击调用 handler。"""
    task = store.get_task(action.task_id)
    if task is not None and task.review_round != action.review_round:
        return "stale"
    if action.action == "reject_open":
        handler = handlers.get("reject_open")
        if handler is None:
            return "ignored"
        handler(action)
        return "form_opened"
    handler = handlers.get(action.action)
    if handler is None:
        return "ignored"
    if not store.put_decision(action.task_id, action.version, action.action,
                              action.operator, action.ts,
                              review_round=action.review_round):
        return "already_decided"
    handler(action)
    return "accepted"


def consume(chat_id: str, on_event: Callable[[dict], None], run_fn: SubprocessFn,
            *, lark_cli: str = "lark-cli", identity: str = "",
            on_ready: Callable[[], None] | None = None) -> None:
    """长连接消费卡片回调，逐行解析 JSON 后交给 on_event；空行跳过，单行失败只记 stderr。

    chat_id 未使用：lark-cli 的 card.action.trigger 没有按群过滤的能力；
    run_fn 仅为保持签名兼容保留。
    stderr 出现 `[event] ready` 表示订阅正常，回调 on_ready；
    应用没在后台订阅时退出并结合 stderr 抛 CallbacksNotSubscribed，由调用方降级。
    """
    as_args = ["--as", identity] if identity else []
    proc = subprocess.Popen([resolve_cli(lark_cli), "event", "consume", "card.action.trigger", *as_args],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace",
                            creationflags=no_window())
    tail: list[str] = []

    def drain() -> None:
        """收集 stderr：用来判断是订阅缺失还是普通异常，顺手识别 ready 标记。"""
        for line in proc.stderr:
            text = line.rstrip("\n")
            if "[event] ready" in text and on_ready is not None:
                on_ready()
            tail.append(text)
            del tail[:-30]  # 长跑只需要最后几行

    watcher = threading.Thread(target=drain, name="callbacks-stderr", daemon=True)
    watcher.start()
    try:
        for line in proc.stdout:
            if not line.strip():
                continue
            try:
                on_event(json.loads(line))
            except Exception as exc:
                sys.stderr.write(f"回调处理失败: {exc!r} {line!r}\n")
    finally:
        proc.stdout.close()
        code = proc.wait()
        watcher.join(timeout=1)
        proc.stderr.close()
        if code != 0 and any("not subscribed" in line for line in tail):
            raise CallbacksNotSubscribed(
                _envelope_message(tail) or "飞书应用未订阅 card.action.trigger")


def _envelope_message(lines: list[str]) -> str:
    """从 lark-cli 的 JSON 错误信封里取出 error.message；取不到返回空串。"""
    try:
        return str(json.loads("\n".join(lines))["error"]["message"])
    except (ValueError, KeyError, TypeError):
        return ""
