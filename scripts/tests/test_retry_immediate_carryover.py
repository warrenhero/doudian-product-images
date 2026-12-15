from datetime import time as TimeOfDay
from types import SimpleNamespace

from pipeline import state
from pipeline.orchestrator import Orchestrator
from pipeline.select import Selection
from pipeline.store import Store, Task

NOON = 12 * 3600  # 窗口 19:00–08:00 之外


def _build(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    store.init()
    (tmp_path / "vdir").mkdir()
    store.upsert_task(Task("t1", "p1", str(tmp_path / "p1"), state.VERIFYING, 1, "fp", NOON))
    cfg = SimpleNamespace(run_window=(TimeOfDay(19, 0), TimeOfDay(8, 0)),
                          staging_root=tmp_path / "staging")
    deps = SimpleNamespace(send_text_fn=lambda text: "ok")
    return Orchestrator(cfg, store, deps, rules_fp="x", clock=lambda: NOON), store


def _fail_verify(orch, store, tmp_path):
    issues = [{"file": "a.png", "reason": "构图"}]
    orch._failed_round(store.get_task("t1"), Selection("a.png", []), tmp_path / "vdir",
                       [], issues, NOON)


def test_immediate_request_survives_verify_retry(tmp_path):
    """窗口外「立即处理」的款验收未过转 retrying 后，仍要在窗口外继续重跑。"""
    orch, store = _build(tmp_path)
    store.append_event("t1", "run_now", '{"version": 1}', NOON)
    orch._current_immediate = True  # _process 开头记录：本次运行由立即处理触发
    orch._event("t1", "run_now_consumed", NOON, {"version": 1})  # _process 开头消费

    _fail_verify(orch, store, tmp_path)

    assert store.get_task("t1").status == state.RETRYING
    picked = []
    orch._process = lambda tid, now: picked.append(tid)
    assert orch.run_cycle(NOON + 60) == "t1"
    assert picked == ["t1"]


def test_non_immediate_retry_still_waits_for_window(tmp_path):
    """窗口内自动处理的款，重试仍受运行窗口约束。"""
    orch, store = _build(tmp_path)
    orch._current_immediate = False

    _fail_verify(orch, store, tmp_path)

    assert store.get_task("t1").status == state.RETRYING
    orch._process = lambda tid, now: None
    assert orch.run_cycle(NOON + 60) == ""
