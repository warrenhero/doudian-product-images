"""逐图审核路由（ConsoleServer 混入）：页面、清单、图片、提交与审核列表。

从 console_server.py 拆出，避免单个 HTTP 服务文件持续膨胀；所有方法依赖宿主
ConsoleServer 提供的 cfg / deps / clock / _store() / _orchestrator() / _ensure_service()。
"""

from __future__ import annotations

import json
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from . import state
from .callbacks import CardAction
from .orchestrator import Orchestrator
from .review_dashboard import (build_manifest, create_review_token, media_path,
                               resolve_token)
from .store import Store

REVIEW_HTML = Path(__file__).with_name("review_ui.html")
DECISION_LABELS = {
    "approve": "已通过",
    "approve_selected": "已通过",
    "reject": "已打回",
    "reject_items": "已打回",
    "retry": "继续重跑",
    "manual": "人工接手",
}
STATUS_LABELS = {
    state.DISCOVERED: "待入库", state.SEALING: "封包", state.QUEUED: "排队中",
    state.SELECTING: "识别选图", state.REFINING: "生成中", state.LAYING_OUT: "排版",
    state.VERIFYING: "验收", state.AWAITING_REVIEW: "待审核", state.REMINDED: "已提醒",
    state.APPROVED: "已通过", state.ARCHIVING: "归档中", state.ARCHIVED: "已完成",
    state.RETRYING: "重试中", state.FAILED: "失败", state.MANUAL_REQUIRED: "需人工",
    state.HANDED_OFF: "已转人工", state.EXPIRED: "已过期", state.HISTORY: "历史",
}


def _wall_time(ts: float) -> float:
    """把 local_now 口径的入库时间转回真实 epoch，供前端按本地时区显示。"""
    return float(ts) + time.timezone


class ReviewRoutesMixin:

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
            self._reconcile_archived(store)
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
        store = self._store()
        try:
            self._reconcile_archived(store)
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

        未决策的款进「待审核」；已提交的审核记录（包括打回后正在重做、旧轮次
        或已归档）按提交时间进「审核历史」，可查看，已完成的还能再次审核。
        之前发出去的审核链接不受时间窗口影响，仍然可以直接打开。
        """
        now = self.clock()
        start, end = _review_window(now, day)
        store = self._store()
        try:
            self._reconcile_archived(store)
            items: list[dict] = []
            history: list[dict] = []
            days: dict[str, set[str]] = {}
            for task in store.list_tasks():
                if task.staging_only:
                    continue
                decisions = [d for d in store.list_decisions(task.task_id)
                             if d.version == task.version]
                current = next((d for d in decisions
                                if d.review_round == task.review_round), None)
                # 仍在等人工确认、且本轮尚未提交的款进「待审核」
                if (task.status in (state.AWAITING_REVIEW, state.REMINDED,
                                    state.ARCHIVED)
                        and current is None):
                    day_key = time.strftime("%Y-%m-%d", time.localtime(
                        _wall_time(task.updated_at)))
                    days.setdefault(day_key, set()).add(task.task_id)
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
                        "pending": (task.status == state.AWAITING_REVIEW
                                    and _is_blocked(store, task)),
                        "version": task.version,
                        "round": task.review_round,
                        "updated_at": _wall_time(task.updated_at),
                        "url": f"/r/{token}" if token else "",
                    })
                # 每次已提交的审核都留在历史里：打回后状态变为排队/生成中也不消失
                for decision in decisions:
                    decided_at = float(decision.decided_at)
                    decided_local = decided_at - time.timezone
                    day_key = time.strftime("%Y-%m-%d", time.localtime(decided_at))
                    days.setdefault(day_key, set()).add(task.task_id)
                    if not start <= decided_local < end:
                        continue
                    token = create_review_token(store, task, decision.review_round,
                                                self.cfg.review.token_hours)
                    history.append({
                        "task_id": task.task_id,
                        "product": task.product,
                        "status": task.status,
                        "status_label": STATUS_LABELS.get(task.status, task.status),
                        "decision_label": DECISION_LABELS.get(decision.action,
                                                              decision.action),
                        "version": task.version,
                        "round": decision.review_round,
                        "decided_at": decided_at,
                        "url": f"/r/{token}" if token else "",
                        # 仅已归档且是当前轮次决策时允许直接开启新一轮复核
                        "can_reopen": (task.status == state.ARCHIVED
                                       and decision.review_round == task.review_round),
                    })
        finally:
            store.close()
        items.sort(key=lambda item: (-item["updated_at"], item["product"]))
        history.sort(key=lambda item: (-item["decided_at"], item["product"]))
        return {
            "items": items,
            "history": history,
            "scope": {"day": day, "start": _wall_time(start), "end": _wall_time(end)},
            "days": [{"date": key, "count": len(task_ids)}
                     for key, task_ids in sorted(days.items(), reverse=True)],
        }

    def review_again(self, task_id: str) -> dict:
        """对已审核完成的款开启新一轮审核：本轮已决策则轮次 +1，否则复用当前轮。"""
        store = self._store()
        try:
            self._reconcile_archived(store)
            task = store.get_task(task_id)
            if task is None:
                raise KeyError("任务不存在")
            if task.status != state.ARCHIVED or task.staging_only:
                raise ValueError("只有已完成且已审核的款可以再次审核")
            if store.get_decision(task.task_id, task.version,
                                  review_round=task.review_round) is not None:
                task = replace(task, review_round=task.review_round + 1)
                store.upsert_task(task)
            token = create_review_token(store, task, task.review_round,
                                        self.cfg.review.token_hours)
            if not token:
                raise RuntimeError("无法创建审核链接")
            return {"ok": True, "round": task.review_round, "url": f"/r/{token}"}
        finally:
            store.close()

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


