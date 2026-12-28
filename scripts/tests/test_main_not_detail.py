"""主图不得同时作为细节图：多色款的主图被模型误放进 details 时只保留主图身份。"""

from pathlib import Path

from pipeline import classify
from pipeline.select import ColorGroup, Selection

NAMES = ["_DSC0932.JPG", "_DSC0940.JPG", "_DSC0952.JPG", "_DSC0967.JPG"]


def _inputs(tmp_path: Path) -> list[Path]:
    return [tmp_path / name for name in NAMES]


def _multicolor(details: list[str]) -> Selection:
    return Selection(
        main="", details=list(details), category="outerwear", material="nylon",
        multi_color=True, primary_color="咖色",
        purposes={"_DSC0932.JPG": "main", "_DSC0940.JPG": "detail",
                  "_DSC0952.JPG": "detail", "_DSC0967.JPG": "main"},
        has_background={name: True for name in NAMES},
        colors=[
            ColorGroup("咖色", "_DSC0932.JPG", ["_DSC0932.JPG", "_DSC0940.JPG"]),
            ColorGroup("藏青色", "_DSC0967.JPG", ["_DSC0967.JPG", "_DSC0952.JPG"]),
        ],
    )


def test_canonicalize_drops_color_mains_from_details(tmp_path):
    sel = _multicolor(NAMES)
    classify.canonicalize_selection(sel, _inputs(tmp_path))
    assert sel.details == ["_DSC0940.JPG", "_DSC0952.JPG"]
    # 颜色分组仍含各自主图，选图的其他字段不变
    assert [c.main for c in sel.colors] == ["_DSC0932.JPG", "_DSC0967.JPG"]
    assert sel.colors[0].images == ["_DSC0932.JPG", "_DSC0940.JPG"]


def test_validate_allows_fewer_details_when_source_has_no_more_detail_photos(tmp_path):
    sel = _multicolor(NAMES)
    classify.canonicalize_selection(sel, _inputs(tmp_path))
    # 规则下限 4，但原图除主图外只有 2 张细节图：不应逼模型拿主图凑数
    assert classify.validate_classification(
        sel, _inputs(tmp_path), {"details": [4, 7]}) == []


def test_validate_rejects_main_listed_as_detail_before_normalization(tmp_path):
    sel = _multicolor(NAMES)
    errors = classify.validate_classification(
        sel, _inputs(tmp_path), {"details": [4, 7]})
    assert any("主图不能同时作为细节图" in err for err in errors), errors
    assert any("_DSC0932.JPG" in err and "_DSC0967.JPG" in err for err in errors)


def test_validate_still_enforces_lower_bound_when_enough_detail_photos_exist(tmp_path):
    names = ["m.JPG", "d1.JPG", "d2.JPG", "d3.JPG", "d4.JPG"]
    purposes = {"m.JPG": "main", "d1.JPG": "detail", "d2.JPG": "detail",
                "d3.JPG": "detail", "d4.JPG": "detail"}
    sel = Selection(main="m.JPG", details=["d1.JPG", "d2.JPG"], purposes=purposes)
    errors = classify.validate_classification(
        sel, [tmp_path / n for n in names], {"details": [4, 7]})
    assert errors == ["细节图数量 2 不在 4–7 之间"]


def test_single_color_main_is_also_excluded_from_details(tmp_path):
    names = ["a.JPG", "b.JPG", "c.JPG"]
    sel = Selection(main="a.JPG", details=["a.JPG", "b.JPG", "c.JPG", "b.JPG"],
                    purposes={"a.JPG": "main", "b.JPG": "detail", "c.JPG": "detail"})
    classify.canonicalize_selection(sel, [tmp_path / n for n in names])
    assert sel.details == ["b.JPG", "c.JPG"]
    assert classify.validate_classification(
        sel, [tmp_path / n for n in names], {"details": [4, 7]}) == []
