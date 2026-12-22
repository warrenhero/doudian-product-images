"""飞书待处理卡片：格式、按钮探测与发送失败时的状态处理。"""

import json
from types import SimpleNamespace

from pipeline import state
from pipeline.callbacks import mark_available
from pipeline.feishu import build_blocked_card
from pipeline.orchestrator import Orchestrator
from pipeline.select import Selection
from pipeline.store import Store, Task


def test_blocked_card_includes_count_and_console_link():
    card = build_blocked_card(
        "wt1", 1, ["a.jpg：颜色偏暗", "b.jpg：背景不纯"], "t1",
        review_round=2, console_url="https://x/", callbacks=False)

    assert card["header"]["title"]["content"] == "商品图待处理 · wt1 · 0.1.0"
    content = card["elements"][0]["text"]["content"]
    assert "共 2 张" in content
    assert "· a.jpg：颜色偏暗" in content and "· b.jpg：背景不纯" in content
    assert "[统一控制台：继续重跑 / 人工接手 / 暂不处理](https://x/)" in content
    assert all(element["tag"] != "action" for element in card["elements"])


def test_blocked_card_actions_only_when_callbacks_enabled():
    card = build_blocked_card("wt1", 1, ["a.jpg：颜色偏暗"], "t1",
                              review_round=2, console_url="https://x/",
                              callbacks=True)
    actions = next(element for element in card["elements"]
                   if element["tag"] == "action")["actions"]

    assert [action["text"]["content"] for action in actions] == [
        "继续重跑", "人工接手", "暂不处理"]
    assert [action["value"]["action"] for action in actions] == [
        "retry", "manual", "skip"]


def _orch(tmp_path, notify_fn):
    store = Store(tmp_path / "db.sqlite")
    store.init()
    (tmp_path / "staging").mkdir(exist_ok=True)
    cfg = SimpleNamespace(
        staging_root=tmp_path / "staging",
        input_dir="",
        variants=("iron",),
        console=SimpleNamespace(enabled=False),
        review=SimpleNamespace(auto_archive=False, enabled=False),
        feishu=SimpleNamespace(callbacks=True),
    )
    deps = SimpleNamespace(notify_fn=notify_fn,
                           send_text_fn=lambda text: "ok")
    orch = Orchestrator(cfg, store, deps, rules_fp="x", send_retry_delay=0,
                        clock=lambda: 1000.0)
    store.upsert_task(Task("t1", "wt1", str(tmp_path / "p1"),
                           state.VERIFYING, 1, "fp", 0.0))
    for _ in range(2):  # 前两轮重试已用尽
        store.append_event("t1", "retry", json.dumps({
            "version": 1, "round": 1, "failures": [], "issues": []}), 1.0)
    vdir = tmp_path / "staging" / "p1" / "v1"
    vdir.mkdir(parents=True)
    return orch, store, vdir


def test_failed_round_attaches_buttons_when_callback_probe_ready(tmp_path):
    cards: list[dict] = []
    orch, store, vdir = _orch(tmp_path, lambda card: cards.append(card) or "m")
    mark_available(orch.cfg.staging_root, True)

    orch._failed_round(store.get_task("t1"),
                       Selection("main.jpg", ["d.jpg"], category="shirt"),
                       vdir, [], [{"file": "d.jpg", "reason": "颜色偏暗"}],
                       1000.0)

    assert store.get_task("t1").status == state.AWAITING_REVIEW
    assert len(cards) == 1
    assert any(element["tag"] == "action" for element in cards[0]["elements"])
    assert store.list_events("t1")[-1].kind == "blocked"


def test_failed_round_still_blocks_when_notify_fails(tmp_path):
    """飞书发送失败不能把已跑完三轮的款改成 failed；仍进入待处理并记 notify_failed。"""
    def notify(card):
        raise RuntimeError("飞书超时")

    orch, store, vdir = _orch(tmp_path, notify)

    orch._failed_round(store.get_task("t1"),
                       Selection("main.jpg", ["d.jpg"], category="shirt"),
                       vdir, [], [{"file": "d.jpg", "reason": "颜色偏暗"}],
                       1000.0)

    task = store.get_task("t1")
    events = store.list_events("t1")
    assert task.status == state.AWAITING_REVIEW
    assert [event.kind for event in events[-2:]] == ["notify_failed", "blocked"]
    failed = json.loads(events[-2].payload)
    assert failed["error"] == "RuntimeError: 飞书超时"
    assert failed["round"] == task.review_round
