from PIL import Image

from pipeline.refine import _usable_image, plan_refine_items
from pipeline.select import ColorGroup, Selection


def _selection(**kw):
    base = dict(main="main.jpg", details=["d1.jpg", "d2.jpg"],
                has_background={"d1.jpg": True, "d2.jpg": False})
    base.update(kw)
    return Selection(**base)


def test_single_color_skips_faith_without_background():
    assert plan_refine_items(_selection(), ("faith", "iron"), None) == [
        "主图-保真版", "主图-成品图",
        "细节图-1-保真版", "细节图-1-成品图",
        "细节图-2-成品图",
    ]


def test_multi_color_one_per_color():
    selection = _selection(
        multi_color=True,
        colors=[ColorGroup("红色", "red.jpg"), ColorGroup("蓝色", "blue.jpg")],
    )
    assert plan_refine_items(selection, ("iron",), None) == [
        "主图-红色-成品图", "主图-蓝色-成品图",
        "细节图-1-成品图", "细节图-2-成品图",
    ]


def test_wash_labels_counted():
    selection = _selection(purposes={"w1.jpg": "wash_label", "x.jpg": "detail"})
    assert plan_refine_items(selection, ("iron",), None) == [
        "主图-成品图", "细节图-1-成品图", "细节图-2-成品图", "水洗标-1-成品图",
    ]


def test_only_limits_to_requested_sources():
    assert plan_refine_items(_selection(), ("iron",), ["d2.jpg"]) == [
        "细节图-2-成品图",
    ]


def test_usable_image_accepts_complete_file(tmp_path):
    path = tmp_path / "ok.png"
    Image.new("RGB", (8, 8), (255, 255, 255)).save(path)
    assert _usable_image(path)


def test_usable_image_rejects_truncated_file(tmp_path):
    path = tmp_path / "broken.jpg"
    Image.new("RGB", (16, 16), (255, 255, 255)).save(path, "JPEG")
    path.write_bytes(path.read_bytes()[:20])  # 模拟中断留下的半截文件
    assert not _usable_image(path)
