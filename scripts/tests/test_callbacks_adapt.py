"""卡片回调自动适配：lark-cli 的扁平事件能认，订阅缺失时自动降级。"""

import contextlib
import json
import threading
from types import SimpleNamespace

from pipeline.callbacks import (CallbacksNotSubscribed, CardAction, available,
                                mark_available, parse_action)
from pipeline.orchestrator import Orchestrator
from pipeline.store import Store
from run import Service


def test_flat_lark_cli_event_is_parsed():
    """lark-cli event consume 输出的是扁平字段，action_value 是 JSON 字符串。"""
    event = {
        "action_value": json.dumps({"task_id": "t1", "version": 2,
                                    "action": "approve", "round": 3}),
        "form_value": "",
        "operator_id": "ou_123",
        "timestamp": "1765000000000",
        "token": "c-xxx",
        "type": "card_action_trigger",
    }

    action = parse_action(event)

    assert action == CardAction("t1", 2, "approve", "ou_123", 1765000000.0, None, 3)


def test_nested_feishu_event_still_parses():
    """飞书原始事件形状（event.action.value 嵌套）不能因为加了扁平支持就坏掉。"""
    event = {"event": {
        "action": {"value": {"task_id": "t1", "version": 1,
                             "action": "reject", "round": 2}},
        "operator": {"operator_id": {"open_id": "ou_9"}},
        "event_time": "1765000000000",
    }}

    action = parse_action(event)

    assert action == CardAction("t1", 1, "reject_open", "ou_9", 1765000000.0, None, 2)


def test_flat_reject_with_form_is_a_decision():
    """带表单的 reject 是提交，不是「只打开表单」。"""
    event = {
        "action_value": json.dumps({"task_id": "t1", "version": 1,
                                    "action": "reject", "round": 2}),
        "form_value": json.dumps({"items": {"a.png": "构图"}}),
        "operator_id": "ou_9",
        "timestamp": "1765000000000",
    }

    action = parse_action(event)

    assert action.action == "reject"
    assert action.form_value == {"items": {"a.png": "构图"}}


def test_non_card_event_is_ignored():
    """普通消息/坏 JSON/缺 task_id 都不要当成卡片点击。"""
    assert parse_action({"chat_id": "oc_1"}) is None
    assert parse_action({"action_value": "not json"}) is None
    assert parse_action({"action_value": json.dumps({"task_id": ""})}) is None
    assert parse_action(None) is None  # type: ignore[arg-type]


def test_callback_flag_roundtrip(tmp_path):
    """探测结果用文件记录：启动时清掉，收到 ready 标记再写回。"""
    assert available(tmp_path) is False

    mark_available(tmp_path, True)
    assert available(tmp_path) is True

    mark_available(tmp_path, False)
    assert available(tmp_path) is False
    assert available(tmp_path) is False  # 重复清除不报错


def _orch(tmp_path, callbacks: bool) -> Orchestrator:
    store = Store(tmp_path / "db.sqlite")
    store.init()
    cfg = SimpleNamespace(
        staging_root=tmp_path / "staging", input_dir="", variants=("iron",),
        feishu=SimpleNamespace(callbacks=callbacks),
        review=SimpleNamespace(auto_archive=False, enabled=False),
        console=SimpleNamespace(enabled=False),
    )
    deps = SimpleNamespace(archive_finals_fn=None, upload_fn=lambda p: "k",
                           notify_fn=lambda card: "m", send_text_fn=lambda text: "ok")
    return Orchestrator(cfg, store, deps, rules_fp="x", clock=lambda: 1000.0)


def test_cards_only_carry_buttons_when_callback_probe_succeeded(tmp_path):
    """探测没成功（或还没跑）时卡片不带按钮，免得按钮点了没反应。"""
    orch = _orch(tmp_path, callbacks=True)
    assert orch._feishu_callbacks() is False

    mark_available(orch.cfg.staging_root, True)
    assert orch._feishu_callbacks() is True


def test_callbacks_config_off_never_enables_buttons(tmp_path):
    """配置里显式关掉时不探测、也不带按钮。"""
    orch = _orch(tmp_path, callbacks=False)
    mark_available(orch.cfg.staging_root, True)

    assert orch._feishu_callbacks() is False


def test_consume_thread_gives_up_when_not_subscribed(tmp_path):
    """没订阅是一次性配置问题：记一次日志、清掉可用标记、停止重试，别每分钟刷错误。"""
    calls = []

    def fake_consume(*args, **kwargs):
        calls.append(kwargs)
        raise CallbacksNotSubscribed("飞书应用未订阅 card.action.trigger")

    service = Service.__new__(Service)  # 只验证回调线程的降级分支，不启动整套服务
    service.cfg = SimpleNamespace(
        staging_root=tmp_path,
        feishu=SimpleNamespace(chat_id="oc_1", lark_cli="lark-cli", identity="bot"))
    service.stop = threading.Event()
    service.consume_fn = fake_consume
    service.consume_retry_seconds = 0
    service._open = lambda: contextlib.nullcontext(SimpleNamespace())
    mark_available(tmp_path, True)

    service._consume()  # 未订阅时必须直接返回，而不是循环重试

    assert len(calls) == 1
    assert available(tmp_path) is False
