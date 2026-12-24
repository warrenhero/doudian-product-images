import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from pipeline import staging, state, verify
from pipeline.callbacks import CardAction
from pipeline.console_server import ConsoleServer
from pipeline.orchestrator import Orchestrator, batch_of
from pipeline.review_dashboard import build_manifest
from pipeline.select import Selection
from pipeline.store import Store, Task


def _img(path: Path, color=(240, 240, 240), *, alpha=False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = "RGBA" if alpha else "RGB"
    fill = (*color, 255) if alpha else color
    Image.new(mode, (800, 800), fill).save(path)
    return path


def _selection() -> Selection:
    return Selection("主图原图.png", ["细节原图.png"], category="shirt", material="cotton")


def _build(tmp_path: Path, *, auto_archive: bool = True, review_enabled: bool = False,
           review_base_url: str = ""):
    product = tmp_path / "20261209" / "p1"
    product.mkdir(parents=True)
    _img(product / "主图原图.png", alpha=True)
    _img(product / "细节原图.png")

    vdir = tmp_path / "staging" / "20261209" / "p1" / "v1"
    refined = vdir / "refined"
    layout = vdir / "layout"
    refined.mkdir(parents=True)
    layout.mkdir(parents=True)
    _img(refined / "主图-成品图.png", alpha=True)
    _img(refined / "main3x4" / "主图-成品图.png", alpha=True)
    _img(refined / "白底图-成品图.png")
    _img(refined / "规格图-成品图.jpg")
    _img(refined / "细节图-1-成品图.jpg")
    _img(layout / "细节图-1-成品图.jpg")
    _img(vdir / "detail3x4" / "细节图-1-成品图.jpg")
    _img(vdir / "uncropped" / "主图原图.png")
    _img(vdir / "uncropped" / "细节原图.png")

    store = Store(tmp_path / "db.sqlite")
    store.init()
    store.upsert_task(Task("t1", product.name, str(product), state.VERIFYING, 1, "fp", 0.0))

    cfg = SimpleNamespace(
        staging_root=tmp_path / "staging",
        input_dir="",
        variants=("iron",),
        review=SimpleNamespace(auto_archive=auto_archive, enabled=review_enabled,
                               base_url=review_base_url, token_hours=72,
                               host="127.0.0.1", tunnel_enabled=False),
        console=SimpleNamespace(enabled=False),
    )
    cards: list[dict] = []
    texts: list[str] = []

    def archive_finals(staging_dir, product_dir, backup_dir, selection, selected):
        return staging.archive_finals(staging_dir, product_dir, backup_dir,
                                      selection, selected, cfg.variants)

    deps = SimpleNamespace(
        archive_finals_fn=archive_finals,
        notify_fn=lambda card: cards.append(card) or "msg_1",
        send_text_fn=lambda text: texts.append(text) or "ok",
        cards=cards,
    )
    orch = Orchestrator(cfg, store, deps, rules_fp="x", clock=lambda: 1000.0)
    return orch, store, product, vdir, texts


def test_review_auto_archives_before_card(tmp_path):
    orch, store, product, vdir, texts = _build(tmp_path)
    selection = _selection()
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": selection.__dict__}), 1.0)

    orch._review(store.get_task("t1"), selection, [], vdir, 1000.0)

    task = store.get_task("t1")
    assert task.status == state.ARCHIVED
    assert (product / ".status").read_text(encoding="utf-8") == "archived"
    assert (product / "03_成图" / "主图" / "01_主图.png").is_file()
    assert (product / "03_成图" / "主图3x4" / "01_主图.png").is_file()
    assert (product / "03_成图" / "细节图" / "01_细节图.jpg").is_file()
    report = json.loads((vdir / "report.json").read_text(encoding="utf-8"))
    assert report["status"] == "archived"
    kinds = [e.kind for e in store.list_events("t1")]
    assert "auto_archived" in kinds
    assert len(orch.deps.cards) == 1
    assert orch.deps.cards[0]["header"]["title"]["content"] == \
        "商品图已归档 · 请复核 · p1 · 0.1.0"
    body = orch.deps.cards[0]["elements"][0]["text"]["content"]
    assert "请复核" in body and "已自动归档到 03_成图" in body
    assert not texts


def test_auto_archive_failure_keeps_review(tmp_path):
    orch, store, product, vdir, texts = _build(tmp_path)
    orch.deps.archive_finals_fn = lambda *args, **kwargs: None
    selection = _selection()
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": selection.__dict__}), 1.0)

    orch._review(store.get_task("t1"), selection, [], vdir, 1000.0)

    assert store.get_task("t1").status == state.AWAITING_REVIEW
    assert not (product / ".status").exists()
    kinds = [e.kind for e in store.list_events("t1")]
    assert "auto_archive_failed" in kinds
    assert len(orch.deps.cards) == 1
    assert orch.deps.cards[0]["header"]["title"]["content"] == "商品图待审 · p1 · 0.1.0"
    body = orch.deps.cards[0]["elements"][0]["text"]["content"]
    assert "已完成，请审核" in body
    assert "已自动归档" not in body
    assert not texts


def test_review_notice_is_card_with_link(tmp_path):
    """审核通知发一张卡片：款名 + 状态 + 内网审核链接，不带图、不带按钮。"""
    orch, store, product, vdir, texts = _build(
        tmp_path, review_enabled=True, review_base_url="http://192.168.1.9:8765")
    selection = _selection()
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": selection.__dict__}), 1.0)

    orch._review(store.get_task("t1"), selection, [], vdir, 1000.0)

    assert len(orch.deps.cards) == 1
    card = orch.deps.cards[0]
    body = card["elements"][0]["text"]["content"]
    assert "p1" in card["header"]["title"]["content"]
    assert "http://192.168.1.9:8765/r/" in body
    assert all(element["tag"] != "action" for element in card["elements"])
    assert not texts
    assert not [e for e in store.list_events("t1") if e.kind == "notify_failed"]


def test_review_notify_failure_still_moves_to_review(tmp_path):
    """送审卡片发送失败不能把已完成的款置为 failed，仍进入待审核并记 notify_failed。"""
    orch, store, product, vdir, _texts = _build(tmp_path, auto_archive=False)

    def notify(card):
        raise RuntimeError("飞书卡片发送失败: 验证错误")

    orch.deps.notify_fn = notify
    selection = _selection()
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": selection.__dict__}), 1.0)

    orch._review(store.get_task("t1"), selection, [], vdir, 1000.0)

    assert store.get_task("t1").status == state.AWAITING_REVIEW
    events = store.list_events("t1")
    kinds = [e.kind for e in events]
    assert "notify_failed" in kinds
    assert kinds[-1] == "reviewed"
    assert json.loads(events[-1].payload)["message_id"] == ""


def test_review_notice_warns_when_size_chart_uncertain(tmp_path):
    """尺码表识别存疑时才在通知里补一行提示，正常「已生成」不带。"""
    orch, store, product, vdir, texts = _build(tmp_path)
    size_dir = vdir / "size"
    size_dir.mkdir()
    (size_dir / "尺码表数据.json").write_text(json.dumps(
        {"confidence": 0.5, "warnings": ["列数对不上"]}), encoding="utf-8")
    selection = _selection()
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": selection.__dict__}), 1.0)

    orch._review(store.get_task("t1"), selection, [], vdir, 1000.0,
                 size_outputs=[size_dir / "尺码图_方图.jpg"])

    body = orch.deps.cards[0]["elements"][0]["text"]["content"]
    assert "尺码表：" in body and "列数对不上" in body


def test_reject_items_moves_archived_finals_and_requeues(tmp_path):
    orch, store, product, vdir, _cards = _build(tmp_path)
    selection = _selection()
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": selection.__dict__}), 1.0)
    orch._review(store.get_task("t1"), selection, [], vdir, 1000.0)
    assert store.get_task("t1").status == state.ARCHIVED

    action = CardAction("t1", 1, "reject_items", "tester", 2000.0,
                        {"rejections": {"detail:1": "褶皱没熨平"}}, 1)
    orch._on_reject_items(action)

    task = store.get_task("t1")
    assert task.status == state.QUEUED
    dropped = (product / "04_存档" / "不合格" / f"{batch_of(1)}-r1"
               / "细节图" / "01_细节图.jpg")
    assert dropped.is_file()
    assert not (product / "03_成图" / "细节图" / "01_细节图.jpg").exists()
    # 未标不合格的主图成品原地保留
    assert (product / "03_成图" / "主图" / "01_主图.png").is_file()


def test_start_task_supports_open_statuses(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    store.init()
    cfg = SimpleNamespace(staging_root=tmp_path / "staging")
    orch = Orchestrator(cfg, store, deps=None, rules_fp="x", clock=lambda: 10.0)

    product = tmp_path / "20261209" / "p2"
    product.mkdir(parents=True)
    store.upsert_task(Task("failed", "p2", str(product), state.FAILED, 1, "fp", 0.0))
    orch.start_task("failed", 10.0)
    assert store.get_task("failed").status == state.QUEUED
    kinds = [e.kind for e in store.list_events("failed")]
    assert "run_now" in kinds and "resume_request" in kinds

    history = tmp_path / "20261209" / "p3"
    history.mkdir(parents=True)
    store.upsert_task(Task("history", "p3", str(history), state.HISTORY, 0, "fp", 0.0,
                           staging_only=True))
    orch.start_task("history", 11.0)
    task = store.get_task("history")
    assert task.status == state.QUEUED and not task.staging_only
    assert "force_enqueued" in [e.kind for e in store.list_events("history")]

    done = tmp_path / "20261209" / "p4"
    _img(done / "03_成图" / "主图" / "01_主图.png", alpha=True)
    store.upsert_task(Task("done", "p4", str(done), state.ARCHIVED, 1, "fp", 0.0))
    with pytest.raises(ValueError):
        orch.start_task("done", 12.0)


def test_archived_manifest_stays_reviewable_until_decision(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    store.init()
    product = tmp_path / "20261209" / "p5"
    product.mkdir(parents=True)
    store.upsert_task(Task("t5", "p5", str(product), state.ARCHIVED, 1, "fp", 0.0,
                           review_round=1))
    selection = _selection()
    store.append_event("t5", "selected", json.dumps(
        {"version": 1, "selection": selection.__dict__}), 1.0)
    cfg = SimpleNamespace(staging_root=tmp_path / "staging", input_dir="",
                          variants=("iron",))
    payload = {"token": "tok", "round": 1}

    data = build_manifest(cfg, store, store.get_task("t5"), payload)
    assert data["auto_archived"] is True
    assert data["can_submit"] is True

    store.put_decision("t5", 1, "approve_selected", "tester", 2.0, review_round=1)
    data = build_manifest(cfg, store, store.get_task("t5"), payload)
    assert data["can_submit"] is False
    store.close()


def test_run_all_unfinished_queues_open_tasks(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    store.init()
    now = 100.0
    for tid, status in (("queued", state.QUEUED), ("failed", state.FAILED),
                        ("manual", state.MANUAL_REQUIRED)):
        product = tmp_path / "20261209" / tid
        product.mkdir(parents=True)
        store.upsert_task(Task(tid, tid, str(product), status, 1, "fp", 0.0))
    with_finals = tmp_path / "20261209" / "done"
    _img(with_finals / "03_成图" / "主图" / "01_主图.png", alpha=True)
    store.upsert_task(Task("done", "done", str(with_finals), state.ARCHIVED, 1, "fp", 0.0))

    server = object.__new__(ConsoleServer)
    server.cfg = SimpleNamespace(staging_root=tmp_path / "staging")
    server.deps = None
    server.rules_fp = "x"
    server.clock = lambda: now
    server.service = None
    server.db_path = tmp_path / "db.sqlite"
    server._db_lock = __import__("threading").Lock()
    server._db_ready = True

    out = server.run_all_unfinished()

    assert out["count"] == 3
    for tid in ("queued", "failed", "manual"):
        assert store.get_task(tid).status == state.QUEUED
        assert any(e.kind == "run_now" for e in store.list_events(tid))
    assert store.get_task("done").status == state.ARCHIVED
    store.close()


def test_review_card_summarizes_failed_verdict_pair(tmp_path):
    """verdicts 是 (文件名, Verdict) 列表，summarize 不能对 tuple 取 .passed。"""
    orch, store, product, vdir, _texts = _build(tmp_path)
    selection = _selection()
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": selection.__dict__}), 1.0)
    verdict = verify.Verdict(False, [
        verify.MetricResult("exposure", 19.5, False, "均值 19.5")], ["exposure"], [])
    orch._review(store.get_task("t1"), selection, [("主图.png", verdict)], vdir, 1000.0)

    kinds = [e.kind for e in store.list_events("t1")]
    assert "notify_failed" not in kinds
    assert len(orch.deps.cards) == 1
    body = orch.deps.cards[0]["elements"][0]["text"]["content"]
    assert "第1张未通过：整体亮度" in body
