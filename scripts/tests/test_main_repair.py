from pathlib import Path

from PIL import Image, ImageDraw

from pipeline import main_repair


def _original(path, box=(200, 100, 600, 500), size=(800, 600)):
    img = Image.new("RGB", size, (255, 255, 255))
    ImageDraw.Draw(img).rectangle(box, fill=(30, 60, 200))
    img.save(path)
    return path


def _transparent(path, box=(200, 100, 600, 500), size=(800, 600)):
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(img).rectangle(box, fill=(30, 60, 200, 255))
    img.save(path)
    return path


def test_structure_passes_when_silhouette_matches(tmp_path):
    orig = _original(tmp_path / "o.jpg")
    cand = _transparent(tmp_path / "c.png")
    result = main_repair.check_structure(cand, orig)
    assert result.checked and result.passed
    assert result.regions == ()


def test_structure_detects_narrow_silhouette_and_suggests_sides(tmp_path):
    orig = _original(tmp_path / "o.jpg")
    cand = _transparent(tmp_path / "narrow.png", box=(250, 100, 550, 500))
    result = main_repair.check_structure(cand, orig)
    assert result.checked and not result.passed
    assert result.regions == ("sides",)
    assert "长宽比" in result.detail and "衣宽" in result.detail


def test_structure_detects_wide_tall_silhouette(tmp_path):
    orig = _original(tmp_path / "o.jpg")
    wide = _transparent(tmp_path / "wide.png", box=(100, 100, 700, 500))
    result = main_repair.check_structure(wide, orig)
    assert result.checked and not result.passed
    assert result.regions == ("sides",)

    tall = _transparent(tmp_path / "tall.png", box=(200, 50, 600, 550))
    result = main_repair.check_structure(tall, orig)
    assert result.checked and not result.passed
    assert "top" in result.regions and "sides" in result.regions


def test_structure_passes_uniformly_enlarged_subject_after_normalization(tmp_path):
    orig = _original(tmp_path / "o.jpg")
    # 原图主体 400x400；成品整体等比放大 1.3 倍（520x520），形状未变
    enlarged = _transparent(tmp_path / "enlarged.png", box=(140, 40, 660, 560))
    result = main_repair.check_structure(enlarged, orig)
    assert result.checked and result.passed
    assert result.regions == ()
    assert "归一化" in result.detail


def test_structure_still_checks_aspect_after_uniform_enlargement(tmp_path):
    orig = _original(tmp_path / "o.jpg")
    # 放大 1.3 倍后长宽比 +10%，在 ±12% 容差内应通过
    slightly_wide = _transparent(
        tmp_path / "slightly_wide.png", box=(114, 40, 686, 560))
    result = main_repair.check_structure(slightly_wide, orig)
    assert result.checked and result.passed

    # 放大后仍明显变宽（长宽比 +15% 超过容差），只判 sides
    wide = _transparent(tmp_path / "wide_enlarged.png", box=(140, 75, 660, 525))
    result = main_repair.check_structure(wide, orig)
    assert result.checked and not result.passed
    assert result.regions == ("sides",)


def test_structure_skips_when_original_cannot_be_segmented(tmp_path):
    orig = tmp_path / "full.jpg"
    Image.new("RGB", (400, 300), (30, 60, 200)).save(orig)
    cand = _transparent(tmp_path / "c.png", size=(400, 300),
                        box=(80, 40, 320, 260))
    result = main_repair.check_structure(cand, orig)
    assert result.checked is False and result.passed is True


def test_choose_regions_orders_by_issue_position_and_ignores_unrelated():
    issues = "帽子偏高、帽身有折线；两侧袖子外展，整体明显变宽变矮"
    assert main_repair.choose_regions(issues) == ["top", "sides"]
    assert main_repair.choose_regions("整体版型偏窄偏长") == ["sides"]
    assert main_repair.choose_regions("背景有涂抹色块") == []


def test_choose_regions_falls_back_to_structure_regions():
    structure = main_repair.StructureResult(
        True, False, "整体轮廓偏差", ("sides",))
    assert main_repair.choose_regions("纹理错误", structure) == ["sides"]


def test_local_repair_composites_patch_with_feather_and_keeps_crop_inputs(tmp_path):
    orig = _original(tmp_path / "o.jpg")
    cand = _transparent(tmp_path / "c.png", size=(400, 300),
                        box=(100, 50, 300, 250))
    seen = {}

    def generate_fn(cand_crop, work_dir, prompt, tag, shape_reference=None):
        seen["prompt"] = prompt
        seen["tag"] = tag
        seen["cand_size"] = Image.open(cand_crop).size
        seen["ref_exists"] = Path(shape_reference).is_file()
        seen["ref_size"] = Image.open(shape_reference).size
        seen["work_dir"] = Path(work_dir)
        width, height = seen["cand_size"]
        patch = Image.new("RGB", (width, height), (255, 255, 255))
        ImageDraw.Draw(patch).rectangle(
            (28, 50, 228, 125), fill=(220, 30, 30))
        out = tmp_path / "patch.png"
        patch.save(out)
        return out

    dest = tmp_path / "repaired.png"
    result = main_repair.local_repair(
        cand, orig, "top", "帽子偏高", generate_fn,
        tmp_path / "repair", "主图-r2", dest)

    assert result == dest and dest.is_file()
    assert seen["tag"] == "主图-r2"
    assert seen["ref_exists"] and seen["ref_size"] == seen["cand_size"]
    assert "局部修补" in seen["prompt"] and "帽子偏高" in seen["prompt"]
    box = main_repair.repair_box("top", (400, 300))
    with Image.open(dest) as img:
        assert img.mode == "RGBA"
        center = img.getpixel(((box[0] + box[2]) // 2, (box[1] + box[3]) // 2))
        assert center[0] > 180 and center[1] < 80 and center[3] > 200
        # 裁切框最外圈羽化为 0，保持原成品像素（此处为透明背景）
        edge = img.getpixel((box[0], (box[1] + box[3]) // 2))
        assert edge[3] == 0


def test_local_repair_returns_none_when_patch_background_not_separable(tmp_path):
    orig = _original(tmp_path / "o.jpg")
    cand = _transparent(tmp_path / "c.png", size=(400, 300),
                        box=(100, 50, 300, 250))

    def generate_fn(cand_crop, work_dir, prompt, tag, shape_reference=None):
        width, height = Image.open(cand_crop).size
        gradient = Image.new("RGB", (width, height))
        draw = ImageDraw.Draw(gradient)
        for x in range(width):
            draw.line((x, 0, x, height), fill=(x % 256, 80, 160))
        out = tmp_path / "gradient.png"
        gradient.save(out)
        return out

    assert main_repair.local_repair(
        cand, orig, "top", "", generate_fn, tmp_path / "repair",
        "r", tmp_path / "out.png") is None


def test_local_repair_rejects_large_sides_region(tmp_path):
    orig = _original(tmp_path / "o.jpg")
    cand = _transparent(tmp_path / "c.png", size=(400, 300),
                        box=(100, 50, 300, 250))
    called = []

    def generate_fn(*args, **kwargs):
        called.append(True)
        raise AssertionError("sides 不应调用局部修补")

    assert main_repair.repairable("top") is True
    assert main_repair.repairable("sides") is False
    assert main_repair.local_repair(
        cand, orig, "sides", "", generate_fn, tmp_path / "repair",
        "r", tmp_path / "out.png") is None
    assert called == []


def test_local_repair_skips_light_white_subject(tmp_path):
    orig = _original(tmp_path / "o.jpg")
    white_cand = tmp_path / "white.png"
    img = Image.new("RGBA", (400, 300), (0, 0, 0, 0))
    ImageDraw.Draw(img).rectangle((100, 50, 300, 250), fill=(236, 236, 234, 255))
    img.save(white_cand)
    called = []

    def generate_fn(*args, **kwargs):
        called.append(True)
        raise AssertionError("浅色主体不应调用局部修补")

    assert main_repair.local_repair(
        white_cand, orig, "top", "", generate_fn, tmp_path / "repair",
        "r", tmp_path / "out.png") is None
    assert called == []


def test_local_repair_rejects_misaligned_miniature_patch(tmp_path):
    orig = _original(tmp_path / "o.jpg")
    cand = _transparent(tmp_path / "c.png", size=(400, 300),
                        box=(100, 50, 300, 250))

    def generate_fn(cand_crop, work_dir, prompt, tag, shape_reference=None):
        width, height = Image.open(cand_crop).size
        patch = Image.new("RGB", (width, height), (255, 255, 255))
        # 模型返回缩小居中的整件小衣服，而非原框内等比修补
        ImageDraw.Draw(patch).rectangle(
            (width // 3, height // 3, width * 2 // 3, height * 2 // 3),
            fill=(220, 30, 30))
        out = tmp_path / "mini.png"
        patch.save(out)
        return out

    dest = tmp_path / "out.png"
    assert main_repair.local_repair(
        cand, orig, "top", "", generate_fn, tmp_path / "repair",
        "r", dest) is None
    assert not dest.exists()


def test_structure_segments_subject_despite_similar_color_prop_at_border(tmp_path):
    orig = tmp_path / "room.jpg"
    img = Image.new("RGB", (800, 600), (215, 215, 217))
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 0, 120, 600), fill=(95, 72, 58))
    draw.rectangle((200, 100, 600, 520), fill=(86, 71, 64))
    img.save(orig)
    cand = _transparent(tmp_path / "c.png", size=(800, 600),
                        box=(200, 100, 600, 520))
    result = main_repair.check_structure(cand, orig)
    assert result.checked and result.passed
    assert "归一化" in result.detail
