"""任务状态机：集中定义合法流转，非法流转抛 `IllegalTransition`。

状态字符串与 SQLite 落库值、飞书卡片字段共用同一套字面量，避免各处拼写漂移。
`history` 仅表示启动前就存在的目录、不自动处理；`staging_only` 任务跑完只留暂存。
"""

# 状态常量（与 store.py、飞书卡片共用）
DISCOVERED = "discovered"
SEALING = "sealing"
QUEUED = "queued"
SELECTING = "selecting"
REFINING = "refining"
LAYING_OUT = "laying_out"
VERIFYING = "verifying"
AWAITING_REVIEW = "awaiting_review"
APPROVED = "approved"
ARCHIVING = "archiving"
ARCHIVED = "archived"
RETRYING = "retrying"
FAILED = "failed"
REJECTED = "rejected"
MANUAL_REQUIRED = "manual_required"
HANDED_OFF = "handed_off"
EXPIRED = "expired"
REMINDED = "reminded"
HISTORY = "history"

# 运行态：失败后统一转 failed，retrying 可回到其中任一态继续
RUNNING = {SEALING, SELECTING, REFINING, LAYING_OUT, VERIFYING}

_ALL = {
    DISCOVERED, SEALING, QUEUED, SELECTING, REFINING, LAYING_OUT, VERIFYING,
    AWAITING_REVIEW, APPROVED, ARCHIVING, ARCHIVED, RETRYING, FAILED, REJECTED,
    MANUAL_REQUIRED, HANDED_OFF, EXPIRED, REMINDED, HISTORY,
}

ALLOWED: dict[str, set[str]] = {
    DISCOVERED: {SEALING},
    SEALING: {QUEUED, FAILED},
    QUEUED: {SELECTING, REFINING, MANUAL_REQUIRED, FAILED},
    SELECTING: {REFINING, FAILED, MANUAL_REQUIRED},
    REFINING: {LAYING_OUT, FAILED},
    LAYING_OUT: {VERIFYING, FAILED},
    VERIFYING: {AWAITING_REVIEW, FAILED, RETRYING, ARCHIVED},
    AWAITING_REVIEW: {APPROVED, REJECTED, HANDED_OFF, EXPIRED, REMINDED, MANUAL_REQUIRED},
    APPROVED: {ARCHIVING},
    # 归档失败回到 approved 由 _retry_approved 重试；崩溃遗留则由 recover 回到 approved
    ARCHIVING: {ARCHIVED, APPROVED},
    REJECTED: set(),
    RETRYING: set(RUNNING) | {FAILED},
    # 人工处理失败后可经 requeue 继续重跑
    FAILED: set(),
    # 已提醒过：员工仍可直接通过/驳回/人工接手，或超时过期
    REMINDED: {APPROVED, REJECTED, EXPIRED, MANUAL_REQUIRED},
    MANUAL_REQUIRED: set(),
    # 归档后成品目录被手动删除等异常：对账时转为失败，等待人工重试或重新运行
    ARCHIVED: {FAILED},
    EXPIRED: set(),
    HANDED_OFF: set(),
    HISTORY: set(),
}
# 任何非初始状态都可回到 queued：新版本入队、卡片重跑、requeue、启动恢复
for _status in _ALL - {DISCOVERED, QUEUED, ARCHIVING}:
    ALLOWED[_status].add(QUEUED)


class IllegalTransition(Exception):
    """状态机不允许的流转。"""


def transition(cur: str, nxt: str) -> str:
    """校验 cur -> nxt 合法并返回 nxt；非法时抛 IllegalTransition。"""
    if nxt not in ALLOWED.get(cur, set()):
        raise IllegalTransition(f"{cur} -> {nxt}")
    return nxt
