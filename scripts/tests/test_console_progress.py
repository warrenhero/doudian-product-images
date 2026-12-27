import json
import threading
import time
import urllib.request
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import quote

from pipeline import state
from pipeline.console_server import ConsoleServer
from pipeline.orchestrator import Orchestrator
from pipeline.progress import write_progress
from pipeline.store import Store, Task


def _make(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    cfg = SimpleNamespace(
        watch_root=tmp_path / "watch",
        input_dir="01_原始资料",
        settle_seconds=0,
        staging_root=staging,
        console=SimpleNamespace(host="127.0.0.1", token="", token_required=False),
    )
    db = tmp_path / "db.sqlite"
    store = Store(db)
    try:
        store.init()
    finally:
        store.close()
    return ConsoleServer(cfg, db, deps=None), staging, db


def _set_status(db, status: str) -> None:
    product = db.parent / "dir"
    (product / "01_原始资料").mkdir(parents=True, exist_ok=True)
    store = Store(db)
    try:
        store.upsert_task(Task("t1", "A2311", str(product), status, 1, "fp", 0.0))
    finally:
        store.close()


def test_returns_progress_for_running_task(tmp_path):
    server, staging, db = _make(tmp_path)
    _set_status(db, "refining")
    write_progress(staging, {"task_id": "t1", "product": "A2311", "stage": "refining",
                             "done": 2, "total": 5})
    running = server.summary()["running_progress"]
    assert running["product"] == "A2311"
    assert running["stage_label"] == "生成中"


def test_ignores_stale_progress_when_task_not_running(tmp_path):
    server, staging, db = _make(tmp_path)
    _set_status(db, "archived")
    write_progress(staging, {"task_id": "t1", "product": "A2311"})
    assert server.summary()["running_progress"] is None


def test_run_now_appends_event_for_queued_task(tmp_path):
    server, staging, db = _make(tmp_path)
    _set_status(db, "queued")
    assert server.run_task_now("t1")["ok"] is True
    store = Store(db)
    try:
        kinds = [e.kind for e in store.list_events("t1")]
    finally:
        store.close()
    assert "run_now" in kinds
    assert "resume_request" in kinds  # 默认继续处理：保留已生成的图


def test_run_now_clears_paused_queue_and_summary_reports_resumed(tmp_path):
    server, staging, db = _make(tmp_path)
    _set_status(db, "queued")
    store = Store(db)
    try:
        store.append_event("__queue__", "paused", "{}", 1.0)
    finally:
        store.close()
    assert server.summary()["queue_paused"] is True

    assert server.run_task_now("t1")["ok"] is True

    assert server.summary()["queue_paused"] is False


def test_run_now_fresh_requests_full_regeneration(tmp_path):
    server, staging, db = _make(tmp_path)
    _set_status(db, "queued")
    server.run_task_now("t1", mode="fresh")
    store = Store(db)
    try:
        kinds = [e.kind for e in store.list_events("t1")]
    finally:
        store.close()
    assert "fresh_request" in kinds
    assert "resume_request" not in kinds


def test_run_now_rejects_unknown_mode(tmp_path):
    server, staging, db = _make(tmp_path)
    _set_status(db, "queued")
    try:
        server.run_task_now("t1", mode="whatever")
    except ValueError as exc:
        assert "未知处理方式" in str(exc)
    else:
        raise AssertionError("应当拒绝未知处理方式")


def test_run_now_rejects_running_task(tmp_path):
    server, staging, db = _make(tmp_path)
    _set_status(db, "refining")
    try:
        server.run_task_now("t1")
    except ValueError as exc:
        assert "不能立即处理" in str(exc)
    else:
        raise AssertionError("应当拒绝运行中的任务")


def test_retry_requeues_and_marks_immediate_execution(tmp_path):
    """控制台点重试应重新排队并立即触发执行，而不是只排队等自动窗口。"""
    server, staging, db = _make(tmp_path)
    _set_status(db, "failed")
    res = server.retry("t1")
    assert res["ok"] is True
    store = Store(db)
    try:
        kinds = [e.kind for e in store.list_events("t1")]
    finally:
        store.close()
    assert "requeued" in kinds
    assert "run_now" in kinds
    assert "resume_request" in kinds


def test_retry_marks_resume_before_worker_can_pick_task(tmp_path, monkeypatch):
    """重试的续跑标记必须在状态变 queued 前写好，避免执行器抢先取走导致全量重跑。"""
    server, staging, db = _make(tmp_path)
    server.deps = SimpleNamespace(send_text_fn=lambda text: "ok")
    _set_status(db, "failed")
    seen = {}
    original_move = Orchestrator._move

    def racing_move(self, tid, nxt, now, **kwargs):
        if nxt == state.QUEUED:
            seen["kinds"] = [e.kind for e in self.store.list_events(tid)]
        original_move(self, tid, nxt, now, **kwargs)
        if nxt == state.QUEUED and not seen.get("picked"):
            seen["picked"] = True
            # 模拟后台执行器：状态一变成 queued 就立即取走开始处理
            other = Store(db)
            try:
                task = other.get_task(tid)
                other.upsert_task(replace(task, status=state.REFINING))
            finally:
                other.close()

    monkeypatch.setattr(Orchestrator, "_move", racing_move)
    res = server.retry("t1")
    assert res["ok"] is True
    assert {"requeued", "run_now", "resume_request"} <= set(seen["kinds"])


def test_start_task_marks_resume_before_queued(tmp_path, monkeypatch):
    """立即处理 failed 款时同样先写标记再切状态，不给执行器留下无标记的排队窗口。"""
    from pipeline.orchestrator import Orchestrator as Orch

    server, staging, db = _make(tmp_path)
    _set_status(db, "failed")
    store = Store(db)
    try:
        cfg = SimpleNamespace(staging_root=staging)
        orch = Orch(cfg, store, None, rules_fp="x", clock=lambda: 10.0)
        seen = {}
        original_move = Orch._move

        def spy_move(self, tid, nxt, now, **kwargs):
            if nxt == state.QUEUED:
                seen["kinds"] = [e.kind for e in self.store.list_events(tid)]
            return original_move(self, tid, nxt, now, **kwargs)

        monkeypatch.setattr(Orch, "_move", spy_move)
        orch.start_task("t1", 10.0)
        assert "run_now" in seen["kinds"]
        assert "resume_request" in seen["kinds"]
    finally:
        store.close()


def test_run_now_route_decodes_chinese_task_id(tmp_path):
    """款名带中文时前端会做 URL 编码，接口必须解码后再查任务。"""
    server, staging, db = _make(tmp_path)
    task_id = "商品素材库_wt26101392"
    product = db.parent / "dir"
    (product / "01_原始资料").mkdir(parents=True, exist_ok=True)
    store = Store(db)
    try:
        store.upsert_task(Task(task_id, "wt26101392", str(product), "queued", 1, "fp", 0.0))
    finally:
        store.close()

    server = ConsoleServer(server.cfg, db, deps=None, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    deadline = time.monotonic() + 10
    while server.httpd is None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.httpd is not None, "控制台没有起来"

    try:
        url = (f"http://127.0.0.1:{server.httpd.server_port}"
               f"/api/tasks/{quote(task_id)}/run-now")
        request = urllib.request.Request(
            url, data=b'{"mode":"resume"}', method="POST",
            headers={"Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=10) as resp:
            assert json.loads(resp.read().decode("utf-8"))["ok"] is True
    finally:
        server.httpd.shutdown()
        server.httpd.server_close()

    store = Store(db)
    try:
        assert any(e.kind == "resume_request" for e in store.list_events(task_id))
    finally:
        store.close()


def test_paused_queue_banner_and_top_status_share_paused_state():
    """队列暂停时队列页要直接显示暂停横幅和恢复按钮，执行器状态轮询不能覆盖成「运行中」。"""
    root = __import__("pathlib").Path(__file__).resolve().parents[1] / "pipeline"
    html = (root / "console_ui.html").read_text(encoding="utf-8")
    js = (root / "static" / "console.js").read_text(encoding="utf-8")
    css = (root / "static" / "console.css").read_text(encoding="utf-8")

    assert 'id="queue-paused"' in html and 'id="queue-resume"' in html
    assert 'id="queue-paused-text"' in html
    assert ".queue-paused" in css
    assert "renderTopService(s, !!state.queuePaused)" in js
    assert "renderTopService(svc, paused)" in js
    assert "async function resumeQueue()" in js
    assert 'resumeQueue);' in js and '/api/service/resume-queue' in js
