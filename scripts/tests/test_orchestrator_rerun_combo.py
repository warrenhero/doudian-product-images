"""多色款局部重跑：任一颜色主图重做后组合图也要跟着重做，避免组合图仍是旧版型/旧颜色。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from pipeline.orchestrator import Orchestrator
from pipeline.select import ColorGroup, Selection


def test_deleting_other_color_main_also_removes_combo(tmp_path):
    refined = tmp_path / "refined"
    refined.mkdir()
    for name in ("主图-红色-成品图.png", "主图-蓝色-成品图.png", "主图-组合-成品图.png"):
        (refined / name).write_bytes(b"x")
    uncropped = tmp_path / "uncropped"
    uncropped.mkdir()
    for name in ("red.png", "blue.png"):
        (uncropped / name).write_bytes(b"x")
    selection = Selection(
        main="", details=[], multi_color=True, primary_color="红色",
        colors=[ColorGroup("红色", "red.jpg"), ColorGroup("蓝色", "blue.jpg")])
    orch = object.__new__(Orchestrator)

    orch._delete_refined_products(tmp_path, selection, ["blue.jpg"])

    assert not (refined / "主图-蓝色-成品图.png").exists()
    assert not (refined / "主图-组合-成品图.png").exists()
    assert (refined / "主图-红色-成品图.png").exists()
    assert not (uncropped / "blue.png").exists()
    assert (uncropped / "red.png").exists()


def test_rejecting_non_primary_color_moves_combo_out_of_finals(tmp_path):
    product = tmp_path / "款"
    finals = product / "03_成图"
    for rel in ("主图/01_组合图.png", "主图3x4/01_组合图.png",
                "主图/03_蓝色.png"):
        path = finals / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    selection = Selection(
        main="", details=[], multi_color=True, primary_color="红色",
        colors=[ColorGroup("红色", "red.jpg"), ColorGroup("蓝色", "blue.jpg")])
    orch = object.__new__(Orchestrator)
    orch.cfg = SimpleNamespace(variants=("iron",))
    task = SimpleNamespace(dir=str(product), version=1)

    moved = orch._move_rejected_finals(task, selection, ["main:蓝色"], 1)

    assert {"主图/01_组合图.png", "主图3x4/01_组合图.png"} <= set(moved)
    assert not (finals / "主图/01_组合图.png").exists()
    assert not (finals / "主图3x4/01_组合图.png").exists()
    archived = list((product / "04_存档/不合格").rglob("01_组合图.png"))
    assert archived
