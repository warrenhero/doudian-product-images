"""已归档的成品不因提示词/规则变化被自动重做。

规则指纹包含工作区提示词；改提示词会让指纹变化。归档款如果被自动重新入队，
已交付的成品会被新版本覆盖，表现为「点开控制台就在重跑已完成的款」。
"""

from datetime import time as TimeOfDay
from types import SimpleNamespace

from pipeline import state
from pipeline.orchestrator import Orchestrator, fingerprint, task_id_of
from pipeline.store import Store, Task

INPUT_SUBDIR = "01_原始资料"


def _product(tmp_path, *, finals: bool):
    product = tmp_path / "wt26101392"
    origin = product / INPUT_SUBDIR
    origin.mkdir(parents=True)
    (origin / "主图原图.jpg").write_bytes(b"input")
    if finals:
        target = product / "03_成图" / "主图"
        target.mkdir(parents=True)
        (target / "01_主图.png").write_bytes(b"final")
    return product


def _orch(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    store.init()
    cfg = SimpleNamespace(input_dir=INPUT_SUBDIR, staging_root=tmp_path / "staging",
                          run_window=(TimeOfDay(20, 0), TimeOfDay(8, 0)))
    return Orchestrator(cfg, store, deps=None, rules_fp="old-rules"), store


def test_archived_with_finals_is_not_reenqueued_on_rules_change(tmp_path):
    orch, store = _orch(tmp_path)
    product = _product(tmp_path, finals=True)
    old_fp = fingerprint(product, "old-rules", INPUT_SUBDIR)
    store.upsert_task(Task(task_id_of(product), product.name, str(product),
                           state.ARCHIVED, 1, old_fp, 0.0))

    assert orch.enqueue_strict(product, 1.0) is None
    task = store.get_task(task_id_of(product))
    assert task.status == state.ARCHIVED
    assert task.version == 1


def test_archived_without_finals_can_requeue(tmp_path):
    """归档但成品缺失（异常情况）仍允许重新入队补齐。"""
    orch, store = _orch(tmp_path)
    product = _product(tmp_path, finals=False)
    old_fp = fingerprint(product, "older-rules", INPUT_SUBDIR)  # 与当前规则不同
    store.upsert_task(Task(task_id_of(product), product.name, str(product),
                           state.ARCHIVED, 1, old_fp, 0.0))

    assert orch.enqueue_strict(product, 1.0) == task_id_of(product)
    assert store.get_task(task_id_of(product)).status == state.QUEUED
