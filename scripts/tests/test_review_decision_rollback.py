from types import SimpleNamespace

from pipeline import state
from pipeline.callbacks import CardAction
from pipeline.orchestrator import Orchestrator
from pipeline.store import Store, Task


def _build(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    store.init()
    store.upsert_task(Task("t1", "p1", str(tmp_path / "p1"), state.AWAITING_REVIEW,
                           1, "fp", 0.0, review_round=1))
    cfg = SimpleNamespace(staging_root=tmp_path / "staging", input_dir="",
                          variants=("iron",),
                          review=SimpleNamespace(auto_archive=False, enabled=False),
                          console=SimpleNamespace(enabled=False))
    deps = SimpleNamespace(archive_finals_fn=None, upload_fn=lambda p: "k",
                           notify_fn=lambda card: "m", send_text_fn=lambda text: "ok")
    return Orchestrator(cfg, store, deps, rules_fp="x", clock=lambda: 1000.0), store


def test_empty_review_form_rolls_back_decision(tmp_path):
    """看板提交空表单时动作未生效，占位决策必须撤销，否则这一款从待审核列表永久消失。"""
    orch, store = _build(tmp_path)
    action = CardAction("t1", 1, "approve_selected", "dash", 1.0, {"selections": {}}, 1)

    result = orch.handle_card_action(action)

    assert result == "accepted"
    assert store.get_decision("t1", 1, review_round=1) is None
    assert store.get_task("t1").status == state.AWAITING_REVIEW


def test_failed_handler_on_archived_task_rolls_back_decision(tmp_path):
    """已自动归档（复核中）的款提交失败时同样要撤销占位，否则看板里永久消失。"""
    orch, store = _build(tmp_path)
    store.upsert_task(Task("t1", "p1", str(tmp_path / "p1"), state.ARCHIVED,
                           1, "fp", 0.0, review_round=1))
    # 没有选图记录：reject_items 处理必然失败
    action = CardAction("t1", 1, "reject_items", "dash", 1.0,
                        {"rejections": {"detail:1": "不合格"}}, 1)

    orch.handle_card_action(action)

    assert store.get_decision("t1", 1, review_round=1) is None
    assert store.get_task("t1").status == state.ARCHIVED
