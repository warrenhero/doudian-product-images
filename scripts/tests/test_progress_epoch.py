"""进度文件时间戳必须是真实 epoch。

控制台用 `Date.now()/1000 - started_at` 算「已耗时」；若写成 `local_now()`
（带时区偏移），差值会变成负数，前端只能显示 00:00。
"""

import time
from types import SimpleNamespace

import pytest

from pipeline import progress as progress_file, state
from pipeline.orchestrator import Orchestrator
from pipeline.select import Selection
from pipeline.store import Store, Task


def _build(tmp_path, monkeypatch):
    store = Store(tmp_path / "db.sqlite")
    store.init()
    product = tmp_path / "p1"
    product.mkdir()
    (product / "主图原图.png").write_bytes(b"x")
    store.upsert_task(Task("t1", product.name, str(product), state.QUEUED, 1, "fp", 0.0))

    cfg = SimpleNamespace(
        staging_root=tmp_path / "staging",
        input_dir="",
        variants=("iron",),
        review=SimpleNamespace(enabled=False, auto_archive=False),
        console=SimpleNamespace(enabled=False),
    )
    selection = Selection("主图原图.png", ["细节原图.png"], category="shirt", material="cotton")

    def generate_fn(*_args, **_kwargs):
        raise RuntimeError("stop-after-progress")

    deps = SimpleNamespace(select_fn=lambda *_a, **_k: selection, generate_fn=generate_fn)

    snapshots: list[dict] = []
    monkeypatch.setattr(progress_file, "write_progress",
                        lambda _root, data: snapshots.append(dict(data)))
    return Orchestrator(cfg, store, deps, rules_fp="x"), snapshots


def test_progress_started_at_is_real_epoch(tmp_path, monkeypatch):
    orch, snapshots = _build(tmp_path, monkeypatch)
    with pytest.raises(RuntimeError):
        orch._process("t1", 21 * 3600)

    first = snapshots[0]
    # 与真实时钟一致（local_now 在东八区会偏出 8 小时，远大于这个容差）
    assert abs(first["started_at"] - time.time()) < 300
    # 后续 flush 只推迟 updated_at，起点保持不变
    last = snapshots[-1]
    assert len(snapshots) > 1
    assert last["started_at"] == first["started_at"]
    assert last["updated_at"] >= first["updated_at"]
