"""豆包会话按款归组与清理：差集归属、只删已记录的会话。"""

from datetime import time as TimeOfDay
from pathlib import Path
from types import SimpleNamespace

from pipeline import doubao_sessions as ds
from pipeline.orchestrator import Orchestrator
from pipeline.store import Store, Task


def _sessions_root(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    root = tmp_path / "doubao_cli" / "agent_mode" / "ws" / "workspace" / ".sessions"
    root.mkdir(parents=True)
    return root


def _session(root: Path, name: str, body: str = "x" * 10) -> None:
    path = root / name
    path.mkdir()
    (path / "trajectory.jsonl").write_text(body, encoding="utf-8")


def test_record_attributes_new_sessions_to_task(tmp_path, monkeypatch):
    root = _sessions_root(tmp_path, monkeypatch)
    _session(root, "old")
    before = ds.snapshot()

    _session(root, "new1")
    _session(root, "new2")
    ids = ds.record(tmp_path / "staging", "t1", "wt26101392", before)

    assert ids == ["new1", "new2"]
    data = ds.load(tmp_path / "staging")
    assert data["t1"]["product"] == "wt26101392"
    assert data["t1"]["ids"] == ["new1", "new2"]


def test_record_merges_across_versions(tmp_path, monkeypatch):
    root = _sessions_root(tmp_path, monkeypatch)
    before = ds.snapshot()
    _session(root, "v1a")
    ds.record(tmp_path / "staging", "t1", "wt", before)

    before = ds.snapshot()
    _session(root, "v2a")
    ds.record(tmp_path / "staging", "t1", "wt", before)

    assert ds.load(tmp_path / "staging")["t1"]["ids"] == ["v1a", "v2a"]


def test_delete_removes_only_tracked_sessions(tmp_path, monkeypatch):
    root = _sessions_root(tmp_path, monkeypatch)
    _session(root, "other")
    before = ds.snapshot()
    _session(root, "mine")
    ds.record(tmp_path / "staging", "t1", "wt", before)

    result = ds.delete(tmp_path / "staging", ["t1"])

    assert result == {"deleted": 1, "missing": 0, "task_ids": ["t1"]}
    assert not (root / "mine").exists()
    assert (root / "other").exists()
    assert "t1" not in ds.load(tmp_path / "staging")


def test_delete_counts_already_removed_ids_as_missing(tmp_path, monkeypatch):
    root = _sessions_root(tmp_path, monkeypatch)
    before = ds.snapshot()
    _session(root, "gone")
    ds.record(tmp_path / "staging", "t1", "wt", before)
    import shutil
    shutil.rmtree(root / "gone")

    assert ds.delete(tmp_path / "staging", ["t1"])["missing"] == 1


def test_summary_reports_count_bytes_and_status(tmp_path, monkeypatch):
    root = _sessions_root(tmp_path, monkeypatch)
    before = ds.snapshot()
    _session(root, "s1", "y" * 100)
    ds.record(tmp_path / "staging", "t1", "wt", before)

    rows = ds.summary(tmp_path / "staging", {"t1": "archived"})

    assert rows[0]["task_id"] == "t1"
    assert rows[0]["product"] == "wt"
    assert rows[0]["status"] == "archived"
    assert rows[0]["count"] == 1
    assert rows[0]["bytes"] >= 100


def test_run_cycle_records_sessions_of_processed_task(tmp_path, monkeypatch):
    """编排器单槽跑一款：跑完把这款新建的会话记到自己名下。"""
    root = _sessions_root(tmp_path, monkeypatch)
    store = Store(tmp_path / "db.sqlite")
    store.init()
    store.upsert_task(Task("t1", "wt", "d1", "queued", 1, "fp", 0.0))
    store.append_event("t1", "run_now", "{}", 1.0)
    cfg = SimpleNamespace(run_window=(TimeOfDay(20, 0), TimeOfDay(8, 0)),
                          staging_root=tmp_path / "staging")
    orch = Orchestrator(cfg, store, deps=None, rules_fp="x")

    def fake_process(tid, _now):
        _session(root, "created-by-run")

    orch._process = fake_process
    orch.run_cycle(12 * 3600)  # 窗口外，靠 run_now 放行

    data = ds.load(tmp_path / "staging")
    assert data["t1"]["ids"] == ["created-by-run"]
    assert data["t1"]["product"] == "wt"
