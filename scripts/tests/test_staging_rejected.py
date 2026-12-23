from pathlib import Path

from pipeline import staging
from pipeline.select import ColorGroup, Selection

VARIANTS = ("faith", "iron")


def _selection(**kw) -> Selection:
    base = dict(main="main.jpg", details=["d1.jpg", "d2.jpg"],
                purposes={"wash1.jpg": "wash_label", "wash2.jpg": "wash_label"})
    base.update(kw)
    return Selection(**base)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_single_color_main_key_covers_main_white_and_spec():
    targets = staging.final_targets_by_key(_selection(), VARIANTS)
    assert targets["main"] == [
        "主图/01_主图.png",
        "主图3x4/01_主图.png",
        "白底图/白底图.png",
        "规格图/规格图.jpg",
        "00_新建文件夹/main.png",
    ]


def test_uncropped_names_maps_main_to_png_and_keeps_others():
    assert staging.uncropped_names(_selection()) == [
        "main.png", "d1.jpg", "d2.jpg", "wash1.jpg", "wash2.jpg"]


def test_single_color_detail_and_wash_keys():
    targets = staging.final_targets_by_key(_selection(), VARIANTS)
    assert targets["detail:1"] == [
        "细节图/01_细节图.jpg",
        "细节图3x4/01_细节图.jpg",
        "00_新建文件夹/d1.jpg",
    ]
    assert targets["detail:2"] == [
        "细节图/02_细节图.jpg",
        "细节图3x4/02_细节图.jpg",
        "00_新建文件夹/d2.jpg",
    ]
    assert targets["wash:1"] == ["水洗标/01_水洗标.jpg", "00_新建文件夹/wash1.jpg"]
    assert targets["wash:2"] == ["水洗标/02_水洗标.jpg", "00_新建文件夹/wash2.jpg"]


def test_multi_color_one_key_per_color_and_combo_on_primary():
    selection = _selection(
        multi_color=True,
        primary_color="红色",
        colors=[ColorGroup("红色", "red.jpg"), ColorGroup("蓝色", "blue.jpg")],
    )
    targets = staging.final_targets_by_key(selection, VARIANTS)

    assert set(targets) >= {"main:红色", "main:蓝色"}
    assert "main" not in targets
    assert "主图/01_组合图.png" in targets["main:红色"]
    assert "主图3x4/01_组合图.png" in targets["main:红色"]
    assert "白底图/白底图_红色.png" in targets["main:红色"]
    assert "规格图/红色.jpg" in targets["main:红色"]
    assert "主图/02_红色.png" in targets["main:红色"]

    assert "主图/03_蓝色.png" in targets["main:蓝色"]
    assert "主图3x4/03_蓝色.png" in targets["main:蓝色"]
    assert "规格图/蓝色.jpg" in targets["main:蓝色"]
    assert not any(rel.startswith("主图/01_组合图") for rel in targets["main:蓝色"])
    assert not any("白底图" in rel for rel in targets["main:蓝色"])


def test_size_key_only_when_size_source_present_and_required_excludes_it():
    with_size = _selection(purposes={"size.jpg": "model_size",
                                     "wash1.jpg": "wash_label",
                                     "wash2.jpg": "wash_label"})
    targets = staging.final_targets_by_key(with_size, VARIANTS)
    assert targets["size"] == [
        "模特尺码图/尺码图.jpg",
        "模特尺码图3x4/尺码图.jpg",
    ]

    required = staging.required_finals(with_size, VARIANTS)
    assert not any(rel.startswith("模特尺码图") for rel in required)
    assert set(required) == {
        rel for key, rels in targets.items() if key != "size" for rel in rels
    }

    without_size = _selection()
    assert "size" not in staging.final_targets_by_key(without_size, VARIANTS)
    assert staging.required_finals(without_size, VARIANTS) == required


def test_required_finals_default_arguments_match_existing_behaviour():
    sel = _selection()
    expected = staging.required_finals(sel, VARIANTS)
    assert staging.required_finals(sel, VARIANTS, failed_keys=(),
                                   crop_failed_keys=()) == expected


def test_required_finals_skips_combo_when_any_color_main_failed():
    selection = _selection(
        main="", multi_color=True, primary_color="红色",
        colors=[ColorGroup("红色", "red.jpg"), ColorGroup("蓝色", "blue.jpg")],
    )
    required = staging.required_finals(selection, ("iron",),
                                       failed_keys={"main:蓝色"})
    assert "主图/01_组合图.png" not in required
    assert "主图3x4/01_组合图.png" not in required
    assert "主图/02_红色.png" in required
    assert "00_新建文件夹/red.png" in required
    assert not any(rel.endswith("blue.png") for rel in required)


def test_required_finals_skips_only_uncropped_when_uncropped_failed():
    sel = _selection()
    required = staging.required_finals(sel, ("faith",),
                                       uncropped_failed_keys={"main"})
    assert "00_新建文件夹/main.png" not in required
    assert "主图/01_主图.png" in required
    assert "00_新建文件夹/d1.jpg" in required


def test_move_rejected_finals_moves_selected_keeps_unselected_and_overwrites(tmp_path):
    selection = _selection()
    targets = staging.final_targets_by_key(selection, VARIANTS)
    product_dir = tmp_path / "款"
    finals = product_dir / staging.FINALS_SUBDIR
    for rel in targets["main"] + targets["detail:1"] + targets["detail:2"]:
        _write(finals / rel, rel)

    # 缺失文件：白底图不存在时跳过而不是报错
    (finals / "白底图/白底图.png").unlink()
    # 目标已存在：应被覆盖
    dest_root = tmp_path / "不合格"
    _write(dest_root / "主图/01_主图.png", "旧内容")

    moved = staging.move_rejected_finals(
        product_dir, targets, ["main", "detail:1"], dest_root)

    expected = [rel for rel in targets["main"] if rel != "白底图/白底图.png"]
    expected += targets["detail:1"]
    assert moved == expected

    for rel in expected:
        assert (dest_root / rel).is_file()
        assert not (finals / rel).exists()
    assert (dest_root / "主图/01_主图.png").read_text(encoding="utf-8") == "主图/01_主图.png"
    assert (dest_root / "主图3x4/01_主图.png").is_file()

    for rel in targets["detail:2"]:
        assert (finals / rel).is_file()
        assert not (dest_root / rel).exists()


def test_final_targets_behaviour_unchanged():
    targets = staging.final_targets(_selection(), {}, VARIANTS)
    assert targets == [
        ("refined", "主图-保真版.png", "主图/01_主图.png"),
        ("refined_3x4", "主图-保真版.png", "主图3x4/01_主图.png"),
        ("refined", "白底图-保真版.png", "白底图/白底图.png"),
        ("refined", "规格图-保真版.jpg", "规格图/规格图.jpg"),
        ("uncropped", "main.png", "00_新建文件夹/main.png"),
        ("layout", "细节图-1-保真版.jpg", "细节图/01_细节图.jpg"),
        ("detail3x4", "细节图-1-保真版.jpg", "细节图3x4/01_细节图.jpg"),
        ("uncropped", "d1.jpg", "00_新建文件夹/d1.jpg"),
        ("layout", "细节图-2-保真版.jpg", "细节图/02_细节图.jpg"),
        ("detail3x4", "细节图-2-保真版.jpg", "细节图3x4/02_细节图.jpg"),
        ("uncropped", "d2.jpg", "00_新建文件夹/d2.jpg"),
        ("refined", "水洗标-1-保真版.jpg", "水洗标/01_水洗标.jpg"),
        ("uncropped", "wash1.jpg", "00_新建文件夹/wash1.jpg"),
        ("refined", "水洗标-2-保真版.jpg", "水洗标/02_水洗标.jpg"),
        ("uncropped", "wash2.jpg", "00_新建文件夹/wash2.jpg"),
        ("size", "尺码图_方图.jpg", "模特尺码图/尺码图.jpg"),
        ("size", "尺码图.jpg", "模特尺码图3x4/尺码图.jpg"),
    ]


def test_final_targets_still_follows_selected_variant():
    targets = staging.final_targets(
        _selection(), {"main": "iron", "detail:2": "iron"}, VARIANTS)
    assert ("refined", "主图-成品图.png", "主图/01_主图.png") in targets
    assert ("refined_3x4", "主图-成品图.png", "主图3x4/01_主图.png") in targets
    assert ("layout", "细节图-2-成品图.jpg", "细节图/02_细节图.jpg") in targets
    assert ("layout", "细节图-1-保真版.jpg", "细节图/01_细节图.jpg") in targets
