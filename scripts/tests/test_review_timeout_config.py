"""审核超时与过期时间取自配置，不再写死 12 小时 / 24 小时。"""

from datetime import time as TimeOfDay
from types import SimpleNamespace

from pipeline import state
from pipeline.orchestrator import Orchestrator
from pipeline.store import Store, Task

SENT = 1000.0


def _build(tmp_path, remind_hours: int, expire_hours: int):
    store = Store(tmp_path / "db.sqlite")
    store.init()
    store.upsert_task(Task("t1", "p1", str(tmp_path / "p1"), state.AWAITING_REVIEW, 1, "fp",
                           SENT))
    texts: list[str] = []
    cfg = SimpleNamespace(
        run_window=(TimeOfDay(19, 0), TimeOfDay(8, 0)), staging_root=tmp_path / "staging",
        feishu=SimpleNamespace(review_timeout_hours=remind_hours, expire_hours=expire_hours))
    orch = Orchestrator(cfg, store, SimpleNamespace(send_text_fn=texts.append),
                        rules_fp="x", clock=lambda: SENT)
    return orch, store, texts


def test_remind_and_expire_follow_config(tmp_path):
    """提醒与过期都按配置的小时数；两个时间点之间只提醒一次，不改 updated_at。"""
    orch, store, texts = _build(tmp_path, remind_hours=3, expire_hours=6)

    assert orch.expire_cycle(SENT + 2 * 3600) == []
    assert store.get_task("t1").status == state.AWAITING_REVIEW

    assert orch.expire_cycle(SENT + 3 * 3600 + 1) == ["t1"]
    task = store.get_task("t1")
    assert task.status == state.REMINDED
    assert task.updated_at == SENT
    assert any("3 小时" in text for text in texts)

    assert orch.expire_cycle(SENT + 4 * 3600) == []

    assert orch.expire_cycle(SENT + 6 * 3600 + 1) == ["t1"]
    assert store.get_task("t1").status == state.EXPIRED


def test_remind_never_fires_after_expiry(tmp_path):
    """提醒时间配得比过期时间长时，不会先提醒后过期，到点直接过期。"""
    orch, store, texts = _build(tmp_path, remind_hours=10, expire_hours=6)

    assert orch.expire_cycle(SENT + 7 * 3600) == ["t1"]

    assert store.get_task("t1").status == state.EXPIRED
    assert texts == [] or all("提醒" not in text for text in texts)
