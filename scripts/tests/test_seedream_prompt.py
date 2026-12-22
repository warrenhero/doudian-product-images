from pathlib import Path
from types import SimpleNamespace

from pipeline.seedream import build_prompt

PROMPT = Path(__file__).resolve().parents[2] / "assets" / "prompts" / "seedream.md"


def _build(kind, part, background=True, iron=True, color=""):
    return build_prompt(PROMPT.read_text(encoding="utf-8"), part=part, kind=kind,
                        has_background=background, iron=iron, color=color)


def test_all_placeholders_are_replaced():
    for kind, part in (("main", "主图"), ("detail", "细节图"), ("wash", "水洗标")):
        prompt = _build(kind, part)
        assert "{{" not in prompt


def test_prompt_does_not_demand_4k_output():
    prompt = _build("main", "主图")
    assert "输出 4K 分辨率" not in prompt
    assert "不要要求 4K" in prompt


def test_canvas_guidance_matches_part():
    assert "1200×1200" in _build("main", "主图")
    detail = _build("detail", "细节图")
    assert "1:1" in detail and "3:4" in detail
    assert "目标像素尺寸由流水线脚本按比例等比缩放" in detail
    assert "不要为了凑像素数重跑" in detail
    assert "1200×1200" not in detail and "900×1200" not in detail
    assert "1200×1200" in _build("wash", "水洗标")
    for kind, part in (("main", "主图"), ("detail", "细节图"), ("wash", "水洗标")):
        prompt = _build(kind, part)
        assert "4000×4000" not in prompt
        assert "6000×4000" not in prompt
        assert "超分" not in prompt


def test_prompt_points_to_builtin_scripts_instead_of_freeform_ones():
    for kind, part in (("main", "主图"), ("detail", "细节图"), ("wash", "水洗标")):
        prompt = _build(kind, part)
        assert "内置脚本" in prompt
        assert "固化在技能里" in prompt


def test_main_prompt_excludes_wash_branch():
    """主图/细节图不能把水洗标分支（摆正、文字逐字保留）一起发给模型。"""
    for kind, part in (("main", "主图"), ("detail", "细节图")):
        prompt = _build(kind, part)
        assert "水洗标" not in prompt
        assert "wash:begin" not in prompt


def test_faith_and_iron_prompts_do_not_mix():
    """保真版不能出现熨烫授权，熨烫版不能出现"保持原样"；两类提示词彻底分开。"""
    faith = _build("main", "主图", iron=False)
    iron = _build("main", "主图", iron=True)

    assert "明显褶皱熨平" not in faith
    assert "不熨平褶皱" in faith
    assert "不要熨平任何褶皱" in faith

    assert "明显褶皱熨平" in iron
    assert "不要熨平任何褶皱" not in iron


def test_detail_prompt_preserves_intentional_material_folds():
    """材质细节特写以原图为准，保留为展示材质人工特意做的折痕；主图/带背景细节不适用。"""
    material = _build("detail", "细节图", background=False)
    assert "先看参考原图" in material
    assert "人工特意做的折痕" in material
    assert "不要熨平" in material
    assert "只保留最突出的一两处自然褶皱" not in material
    assert "不要再次旋转" in material
    background = _build("detail", "细节图", background=True)
    assert "背景、画面边缘和不重要的角落做平整、柔化处理" in background
    assert "人工特意做的折痕" not in background
    assert "褶皱只留最突出的" not in _build("main", "主图")
    assert "人工特意做的折痕" not in _build("main", "主图")


def test_detail_prompt_fold_direction_and_quality():
    """无背景材质图主折痕斜对角 45°（左下到右上）、居中完整清晰顺畅、质感与光影要求。"""
    iron = _build("detail", "细节图", background=False)
    for text in ("斜对角 45 度", "从左下到右上",
                 "主折痕完整、清晰、顺畅、居中", "真实质感、配色高级、光影通透"):
        assert text in iron, text
    background = _build("detail", "细节图", background=True)
    assert "斜对角 45 度" not in background
    assert "从左下到右上" not in background
    main = _build("main", "主图")
    assert "斜对角 45 度" not in main
    assert "主折痕完整" not in main


def test_material_detail_iron_does_not_ask_to_iron_out_the_fold():
    """材质特写的折痕是人工特意做的，不能再下达「明显褶皱必须熨平」的冲突指令。"""
    material = _build("detail", "细节图", background=False)
    assert "明显的褶皱、压痕必须熨平" not in material
    assert "不要整烫、熨平或抹平" in material
    background = _build("detail", "细节图", background=True)
    assert "明显的褶皱、压痕必须熨平" in background


def test_detail_background_defaults_to_efefef_and_respects_config():
    detail = _build("detail", "细节图")
    assert "#EFEFEF" in detail and "239,239,239" in detail
    assert "#DCDBD5" not in detail
    custom = build_prompt(PROMPT.read_text(encoding="utf-8"), part="细节图",
                          kind="detail", has_background=True, iron=True,
                          detail_bg="#112233")
    assert "#112233" in custom and "17,34,51" in custom


def test_detail_prompt_enforces_material_and_part_fidelity():
    """细节图：面料材质/纹理与参考图一致，部件数量不复制、不拼接。"""
    for iron in (True, False):
        prompt = _build("detail", "细节图", iron=iron)
        for text in ("材质保真", "不得把一种织纹改成另一种",
                     "不得重绘、替换或强化面料纹理", "部件与构图保真",
                     "不得复制、镜像、拼接或新增部件", "袖子",
                     "扩画幅补齐", "不得只填充纯色背景"):
            assert text in prompt, (iron, text)


def test_detail_prompt_fills_expanded_frame_with_subject_not_blank():
    """参考图已裁剪，扩画幅区域必须用主体细节补齐，不能再引导延展纯色背景/留白。"""
    for has_background in (True, False):
        prompt = _build("detail", "细节图", background=has_background)
        assert "可上下自然延展同色背景与留白" not in prompt
        assert "参考图四周的纯色背景留白保持原样" not in prompt
        assert "不得只填充纯色背景" in prompt
        assert "空白条带" in prompt
    material = _build("detail", "细节图", background=False)
    assert "3:4 上下扩出的画幅" in material
    assert "按现有面料纹理" in material


def test_main_prompt_preserves_seams_and_stitching():
    """主图不得改变缝线/绗线/拉链的粗细与位置。"""
    for iron in (True, False):
        main = _build("main", "主图", iron=iron)
        for text in ("结构保真", "缝线", "绗线", "不加重、不加粗"):
            assert text in main, (iron, text)


def test_faith_detail_prompt_keeps_folds():
    """保真版的细节图不能顺手熨平衣物本身的褶皱。"""
    faith = _build("detail", "细节图", iron=False)
    assert "衣物本身的褶皱保持参考图原样" in faith
    assert "只保留最突出" not in faith


def test_main_prompt_has_style_fidelity_rules():
    """主图强调遵循原图、成人版型、自然垂感与真实质感；细节图不混入主图专项要求。"""
    main = _build("main", "主图")
    for text in ("主图专项要求", "版型保持成人款", "衣袖按参考图自然顺直下垂",
                 "不要变成弧形", "自然下垂感", "不生成参考图上看不见或不存在的细节",
                 "光影通透自然", "目标市场审美"):
        assert text in main
    detail = _build("detail", "细节图")
    assert "主图专项要求" not in detail
    assert "版型保持成人款" not in detail


def test_main_rules_fallback_when_workspace_template_lacks_placeholder():
    """旧工作区的 seedream.md 没有 {{main}} 时，主图仍要带上专项要求。"""
    old = PROMPT.read_text(encoding="utf-8").replace("{{main}}", "")
    main = build_prompt(old, part="主图", kind="main", has_background=True, iron=True)
    detail = build_prompt(old, part="细节图", kind="detail", has_background=True, iron=True)
    assert "主图专项要求" in main
    assert "主图专项要求" not in detail


def test_color_cleanliness_in_all_prompts():
    """所有图都要颜色干净通透，不许加显脏的对比色。"""
    for kind, part in (("main", "主图"), ("detail", "细节图")):
        prompt = _build(kind, part)
        assert "干净通透" in prompt
        assert "让画面发灰、发脏" in prompt


def test_detail_job_passes_configured_background(tmp_path, monkeypatch):
    """精修细节图把控制台配置的背景色传给 Seedream 提示词。"""
    from pipeline import refine
    from pipeline.select import Selection

    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "seedream.md").write_text(
        "{{part}}\n{{background}}\n<!-- wash:begin -->\n<!-- wash:end -->",
        encoding="utf-8")
    seen: list[str] = []

    def fake_generate(original, work_dir, prompt, cfg, run_fn, tag, max_edge=4000,
                      rotate=0.0):
        seen.append(prompt)
        base = tmp_path / "seedream" / tag / "out"
        base.mkdir(parents=True, exist_ok=True)
        from PIL import Image
        square, upright = base / "square.jpg", base / "tall.jpg"
        Image.new("RGB", (64, 64), (239, 239, 239)).save(square)
        Image.new("RGB", (48, 64), (239, 239, 239)).save(upright)
        return square, upright

    monkeypatch.setattr(refine, "MAIN_CANVAS", (64, 64))
    monkeypatch.setattr(refine, "DETAIL_SIZE", (64, 64))
    monkeypatch.setattr(refine, "DETAIL_3X4_SIZE", (48, 64))
    monkeypatch.setattr(refine.seedream, "generate_detail_pair", fake_generate)
    cfg = SimpleNamespace(work_max_edge=2000, parallel_tasks=1)
    selection = Selection(main="", details=["d.jpg"], has_background={"d.jpg": True})

    refine.refine_product(
        tmp_path, selection, tmp_path / "work", cfg, {}, run_fn=lambda *_a, **_k: None,
        variants=("iron",), prompts_root=prompts, detail_bg="#112233")

    assert seen and "#112233" in seen[0] and "17,34,51" in seen[0]


def test_material_detail_job_rotates_reference_and_scopes_fold_prompt(tmp_path, monkeypatch):
    """无背景材质图（iron）先旋转 45° 再送 Seedream；带背景细节不旋转也不提 45° 折痕。"""
    from pipeline import refine
    from pipeline.select import Selection

    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "seedream.md").write_text(
        "{{part}}\n{{background}}\n{{iron}}\n{{detail}}\n"
        "<!-- wash:begin -->\n<!-- wash:end -->",
        encoding="utf-8")
    seen: dict[str, tuple[float, str]] = {}

    def fake_generate(original, work_dir, prompt, cfg, run_fn, tag, max_edge=4000,
                      rotate=0.0):
        seen[tag] = (rotate, prompt)
        base = tmp_path / "seedream" / tag / "out"
        base.mkdir(parents=True, exist_ok=True)
        from PIL import Image
        square, upright = base / "square.jpg", base / "tall.jpg"
        Image.new("RGB", (64, 64), (180, 180, 180)).save(square)
        Image.new("RGB", (48, 64), (180, 180, 180)).save(upright)
        return square, upright

    monkeypatch.setattr(refine, "DETAIL_SIZE", (64, 64))
    monkeypatch.setattr(refine, "DETAIL_3X4_SIZE", (48, 64))
    monkeypatch.setattr(refine.seedream, "generate_detail_pair", fake_generate)
    cfg = SimpleNamespace(work_max_edge=2000, parallel_tasks=1)
    selection = Selection(
        main="", details=["mat.jpg", "bg.jpg"],
        has_background={"mat.jpg": False, "bg.jpg": True})

    refine.refine_product(
        tmp_path, selection, tmp_path / "work", cfg, {}, run_fn=lambda *_a, **_k: None,
        variants=("iron",), prompts_root=prompts, detail_bg="#112233")

    material_rotate, material_prompt = seen["detail-1-iron"]
    background_rotate, background_prompt = seen["detail-2-iron"]
    assert material_rotate == 45.0
    assert "斜对角 45 度" in material_prompt
    assert "从左下到右上" in material_prompt
    assert "参考图已预先旋转" in material_prompt
    assert background_rotate == 0.0
    assert "斜对角 45 度" not in background_prompt


def test_multicolor_main_prompt_uses_primary_as_shape_baseline():
    template = PROMPT.read_text(encoding="utf-8")
    normal = build_prompt(template, part="主图", kind="main", has_background=True,
                           iron=True, color="蓝色")
    assert "多色主图一致性" not in normal

    prompt = build_prompt(template, part="主图", kind="main", has_background=True,
                          iron=True, color="蓝色", color_ref=True, base_color="红色")
    assert "{{" not in prompt
    assert "多色主图一致性" in prompt
    assert "in/参考图.jpg" in prompt and "in/颜色参考.jpg" in prompt
    assert "红色" in prompt and "蓝色" in prompt
    assert "只把" in prompt or "只将" in prompt
    assert "版型" in prompt and "颜色" in prompt


def test_main_and_detail_prompts_preserve_stitching_color_and_zipper_details():
    """成品不得把暗线改成明线、去掉拉链外侧挡布或改变拉链头/拉片上的图案。"""
    for kind, part in (("main", "主图"), ("detail", "细节图")):
        for iron in (True, False):
            prompt = _build(kind, part, iron=iron)
            for text in ("走线保真", "不得把暗线改成明线", "不得把车线提亮",
                         "拉链保真", "拉链外侧挡布", "拉链头/拉片上的图案",
                         "字母、数字、刻纹", "不替换成素面"):
                assert text in prompt, (kind, iron, text)


def test_main_and_detail_prompts_do_not_require_preserving_ykk_lettering():
    """不再有 YKK/拉链字母专门保留规则，拉链头图案按统一保真要求原样保留。"""
    for kind, part in (("main", "主图"), ("detail", "细节图")):
        prompt = _build(kind, part)
        assert "YKK" not in prompt and "ykk" not in prompt
