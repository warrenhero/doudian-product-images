"""审核链接 token 解析：按 token 直接查到款，不随库里款数与事件数变慢。"""

import json
import time

from pipeline.review_dashboard import resolve_token
from pipeline.store import Store, Task


def _store_with_links(tmp_path, count: int) -> tuple[Store, list[str]]:
    store = Store(tmp_path / "db.sqlite")
    store.init()
    tokens = []
    for index in range(count):
        tid = f"t{index}"
        store.upsert_task(Task(tid, f"p{index}", "dir", "archived", 1, "fp", 0.0))
        # 每款除了审核链接，还有一些别的事件，模拟真实库
        for kind in ("selected", "reviewed", "auto_archived"):
            store.append_event(tid, kind, json.dumps({"pad": "x" * 200}), 0.0)
        token = f"token-{index}"
        store.append_event(tid, "review_link", json.dumps({
            "version": 1, "round": 1, "token": token,
            "expires_at": time.time() + 3600}), 0.0)
        tokens.append(token)
    return store, tokens


def test_resolves_token_for_any_task(tmp_path):
    """库里款多时，最后一款的 token 也能查到对应的款与载荷。"""
    store, tokens = _store_with_links(tmp_path, count=40)
    try:
        task, payload, error = resolve_token(store, tokens[-1])
    finally:
        store.close()

    assert error == ""
    assert task.task_id == "t39"
    assert payload["round"] == 1


def test_expired_and_unknown_tokens(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    store.init()
    store.upsert_task(Task("t1", "p1", "dir", "archived", 1, "fp", 0.0))
    store.append_event("t1", "review_link", json.dumps({
        "version": 1, "round": 1, "token": "old", "expires_at": time.time() - 1}), 0.0)
    try:
        assert resolve_token(store, "old")[2] == "expired"
        assert resolve_token(store, "nope")[2] == "not_found"
    finally:
        store.close()


def test_reads_few_events_regardless_of_library_size(tmp_path):
    """解析一个 token 只读它自己那条事件，而不是全库所有款的所有事件。"""
    class Counting(Store):
        reads = 0

        def list_events(self, task_id):
            type(self).reads += 1
            return super().list_events(task_id)

    store, tokens = _store_with_links(tmp_path, count=40)
    store.close()
    counting = Counting(tmp_path / "db.sqlite")
    try:
        Counting.reads = 0
        resolve_token(counting, tokens[0])
    finally:
        counting.close()

    assert Counting.reads == 0
