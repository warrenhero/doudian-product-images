"""SQLite 状态库：任务、版本、决策、事件与选择结果五张表，WAL 模式便于编排器与卡片回调并发读写。

所有写操作都用 `with self._conn:` 统一提交；`put_decision` 依赖主键冲突忽略
实现"先点生效"，无需额外加锁。决策按 (task_id, version, review_round) 去重，
review_round 每次送出送审卡或待处理卡时递增，使旧轮次的按钮无法影响新轮次。
库为新建，表结构直接定义，不做迁移。
"""

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(task_id TEXT PRIMARY KEY, product TEXT, dir TEXT,
  status TEXT, version INTEGER, fingerprint TEXT, updated_at REAL,
  staging_only INTEGER NOT NULL DEFAULT 0, review_round INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS versions(task_id TEXT, version INTEGER, fingerprint TEXT,
  staging_dir TEXT, created_at REAL, batch TEXT NOT NULL DEFAULT '',
  PRIMARY KEY(task_id, version));
CREATE TABLE IF NOT EXISTS decisions(task_id TEXT, version INTEGER, review_round INTEGER,
  action TEXT, actor TEXT, decided_at REAL, PRIMARY KEY(task_id, version, review_round));
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT,
  at REAL, kind TEXT, payload TEXT);
CREATE TABLE IF NOT EXISTS selections(id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL, task_id TEXT NOT NULL, version INTEGER NOT NULL,
  review_round INTEGER NOT NULL DEFAULT 0, payload TEXT NOT NULL, at REAL NOT NULL,
  UNIQUE(kind, task_id, version, review_round));
"""

# 按款取某类事件（run_now / resume 等标记的读写判断）与按 kind+token 找审核链接
_INDEXES = """
CREATE INDEX IF NOT EXISTS events_task_kind ON events(task_id, kind);
CREATE INDEX IF NOT EXISTS events_review_link ON events(kind, json_extract(payload, '$.token'));
CREATE INDEX IF NOT EXISTS selections_task_version ON selections(task_id, version);
"""

_TASK_COLUMNS = ("task_id, product, dir, status, version, fingerprint, updated_at,"
                 " staging_only, review_round")


@dataclass
class Task:
    """一条商品任务；version 为当前产出版本号，staging_only 表示只留暂存不推卡，
    review_round 为当前送审/待处理卡的轮次。"""

    task_id: str
    product: str
    dir: str
    status: str
    version: int
    fingerprint: str
    updated_at: float
    staging_only: bool = False
    review_round: int = 0


@dataclass
class Decision:
    """员工（或系统）对某一版本某一轮次的审核决策。"""

    task_id: str
    version: int
    review_round: int
    action: str
    actor: str
    decided_at: float


@dataclass
class Event:
    """任务事件流水，payload 由调用方约定（通常为 JSON 字符串）。"""

    id: int
    task_id: str
    at: float
    kind: str
    payload: str


def _task(row) -> Task:
    return Task(row[0], row[1], row[2], row[3], row[4], row[5], row[6], bool(row[7]), row[8])


class Store:
    """状态库门面；同一进程内共享一个连接，WAL 下可与其他连接并发。"""

    def __init__(self, db_path: Path):
        self._conn = sqlite3.connect(db_path)
        self._conn.execute("PRAGMA journal_mode=WAL")

    def init(self) -> None:
        """建表（幂等），为旧库补 versions.batch 列与 events 查询索引。"""
        with self._conn:
            self._conn.executescript(_SCHEMA)
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(versions)")}
            if "batch" not in columns:
                self._conn.execute(
                    "ALTER TABLE versions ADD COLUMN batch TEXT NOT NULL DEFAULT ''")
            # 事件流水只增不删；审核页每张缩略图都按 kind+token 查一次，全表扫描会越来越慢
            self._conn.executescript(_INDEXES)

    def close(self) -> None:
        """关闭连接；仅由创建该连接的线程调用。"""
        self._conn.close()

    def upsert_task(self, task: Task) -> None:
        """按主键插入或整行覆盖任务。"""
        with self._conn:
            self._conn.execute(
                f"INSERT INTO tasks({_TASK_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(task_id) DO UPDATE SET"
                " product=excluded.product, dir=excluded.dir, status=excluded.status,"
                " version=excluded.version, fingerprint=excluded.fingerprint,"
                " updated_at=excluded.updated_at, staging_only=excluded.staging_only,"
                " review_round=excluded.review_round",
                (
                    task.task_id, task.product, task.dir, task.status, task.version,
                    task.fingerprint, task.updated_at, int(task.staging_only),
                    task.review_round,
                ),
            )

    def get_task(self, task_id: str) -> Task | None:
        """按 ID 取任务，不存在返回 None。"""
        row = self._conn.execute(
            f"SELECT {_TASK_COLUMNS} FROM tasks WHERE task_id=?", (task_id,),
        ).fetchone()
        return None if row is None else _task(row)

    def list_tasks(self, status: str | None = None) -> list[Task]:
        """列出任务，可按状态过滤；按 task_id 排序保证确定性。"""
        sql = f"SELECT {_TASK_COLUMNS} FROM tasks"
        params: tuple = ()
        if status is not None:
            sql += " WHERE status=?"
            params = (status,)
        sql += " ORDER BY task_id"
        return [_task(r) for r in self._conn.execute(sql, params).fetchall()]

    def update_status_if(self, task_id: str, expected: str, status: str,
                         now: float) -> bool:
        """仅当任务仍是 expected 状态时更新状态与 updated_at；并发下避免覆盖已流转的任务。"""
        with self._conn:
            cur = self._conn.execute(
                "UPDATE tasks SET status=?, updated_at=? WHERE task_id=? AND status=?",
                (status, now, task_id, expected),
            )
            return cur.rowcount > 0

    def new_version(self, task_id: str, fingerprint: str, staging_dir: str,
                    batch: str = "") -> int:
        """版本号自增并写回新 fingerprint，同时插入 versions 行，返回新版本号。"""
        with self._conn:
            row = self._conn.execute(
                "SELECT version FROM tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            if row is None:
                raise KeyError(task_id)
            version = (row[0] or 0) + 1
            self._conn.execute(
                "UPDATE tasks SET version=?, fingerprint=? WHERE task_id=?",
                (version, fingerprint, task_id),
            )
            self._conn.execute(
                "INSERT INTO versions(task_id, version, fingerprint, staging_dir, created_at, batch)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (task_id, version, fingerprint, staging_dir, time.time(), batch),
            )
        return version

    def record_staging(self, task_id: str, version: int, staging_dir: str) -> None:
        """更新已存在版本行的暂存目录。"""
        with self._conn:
            self._conn.execute(
                "UPDATE versions SET staging_dir=? WHERE task_id=? AND version=?",
                (staging_dir, task_id, version),
            )

    def put_decision(self, task_id: str, version: int, action: str, actor: str,
                     now: float, *, review_round: int) -> bool:
        """首次决策生效：按 (task_id, version, review_round) 插入成功返回 True，已存在则忽略并返回 False。"""
        with self._conn:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO decisions(task_id, version, review_round, action, actor,"
                " decided_at) VALUES (?, ?, ?, ?, ?, ?)",
                (task_id, version, review_round, action, actor, now),
            )
            return cur.rowcount > 0

    def delete_decision(self, task_id: str, version: int, *, review_round: int) -> None:
        """撤销本轮决策占位：动作未生效时允许重新提交同一轮。"""
        with self._conn:
            self._conn.execute(
                "DELETE FROM decisions WHERE task_id=? AND version=? AND review_round=?",
                (task_id, version, review_round),
            )

    def get_decision(self, task_id: str, version: int, *, review_round: int) -> Decision | None:
        """取指定版本与轮次的决策，不存在返回 None。"""
        row = self._conn.execute(
            "SELECT task_id, version, review_round, action, actor, decided_at FROM decisions"
            " WHERE task_id=? AND version=? AND review_round=?",
            (task_id, version, review_round),
        ).fetchone()
        return None if row is None else Decision(*row)

    def list_decisions(self, task_id: str) -> list[Decision]:
        """按决策时间升序列出某任务的所有审核记录（审核历史用）。"""
        rows = self._conn.execute(
            "SELECT task_id, version, review_round, action, actor, decided_at FROM decisions"
            " WHERE task_id=? ORDER BY decided_at, review_round",
            (task_id,),
        ).fetchall()
        return [Decision(*row) for row in rows]

    def put_selection(self, kind: str, task_id: str, version: int, payload: dict,
                      now: float, *, review_round: int = 0) -> None:
        """保存选图/审核选择结果；同一 (kind, task_id, version, round) 只保留最新一份。"""
        with self._conn:
            self._conn.execute(
                "INSERT INTO selections(kind, task_id, version, review_round, payload, at)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(kind, task_id, version, review_round) DO UPDATE SET"
                " payload=excluded.payload, at=excluded.at",
                (kind, task_id, version, review_round,
                 json.dumps(payload, ensure_ascii=False, default=str), now),
            )

    def get_selection(self, kind: str, task_id: str, version: int, *,
                      review_round: int | None = None) -> dict | None:
        """读取选择结果；review_round 为 None 时取该版本最新一份，无则返回 None。"""
        if review_round is None:
            row = self._conn.execute(
                "SELECT payload FROM selections WHERE kind=? AND task_id=? AND version=?"
                " ORDER BY id DESC LIMIT 1",
                (kind, task_id, version),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT payload FROM selections WHERE kind=? AND task_id=? AND version=?"
                " AND review_round=? ORDER BY id DESC LIMIT 1",
                (kind, task_id, version, review_round),
            ).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row[0])
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def append_event(self, task_id: str, kind: str, payload: str, now: float) -> None:
        """追加一条事件流水。"""
        with self._conn:
            self._conn.execute(
                "INSERT INTO events(task_id, at, kind, payload) VALUES (?, ?, ?, ?)",
                (task_id, now, kind, payload),
            )

    def list_events(self, task_id: str) -> list[Event]:
        """按自增 ID 升序列出任务事件（最后一个即最新）。"""
        return [
            Event(*row)
            for row in self._conn.execute(
                "SELECT id, task_id, at, kind, payload FROM events"
                " WHERE task_id=? ORDER BY id",
                (task_id,),
            ).fetchall()
        ]

    def recent_events(self, kind: str | tuple[str, ...], limit: int = 20) -> list[Event]:
        """按类型取最近的事件（跨任务，新的在前），用于汇总打回原因等。

        `kind` 可以是单个类型，也可以是类型元组（一次取多类）。
        """
        kinds = (kind,) if isinstance(kind, str) else tuple(kind)
        if not kinds:
            return []
        marks = ",".join("?" * len(kinds))
        rows = self._conn.execute(
            "SELECT id, task_id, at, kind, payload FROM events"
            f" WHERE kind IN ({marks}) ORDER BY id DESC LIMIT ?",
            (*kinds, int(limit)),
        ).fetchall()
        return [Event(*row) for row in rows]

    def find_event_by_token(self, kind: str, token: str) -> Event | None:
        """按事件类型与载荷里的 token 找事件；命中索引，不随库的大小变慢。"""
        row = self._conn.execute(
            "SELECT id, task_id, at, kind, payload FROM events"
            " WHERE kind=? AND json_extract(payload, '$.token')=? ORDER BY id DESC LIMIT 1",
            (kind, token),
        ).fetchone()
        return None if row is None else Event(*row)

    def delete_task(self, task_id: str) -> None:
        """彻底移除一个任务的记录（任务、版本、决策、选择与事件流水），不触碰磁盘文件。"""
        with self._conn:
            for table in ("tasks", "versions", "decisions", "events", "selections"):
                self._conn.execute(f"DELETE FROM {table} WHERE task_id=?", (task_id,))

    def consecutive_failures(self) -> int:
        """按 updated_at 倒序，统计从头开始连续 failed 的任务数。"""
        rows = self._conn.execute(
            "SELECT status FROM tasks ORDER BY updated_at DESC, task_id"
        ).fetchall()
        count = 0
        for (status,) in rows:
            if status != "failed":
                break
            count += 1
        return count
