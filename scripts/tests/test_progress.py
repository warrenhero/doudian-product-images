from pathlib import Path

from pipeline.progress import clear_progress, read_progress, write_progress


def test_roundtrip(tmp_path: Path):
    write_progress(tmp_path, {"task_id": "t1", "done": 2, "total": 5})
    assert read_progress(tmp_path) == {"task_id": "t1", "done": 2, "total": 5}


def test_missing_returns_none(tmp_path: Path):
    assert read_progress(tmp_path) is None


def test_corrupt_returns_none(tmp_path: Path):
    (tmp_path / "progress.json").write_text("{bad", encoding="utf-8")
    assert read_progress(tmp_path) is None


def test_clear(tmp_path: Path):
    write_progress(tmp_path, {"task_id": "t1"})
    clear_progress(tmp_path)
    assert read_progress(tmp_path) is None
