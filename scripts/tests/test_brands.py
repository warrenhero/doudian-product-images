"""受限品牌商标库、品牌识别结果解析与细节图避让取景计算。"""

import io
import json
from pathlib import Path

import pytest
from PIL import Image

from pipeline import brands


def _png_bytes(color=(20, 30, 40), size=(120, 60)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def _library(tmp_path):
    return brands.load_library(tmp_path / "brands")


def test_default_library_seeds_nine_brands_with_logos(tmp_path):
    library = _library(tmp_path)

    ids = [item.id for item in library]
    assert ids == ["annandelman", "miumiu", "prada", "ysl", "alexanderwang",
                   "celine", "alo", "dior", "chanel"]
    assert all(item.image_path and Path(item.image_path).is_file() for item in library)
    assert all(1 <= len(item.images) <= brands.MAX_LOGOS_PER_BRAND for item in library)
    prada = next(item for item in library if item.id == "prada")
    assert prada.images == ("prada.png", "prada-2.png", "prada-3.png")
    assert len(prada.image_paths) == 3
    assert all(path is not None and path.is_file() for path in prada.image_paths)
    manifest = tmp_path / "brands" / "brands.json"
    assert manifest.is_file()
    raw = json.loads(manifest.read_text(encoding="utf-8"))
    assert raw["version"] == 2 and len(raw["items"]) == 9
    assert raw["items"][2]["images"] == ["prada.png", "prada-2.png", "prada-3.png"]
    # 重复加载不覆盖用户修改过的清单
    raw["items"][0]["name"] = "自定义名称"
    manifest.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    again = brands.load_library(tmp_path / "brands")
    assert again[0].name == "自定义名称"


def test_legacy_manifest_upgrades_builtin_brands_with_new_default_images(tmp_path):
    directory = tmp_path / "brands"
    directory.mkdir()
    defaults = brands.load_library(brands.DEFAULT_DIR)
    prada = next(item for item in defaults if item.id == "prada")
    first = prada.images[0]
    (directory / first).write_bytes((brands.DEFAULT_DIR / first).read_bytes())
    legacy = {
        "version": 1,
        "items": [{
            "id": "prada", "name": "自定义PRADA", "aliases": ["Prada"],
            "image": first, "builtin": True,
        }, {
            "id": "custom", "name": "Custom", "aliases": [],
            "image": "custom.png", "builtin": False,
        }],
    }
    (directory / "brands.json").write_text(
        json.dumps(legacy, ensure_ascii=False), encoding="utf-8")

    upgraded = brands.load_library(directory)

    by_id = {item.id: item for item in upgraded}
    assert by_id["prada"].name == "自定义PRADA"
    assert by_id["prada"].images[:3] == prada.images[:3]
    assert all(path is not None and path.is_file()
               for path in by_id["prada"].image_paths)
    assert by_id["custom"].images == ("custom.png",)
    raw = json.loads((directory / "brands.json").read_text(encoding="utf-8"))
    assert raw["version"] == 2
    assert raw["items"][0]["images"] == list(prada.images[:3])


def test_default_assets_can_be_read_without_writing_into_skill_dir():
    library = brands.load_library(brands.DEFAULT_DIR)
    assert {item.id for item in library} >= {"prada", "chanel", "ysl"}
    assert not (brands.DEFAULT_DIR / "brands.json").exists()


def test_add_brand_without_logo_and_reject_duplicates(tmp_path):
    directory = tmp_path / "brands"

    added = brands.add_brand(directory, "  新品牌  ")
    assert added.name == "新品牌"
    assert added.image == "" and added.image_path is None
    assert added.builtin is False

    for duplicate in ("新品牌", " prada ", "Miu Miu", "miumiu"):
        with pytest.raises(ValueError, match="已存在"):
            brands.add_brand(directory, duplicate)

    names = [item.name for item in brands.load_library(directory)]
    assert "新品牌" in names and len(names) == 10


def test_add_brand_normalizes_and_persists_uploaded_logo(tmp_path):
    directory = tmp_path / "brands"
    added = brands.add_brand(directory, "Test Brand", raw_image=_png_bytes())

    assert added.image_path is not None and Path(added.image_path).is_file()
    with Image.open(added.image_path) as img:
        assert img.format == "PNG"
        assert img.size == (120, 60)

    reloaded = {item.id: item for item in brands.load_library(directory)}
    assert reloaded[added.id].image_path == added.image_path
    assert brands.image_path_for(directory, added.id) == added.image_path
    assert brands.image_path_for(directory, "no-such-brand") is None


def test_add_brand_rejects_invalid_image_and_keeps_manifest_unchanged(tmp_path):
    directory = tmp_path / "brands"
    brands.load_library(directory)
    before = (directory / "brands.json").read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="图片"):
        brands.add_brand(directory, "Bad Logo", raw_image=b"not an image")

    assert (directory / "brands.json").read_text(encoding="utf-8") == before


def test_replace_logo_updates_image_without_changing_brand_identity(tmp_path):
    directory = tmp_path / "brands"
    library = brands.load_library(directory)
    prada = next(item for item in library if item.id == "prada")
    old_image = prada.image_path

    updated = brands.replace_logo(directory, "prada", _png_bytes((200, 10, 10), (80, 80)))

    assert updated.id == "prada" and updated.name == prada.name
    assert updated.image_path is not None and updated.image_path != old_image
    assert Path(old_image).is_file()  # 不删除旧文件
    with Image.open(updated.image_path) as img:
        assert img.size == (80, 80)
    reloaded = {item.id: item for item in brands.load_library(directory)}
    assert reloaded["prada"].image_path == updated.image_path

    with pytest.raises(ValueError, match="不存在"):
        brands.replace_logo(directory, "missing", _png_bytes())
    with pytest.raises(ValueError, match="图片"):
        brands.replace_logo(directory, "prada", b"broken")


def test_replace_logo_can_fill_brand_without_image(tmp_path):
    directory = tmp_path / "brands"
    added = brands.add_brand(directory, "No Logo")
    assert added.image == ""
    updated = brands.replace_logo(directory, added.id, _png_bytes())
    assert updated.image_path is not None and Path(updated.image_path).is_file()


def test_add_brand_supports_multiple_logos_and_limits_to_three(tmp_path):
    directory = tmp_path / "brands"
    added = brands.add_brand(
        directory, "Multi Logo",
        raw_images=[_png_bytes((10, 10, 10), (40, 20)),
                    _png_bytes((20, 20, 20), (50, 30))])
    assert len(added.images) == 2 and len(added.image_paths) == 2
    assert all(path is not None and path.is_file() for path in added.image_paths)

    with pytest.raises(ValueError, match="最多上传 3 张"):
        brands.add_brand(directory, "Too Many",
                         raw_images=[_png_bytes()] * 4)
    with pytest.raises(ValueError, match="图片"):
        brands.add_brand(directory, "Bad Multi",
                         raw_images=[_png_bytes(), b"broken"])
    assert all(item.name not in {"Too Many", "Bad Multi"}
               for item in brands.load_library(directory))


def test_replace_logo_slot_upload_and_limit_three(tmp_path):
    directory = tmp_path / "brands"
    added = brands.add_brand(directory, "Slots", raw_images=[_png_bytes()])

    second = brands.replace_logo(directory, added.id,
                                 _png_bytes((1, 2, 3), (60, 60)), index=1)
    assert len(second.images) == 2
    third = brands.replace_logo(directory, added.id,
                                _png_bytes((4, 5, 6), (70, 70)), index=2)
    assert len(third.images) == 3
    with pytest.raises(ValueError, match="最多 3 张"):
        brands.replace_logo(directory, added.id, _png_bytes(), index=3)
    with pytest.raises(ValueError, match="位置无效"):
        brands.replace_logo(directory, added.id, _png_bytes(), index=-1)

    old_second = third.image_paths[1]
    replaced = brands.replace_logo(directory, added.id,
                                   _png_bytes((9, 9, 9), (90, 90)), index=1)
    assert len(replaced.images) == 3
    assert replaced.image_paths[1] != old_second
    assert replaced.image_paths[0] == third.image_paths[0]
    assert replaced.image_paths[2] == third.image_paths[2]
    with Image.open(replaced.image_paths[1]) as img:
        assert img.size == (90, 90)
    reloaded = {item.id: item for item in brands.load_library(directory)}
    assert reloaded[added.id].images == replaced.images


def test_remove_brand_deletes_entry_and_workspace_logo_files_only(tmp_path):
    directory = tmp_path / "brands"
    library = brands.load_library(directory)
    prada = next(item for item in library if item.id == "prada")
    files = [path for path in prada.image_paths if path is not None]
    assert files and all(path.is_file() for path in files)

    removed = brands.remove_brand(directory, "prada")

    assert removed.id == "prada"
    assert all(not path.exists() for path in files)
    assert (brands.DEFAULT_DIR / "prada.png").is_file()
    assert (brands.DEFAULT_DIR / "prada-2.png").is_file()
    remaining = [item.id for item in brands.load_library(directory)]
    assert "prada" not in remaining and len(remaining) == len(library) - 1
    raw = json.loads((directory / "brands.json").read_text(encoding="utf-8"))
    assert all(item["id"] != "prada" for item in raw["items"])

    with pytest.raises(ValueError, match="不存在"):
        brands.remove_brand(directory, "prada")


def test_parse_results_matches_aliases_boxes_and_ignores_non_matches():
    library = brands.load_library(brands.DEFAULT_DIR)
    raw = json.dumps({
        "results": [
            {"file": "detail-1.jpg", "brand_id": "Saint Laurent",
             "boxes": [[0.1, 0.2, 0.3, 0.4]]},
            {"file": "detail-2.jpg", "brand_id": "none", "boxes": []},
            {"file": "detail-3.jpg", "brand_id": "香奈儿",
             "boxes": [[0.5, 0.5, 0.1, 0.1], [0.2, 0.1, 0.2, 0.2], ["bad", 1, 2, 3]]},
            {"file": "detail-4.jpg", "brand_id": "PRADA", "boxes": []},
            {"file": "other.jpg", "brand_id": "dior", "boxes": [[0, 0, 0.2, 0.2]]},
        ]
    }, ensure_ascii=False)

    hits = brands.parse_results(
        "```json\n" + raw + "\n```",
        ["detail-1.jpg", "detail-2.jpg", "detail-3.jpg", "detail-4.jpg"], library)

    assert hits is not None
    assert set(hits) == {"detail-1.jpg", "detail-3.jpg", "detail-4.jpg"}
    assert hits["detail-1.jpg"].brand_id == "ysl"
    assert hits["detail-1.jpg"].brand_name == "YSL"
    assert hits["detail-1.jpg"].boxes == ((0.1, 0.2, 0.3, 0.4),)
    assert hits["detail-3.jpg"].brand_id == "chanel"
    assert len(hits["detail-3.jpg"].boxes) == 2
    assert hits["detail-4.jpg"].boxes == ()
    assert hits["detail-4.jpg"].as_dict()["brand_id"] == "prada"


def test_parse_results_returns_none_when_output_is_unusable():
    library = brands.load_library(brands.DEFAULT_DIR)
    assert brands.parse_results("完全不是 JSON", ["a.jpg"], library) is None
    assert brands.parse_results('{"foo": 1}', ["a.jpg"], library) is None
    assert brands.parse_results('{"results": []}', ["a.jpg"], library) == {}

    raw = json.dumps({"results": [{"file": "a.jpg", "brand_id": "unknown",
                                   "boxes": [[0, 0, 0.1, 0.1]]}]})
    assert brands.parse_results(raw, ["a.jpg"], library) == {}


def test_build_prompt_lists_brands_images_and_reference_paths():
    library = brands.load_library(brands.DEFAULT_DIR)
    template = (Path(__file__).resolve().parents[2] / "assets" / "prompts"
                / "brand_check.md").read_text(encoding="utf-8")

    prompt = brands.build_prompt(
        template, library, [("细节1.jpg", "in/detail-01.jpg")],
        refs={"prada": "in/brand-prada.jpg"})

    assert "品牌ID：prada" in prompt
    assert "商标参考图：in/brand-prada.jpg" in prompt
    assert "无（按品牌名称识别）" in prompt
    assert "原图文件名：细节1.jpg｜检查图：in/detail-01.jpg" in prompt
    assert "{{" not in prompt
    assert "拉链头/拉片" in prompt
    assert "不属于排查范围" in prompt


def test_build_prompt_lists_all_trademark_reference_images():
    library = brands.load_library(brands.DEFAULT_DIR)
    template = (Path(__file__).resolve().parents[2] / "assets" / "prompts"
                / "brand_check.md").read_text(encoding="utf-8")

    prompt = brands.build_prompt(
        template, library, [("细节1.jpg", "in/detail-01.jpg")],
        refs={"prada": ["in/brand-prada-1.jpg", "in/brand-prada-2.jpg",
                        "in/brand-prada-3.jpg"]})

    assert ("商标参考图：in/brand-prada-1.jpg、in/brand-prada-2.jpg、"
            "in/brand-prada-3.jpg") in prompt
    assert "所有商标参考图逐一对照" in prompt


def test_avoid_crop_box_moves_or_zooms_away_from_logo_boxes():
    # 无命中框：与居中最大方形一致
    assert brands.avoid_crop_box((300, 200), []) == (50, 0, 250, 200)

    # 居中标志：不能裁到原框，窗口缩小并移向一侧
    box = (0.4, 0.45, 0.2, 0.1)
    left, top, right, bottom = brands.avoid_crop_box((1000, 1000), [box])
    assert right - left == bottom - top
    assert 0 <= left < right <= 1000 and 0 <= top < bottom <= 1000
    bx1, by1, bx2, by2 = 400, 450, 600, 550
    assert not (left < bx2 and right > bx1 and top < by2 and bottom > by1)
    assert right - left >= 250

    # 角落标志：尽量保留大画幅，向另一侧移动
    left, top, right, bottom = brands.avoid_crop_box((1000, 1000), [(0, 0, 0.2, 0.2)])
    side = right - left
    assert side == bottom - top
    assert side >= 600
    assert not (left < 200 and right > 0 and top < 200 and bottom > 0)


def test_avoid_crop_box_keeps_preferred_box_when_already_clear():
    size = (3000, 2000)
    logo = (0.8, 0.1, 0.1, 0.1)
    preferred = (0, 0, 1500, 2000)
    assert brands.avoid_crop_box(size, [logo], ratio=0.75,
                                 preferred_box=preferred) == preferred


def test_avoid_crop_box_ratio_moves_or_zooms_away_from_logo():
    # 真实案例：6000x4000 细节图，商标在右上角，3:4 与 1:1 框覆盖商标
    size = (6000, 4000)
    logo = (0.828, 0.125, 0.076, 0.082)
    lx1, ly1 = logo[0] * 6000, logo[1] * 4000
    lx2, ly2 = (logo[0] + logo[2]) * 6000, (logo[1] + logo[3]) * 4000
    for ratio, preferred in ((0.75, (1500, 0, 3000, 2000)),
                             (1.0, (2000, 0, 4000, 2000))):
        result = brands.avoid_crop_box(size, [logo], ratio=ratio,
                                       preferred_box=preferred)
        left, top, right, bottom = result
        assert 0 <= left < right <= 6000 and 0 <= top < bottom <= 4000
        assert (right - left) / (bottom - top) == pytest.approx(ratio, abs=0.01)
        # 不与商标本体区域重叠
        assert not (left < lx2 and right > lx1 and top < ly2 and bottom > ly1)


def test_avoid_crop_box_stays_inside_multiple_obstacles_and_prefers_center():
    W, H = 1200, 1600
    boxes = [(0.0, 0.0, 0.25, 0.2), (0.75, 0.7, 0.25, 0.3)]
    result = brands.avoid_crop_box((W, H), boxes, preferred_center=(600, 800))
    left, top, right, bottom = result
    assert 0 <= left < right <= W and 0 <= top < bottom <= H
    assert right - left == bottom - top
    for x, y, w, h in boxes:
        bx1, by1, bx2, by2 = x * W, y * H, (x + w) * W, (y + h) * H
        assert not (left < bx2 and right > bx1 and top < by2 and bottom > by1)

    # 框外长条区域：最大方形尽量靠近指定中心
    pref = brands.avoid_crop_box((1000, 1000), [(0.0, 0.0, 0.2, 0.2)],
                                 preferred_center=(900, 900))
    assert pref[0] >= 200 and pref[1] >= 200
