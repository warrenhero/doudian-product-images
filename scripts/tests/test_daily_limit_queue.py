"""每日出图上限：达到上限后款回到队列等下一天，不算失败、不暂停队列。"""

from datetime import time as TimeOfDay
from types import SimpleNamespace

from pipeline import state
from pipeline.doubao import DailyLimitReached
from pipeline.orchestrator import Orchestrator
from pipeline.select import Selection
from pipeline.store import Store, Task

NIGHT = 21 * 3600  # 窗口 19:00–08:00 内


def _limit(*args, **kwargs):
    raise DailyLimitReached()


def _build(tmp_path, refine):
    store = Store(tmp_path / "db.sqlite")
    store.init()
    (tmp_path / "p1").mkdir()
    (tmp_path / "vdir").mkdir()
    store.upsert_task(Task("t1", "p1", str(tmp_path / "p1"), state.QUEUED, 1, "fp", NIGHT))
    (tmp_path / "staging").mkdir()
    texts: list[str] = []
    cfg = SimpleNamespace(
        run_window=(TimeOfDay(19, 0), TimeOfDay(8, 0)), staging_root=tmp_path / "staging",
        input_dir="", variants=("iron",),
        review=SimpleNamespace(enabled=False, auto_archive=True),
        feishu=SimpleNamespace(callbacks=False))
    deps = SimpleNamespace(
        send_text_fn=texts.append,
        select_fn=lambda product_dir, version: Selection("a.png", [], category="shirt"),
        refine_fn=refine, layout_fn=lambda *args: [], verify_main_fn=lambda *args: None)
    orch = Orchestrator(cfg, store, deps, rules_fp="x", clock=lambda: NIGHT)
    return orch, store, texts


def test_limit_hit_keeps_task_queued_and_stops_queue(tmp_path):
    """精修时额度用完：款回到 queued（保留选图结果），不计失败、不暂停队列。"""
    orch, store, texts = _build(tmp_path, _limit)

    tid = orch.run_cycle(NIGHT)

    task = store.get_task("t1")
    assert tid == "t1"
    assert task.status == state.QUEUED
    assert orch._has_selection("t1", 1)  # 下次不用重新选图
    assert orch._failure_streak() == 0  # 不计入「连续失败暂停」
    assert not orch._is_paused()
    assert any("上限" in text for text in texts)


def test_limit_hit_before_selection_leaves_task_queued(tmp_path):
    """选图时额度就用完了：款原样留在队列，没有半截状态。"""
    def select(product_dir, version):
        raise DailyLimitReached()

    orch, store, _ = _build(tmp_path, lambda *a, **k: None)
    orch.deps.select_fn = select

    orch.run_cycle(NIGHT)

    assert store.get_task("t1").status == state.QUEUED


def test_queue_does_not_start_next_task_after_limit(tmp_path):
    """额度用完后同一轮不再取下一款；run_cycle 返回后由执行器的空闲等待接手。"""
    orch, store, _ = _build(tmp_path, _limit)
    store.upsert_task(Task("t2", "p2", str(tmp_path / "p1"), state.QUEUED, 1, "fp", NIGHT))

    orch.run_cycle(NIGHT)

    assert [store.get_task(t).status for t in ("t1", "t2")] == [state.QUEUED, state.QUEUED]


def test_limit_clears_immediate_request(tmp_path):
    """「立即处理」的款撞上限：放回队列并清掉立即标记，执行器不会为它一直空转。"""
    orch, store, _ = _build(tmp_path, _limit)
    store.append_event("t1", "run_now", '{"version": 1}', NIGHT)

    orch.run_cycle(NIGHT)

    assert not orch._immediate_requested(store.get_task("t1"))
