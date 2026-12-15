"""控制台按款清理豆包会话：状态汇总、运行中保护、批量清理已结束款。"""

from types import SimpleNamespace

import pytest

from pipeline import doubao_sessions as ds
from pipeline.console_server import ConsoleServer
from pipeline.store import Store, Task


def _make(tmp_path, monkeypatch, statuses: dict[str, str]):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    sessions_root = tmp_path / "doubao_cli" / "agent_mode" / "ws" / "workspace" / ".sessions"
    sessions_root.mkdir(parents=True)
    staging = tmp_path / "staging"
    staging.mkdir()
    cfg = SimpleNamespace(
        watch_root=tmp_path / "watch", input_dir="01_原始资料", settle_seconds=0,
        staging_root=staging, console=SimpleNamespace(host="127.0.0.1", token="",
                                                      token_required=False),
    )
    db = tmp_path / "db.sqlite"
    store = Store(db)
    try:
        store.init()
        for task_id, status in statuses.items():
            store.upsert_task(Task(task_id, task_id, "dir", status, 1, "fp", 0.0))
    finally:
        store.close()
    return ConsoleServer(cfg, db, deps=None), sessions_root, staging


def _session(root, name):
    path = root / name
    path.mkdir()
    (path / "trajectory.jsonl").write_text("x" * 50, encoding="utf-8")


def test_state_reports_count_and_status_label(tmp_path, monkeypatch):
    server, root, staging = _make(tmp_path, monkeypatch, {"t1": "archived"})
    before = ds.snapshot()
    _session(root, "s1")
    ds.record(staging, "t1", "wt26101392", before)

    data = server.doubao_session_state()

    assert data["count"] == 1
    assert data["bytes"] >= 50
    assert data["items"][0]["product"] == "wt26101392"
    assert data["items"][0]["status_label"] == "已完成"
    assert data["items"][0]["active"] is False


def test_delete_refuses_running_task(tmp_path, monkeypatch):
    server, root, staging = _make(tmp_path, monkeypatch, {"t1": "refining"})
    before = ds.snapshot()
    _session(root, "s1")
    ds.record(staging, "t1", "wt", before)

    with pytest.raises(ValueError):
        server.delete_doubao_sessions({"task_id": "t1"})
    assert (root / "s1").exists()


def test_delete_all_skips_active_task(tmp_path, monkeypatch):
    server, root, staging = _make(tmp_path, monkeypatch,
                                  {"t1": "archived", "t2": "refining"})
    before = ds.snapshot()
    _session(root, "done")
    ds.record(staging, "t1", "done-product", before)
    before = ds.snapshot()
    _session(root, "running")
    ds.record(staging, "t2", "running-product", before)

    out = server.delete_doubao_sessions({"all": True})

    assert out["deleted"] == 1
    assert not (root / "done").exists()
    assert (root / "running").exists()
    assert [item["task_id"] for item in out["items"]] == ["t2"]
