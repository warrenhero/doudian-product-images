"""失效款：款文件夹被手动删除后，重试不得重建目录，可一键清除失效记录。"""

import time
from types import SimpleNamespace

import pytest

from pipeline import state
from pipeline.console_server import ConsoleServer
from pipeline.orchestrator import Orchestrator, task_id_of
from pipeline.store import Store, Task


def _make(tmp_path):
    watch = tmp_path / "watch"
    watch.mkdir()
    staging = tmp_path / "staging"
    staging.mkdir()
    cfg = SimpleNamespace(
        watch_root=watch, watch_layout="flat", input_dir="01_原始资料", settle_seconds=0,
        staging_root=staging, run_window=None,
        console=SimpleNamespace(host="127.0.0.1", token="", token_required=False),
        review=SimpleNamespace(enabled=True, token_hours=72, base_url="",
                               host="127.0.0.1", auto_archive=True, tunnel_enabled=False),
    )
    db = tmp_path / "db.sqlite"
    store = Store(db)
    try:
        store.init()
    finally:
        store.close()
    server = ConsoleServer(cfg, db, deps=None, rules_fp="fp",
                           clock=lambda: time.time() - time.timezone)
    return server, cfg, db, watch


def _add_product(watch, name, *, status=state.FAILED, with_source=True):
    product = watch / name
    product.mkdir(parents=True, exist_ok=True)
    if with_source:
        (product / "01_原始资料").mkdir(parents=True, exist_ok=True)
    return product, task_id_of(product)


def _add_task(db, product, tid, status=state.FAILED):
    now = time.time() - time.timezone
    store = Store(db)
    try:
        store.upsert_task(Task(tid, product.name, str(product), status, 2, "fp",
                               now - 60))
    finally:
        store.close()


def _get(db, tid):
    store = Store(db)
    try:
        return store.get_task(tid)
    finally:
        store.close()


def test_failed_task_without_source_is_marked_invalid(tmp_path):
    server, _cfg, db, watch = _make(tmp_path)
    product, tid = _add_product(watch, "拿破仑立领皮衣", with_source=False)
    _add_task(db, product, tid)

    row = next(item for item in server.tasks() if item["task_id"] == tid)

    assert row["invalid"] is True
    assert row["retryable"] is True
    assert server.summary()["invalid_count"] == 1


def test_retry_and_run_now_reject_invalid_task_without_creating_dirs(tmp_path):
    server, _cfg, db, watch = _make(tmp_path)
    product, tid = _add_product(watch, "gown", with_source=False)
    _add_task(db, product, tid)

    with pytest.raises(ValueError, match="清除失效款"):
        server.retry(tid)
    with pytest.raises(ValueError, match="清除失效款"):
        server.run_task_now(tid, mode="resume")

    assert _get(db, tid).status == state.FAILED
    assert sorted(p.name for p in product.iterdir()) == []


def test_clear_invalid_removes_record_only_and_keeps_valid_tasks(tmp_path):
    server, _cfg, db, watch = _make(tmp_path)
    gone, gone_tid = _add_product(watch, "deleted")
    _add_task(db, gone, gone_tid)
    # 款目录整个被手动删除
    import shutil
    shutil.rmtree(gone)
    broken, broken_tid = _add_product(watch, "broken", with_source=False)
    _add_task(db, broken, broken_tid)
    good, good_tid = _add_product(watch, "good")
    _add_task(db, good, good_tid)

    result = server.clear_invalid_tasks()

    assert result["count"] == 2
    assert sorted(result["cleared"]) == sorted([gone_tid, broken_tid])
    assert _get(db, gone_tid) is None
    assert _get(db, broken_tid) is None
    assert _get(db, good_tid) is not None
    assert not gone.exists()
    assert broken.is_dir() and list(broken.iterdir()) == []
    assert server.summary()["invalid_count"] == 0


def test_clear_invalid_refuses_valid_task(tmp_path):
    server, _cfg, db, watch = _make(tmp_path)
    product, tid = _add_product(watch, "good")
    _add_task(db, product, tid)

    with pytest.raises(ValueError, match="不能按失效款清除"):
        server.clear_invalid_tasks(tid)

    assert _get(db, tid) is not None


def test_clear_invalid_single_task(tmp_path):
    server, _cfg, db, watch = _make(tmp_path)
    a, a_tid = _add_product(watch, "a", with_source=False)
    b, b_tid = _add_product(watch, "b", with_source=False)
    _add_task(db, a, a_tid)
    _add_task(db, b, b_tid)

    result = server.clear_invalid_tasks(a_tid)

    assert result["cleared"] == [a_tid]
    assert _get(db, a_tid) is None
    assert _get(db, b_tid) is not None


def test_process_refuses_missing_dir_without_rebuilding_it(tmp_path):
    _server, cfg, db, watch = _make(tmp_path)
    product = watch / "gone"
    tid = task_id_of(product)
    _add_task(db, product, tid)
    store = Store(db)
    try:
        orch = Orchestrator(cfg, store, deps=None, rules_fp="fp")
        with pytest.raises(FileNotFoundError, match="款目录已不存在"):
            orch._process(tid, 1.0)
    finally:
        store.close()
    assert not product.exists()


def test_process_refuses_missing_source_without_rebuilding_layout(tmp_path):
    _server, cfg, db, watch = _make(tmp_path)
    product, tid = _add_product(watch, "empty", with_source=False)
    _add_task(db, product, tid)
    store = Store(db)
    try:
        orch = Orchestrator(cfg, store, deps=None, rules_fp="fp")
        with pytest.raises(FileNotFoundError, match="原始资料目录不存在"):
            orch._process(tid, 1.0)
    finally:
        store.close()
    assert list(product.iterdir()) == []


def test_queue_ui_disables_actions_for_invalid_rows():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "pipeline"
    js = (root / "static" / "console.js").read_text(encoding="utf-8")
    html = (root / "console_ui.html").read_text(encoding="utf-8")

    assert 'id="clear-invalid"' in html
    assert "/api/tasks/clear-invalid" in js
    assert "invalidAttr" in js
    assert "清除失效款" in js
