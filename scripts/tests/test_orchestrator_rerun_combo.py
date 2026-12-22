"""多色款局部重跑：任一颜色主图重做后组合图也要跟着重做，避免组合图仍是旧版型/旧颜色。"""

from __future__ import annotations

from pathlib import Path

from pipeline.orchestrator import Orchestrator
from pipeline.select import ColorGroup, Selection


def test_deleting_other_color_main_also_removes_combo(tmp_path):
    refined = tmp_path / "refined"
    refined.mkdir()
    for name in ("主图-红色-成品图.png", "主图-蓝色-成品图.png", "主图-组合-成品图.png"):
        (refined / name).write_bytes(b"x")
    selection = Selection(
        main="", details=[], multi_color=True, primary_color="红色",
        colors=[ColorGroup("红色", "red.jpg"), ColorGroup("蓝色", "blue.jpg")])
    orch = object.__new__(Orchestrator)

    orch._delete_refined_products(tmp_path, selection, ["blue.jpg"])

    assert not (refined / "主图-蓝色-成品图.png").exists()
    assert not (refined / "主图-组合-成品图.png").exists()
    assert (refined / "主图-红色-成品图.png").exists()
