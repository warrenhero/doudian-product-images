"""成品目录缺失对账与已完成款「重新运行」：删掉成品后刷新不能仍显示已完成。"""

import json
import shutil
import time
from types import SimpleNamespace

import pytest
from PIL import Image

from pipeline import state
from pipeline.console_server import ConsoleServer
from pipeline.orchestrator import NON_RETRYABLE_ERRORS, batch_of, task_id_of
from pipeline.store import Store, Task

PRODUCT = "wt26101392"


def _make(tmp_path, *, finals=True, status=state.ARCHIVED, staging_only=False,
          review_round=1):
    now = time.time() - time.timezone
    watch = tmp_path / "watch"
    product = watch / "2026-12-18" / PRODUCT
    source = product / "01_原始资料"
    source.mkdir(parents=True)
    Image.new("RGB", (64, 64), "white").save(source / "主图原图.jpg")
    if finals:
        target = product / "03_成图" / "主图"
        target.mkdir(parents=True)
        Image.new("RGBA", (64, 64), (255, 255, 255, 255)).save(target / "01_主图.png")
    if status == state.ARCHIVED and not staging_only:
        (product / ".status").write_text("archived", encoding="utf-8")

    staging = tmp_path / "staging"
    staging.mkdir()
    cfg = SimpleNamespace(
        watch_root=watch, watch_layout="dated", input_dir="01_原始资料", settle_seconds=0,
        staging_root=staging,
        console=SimpleNamespace(host="127.0.0.1", token="", token_required=False),
        review=SimpleNamespace(enabled=True, token_hours=72, base_url="",
                               host="127.0.0.1", auto_archive=True, tunnel_enabled=False),
    )
    db = tmp_path / "db.sqlite"
    store = Store(db)
    try:
        store.init()
        tid = task_id_of(product)
        store.upsert_task(Task(tid, PRODUCT, str(product), status, 1, "fp", now - 60,
                               staging_only=staging_only, review_round=review_round))
    finally:
        store.close()
    server = ConsoleServer(cfg, db, deps=None, rules_fp="fp", clock=lambda: now)
    return server, product, tid, db


def _task(db, tid):
    store = Store(db)
    try:
        return store.get_task(tid)
    finally:
        store.close()


def _events(db, tid):
    store = Store(db)
    try:
        return [(e.kind, json.loads(e.payload)) for e in store.list_events(tid)]
    finally:
        store.close()


def test_tasks_read_reconciles_archived_task_whose_finals_were_deleted(tmp_path):
    """删掉 03_成图 后再刷新队列，状态必须从已完成变为失败并带可读原因。"""
    server, product, tid, db = _make(tmp_path)
    shutil.rmtree(product / "03_成图")

    row = next(item for item in server.tasks() if item["task_id"] == tid)

    assert row["status"] == state.FAILED
    assert row["group"] == "failed"
    assert row["retryable"] is True
    assert "03_成图" in row["reason"]
    assert not (product / ".status").exists()
    counts = {group["key"]: group["count"] for group in server.summary()["groups"]}
    assert counts["done"] == 0 and counts["failed"] == 1
    assert server.reviews()["items"] == []


def test_scan_refresh_reconciles_archived_task_whose_finals_were_deleted(tmp_path):
    """控制台刷新按钮走 /api/scan：删掉成品后点刷新同样要完成对账。"""
    server, product, tid, db = _make(tmp_path)
    shutil.rmtree(product / "03_成图")

    result = server.scan_watch()

    assert result["ok"] is True
    assert _task(db, tid).status == state.FAILED


def test_archived_task_with_finals_stays_completed_and_rerunnable(tmp_path):
    server, _product, tid, _db = _make(tmp_path)

    row = next(item for item in server.tasks() if item["task_id"] == tid)

    assert row["status"] == state.ARCHIVED
    assert row["group"] == "done"
    assert row["rerunnable"] is True
    assert [item["task_id"] for item in server.reviews()["items"]] == [tid]


def test_staging_only_archived_without_finals_is_left_alone(tmp_path):
    """历史试跑只留暂存、本来就没有 03_成图，不能误判成成品缺失。"""
    server, _product, tid, _db = _make(tmp_path, finals=False, staging_only=True)

    row = next(item for item in server.tasks() if item["task_id"] == tid)

    assert row["status"] == state.ARCHIVED
    assert row["rerunnable"] is False


def test_missing_finals_reason_is_not_auto_retried(tmp_path):
    """成品被手动删除不是临时异常，不能自动重跑；由用户决定何时重试。"""
    server, product, tid, _db = _make(tmp_path)
    shutil.rmtree(product / "03_成图")
    server.tasks()

    failed = [payload for kind, payload in _events(_db, tid) if kind == "failed"]
    assert failed and failed[-1]["error_type"] == "FinalsMissing"
    assert "FinalsMissing" in NON_RETRYABLE_ERRORS


def test_run_task_now_fresh_reruns_completed_task_with_finals(tmp_path):
    """已完成款「重新运行」：新版本排队，旧成品移入存档，并写入立即执行与全量重做标记。"""
    server, product, tid, db = _make(tmp_path)

    result = server.run_task_now(tid, mode="fresh")

    assert result["ok"] is True
    task = _task(db, tid)
    assert task.status == state.QUEUED
    assert task.version == 2
    events = _events(db, tid)
    kinds = [kind for kind, _payload in events]
    assert "force_enqueued" in kinds
    assert "run_now" in kinds and "fresh_request" in kinds
    assert "resume_request" not in kinds
    force = next(payload for kind, payload in events if kind == "force_enqueued")
    assert force == {"version": 1, "reason": "rerun"}
    for kind in ("run_now", "fresh_request"):
        payload = next(payload for k, payload in events if k == kind)
        assert payload == {"version": 2}
    assert not (product / "03_成图").exists()
    assert not (product / ".status").exists()
    parked = product / "04_存档" / "重新运行" / batch_of(1) / "主图" / "01_主图.png"
    assert parked.is_file()
    row = next(item for item in server.tasks() if item["task_id"] == tid)
    assert row["group"] == "pending" and row["rerunnable"] is False


def test_run_task_now_resume_still_rejects_completed_task_with_finals(tmp_path):
    server, product, tid, db = _make(tmp_path)

    with pytest.raises(ValueError, match="不能立即处理"):
        server.run_task_now(tid, mode="resume")

    assert _task(db, tid).status == state.ARCHIVED
    assert (product / "03_成图" / "主图" / "01_主图.png").is_file()


def test_run_task_now_fresh_rejects_staging_only_archived_task(tmp_path):
    server, _product, tid, db = _make(tmp_path, finals=False, staging_only=True)

    with pytest.raises(ValueError):
        server.run_task_now(tid, mode="fresh")

    assert _task(db, tid).status == state.ARCHIVED


def test_queue_rerun_button_uses_requested_label():
    """已完成款队列行在「目录」左侧显示「重新处理」按钮。"""
    import re
    from pathlib import Path

    js = (Path(__file__).resolve().parents[1] / "pipeline" / "static" /
          "console.js").read_text(encoding="utf-8")
    button = re.search(r'data-rerun="1"[^>]*>([^<]+)</button>', js)
    assert button is not None, "缺少已完成款的重新处理按钮"
    assert button.group(1) == "重新处理"
    assert ">重新运行</button>" not in js
    assert "已请求重新运行" not in js
