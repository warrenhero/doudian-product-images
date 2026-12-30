from pathlib import Path

from pipeline.seedream import build_prompt

PROMPT = Path(__file__).resolve().parents[2] / "assets" / "prompts" / "seedream.md"


def _build(kind, part, background=True, iron=True, color="", **kwargs):
    return build_prompt(PROMPT.read_text(encoding="utf-8"), part=part, kind=kind,
                        has_background=background, iron=iron, color=color, **kwargs)


def test_all_placeholders_are_replaced_and_original_ratio_only():
    for kind, part in (("main", "主图"), ("detail", "细节图"), ("wash", "水洗标")):
        prompt = _build(kind, part)
        assert "{{" not in prompt
        assert "最高像素输出" in prompt
        assert "不裁切、不扩画幅" in prompt
        assert "禁止调用其他工具" in prompt
        assert "只输出 1 张成品" in prompt
        assert "1:1 方形与 3:4 竖版" not in prompt
        assert "in/成品参考.jpg" not in prompt
        assert "4000×4000" not in prompt
        assert "超分" not in prompt


def test_main_prompt_requests_transparent_background_png():
    main = _build("main", "主图")
    for text in ("透明背景", "透明通道", "PNG"):
        assert text in main, text
    assert "soft key" not in main and "软键" not in main
    assert "背景是纯白" not in main
    detail = _build("detail", "细节图", background=True)
    assert "透明背景" not in detail and "透明通道" not in detail
    wash = _build("wash", "水洗标", background=False)
    assert "透明背景" not in wash


def test_wash_branch_only_in_wash_prompt():
    wash = _build("wash", "水洗标")
    assert "水洗标" in wash
    for kind, part in (("main", "主图"), ("detail", "细节图")):
        prompt = _build(kind, part)
        assert "水洗标" not in prompt
        assert "wash:begin" not in prompt


def test_faith_and_iron_prompts_do_not_mix():
    faith = _build("main", "主图", iron=False)
    iron = _build("main", "主图", iron=True)
    assert "明显褶皱熨平" not in faith
    assert "不熨平褶皱" in faith
    assert "不要熨平任何褶皱" in faith
    assert "明显褶皱熨平" in iron
    assert "不要熨平任何褶皱" not in iron


def test_detail_material_fold_prompt_and_background_scope():
    material = _build("detail", "细节图", background=False)
    assert "先看参考原图" in material
    assert "人工特意做的折痕" in material
    assert "不要熨平" in material
    assert "不要整烫、熨平或抹平" in material
    assert "不旋转、不裁切、不扩画幅" in material
    assert "斜对角 45 度" not in material
    assert "参考图已预先旋转" not in material
    background = _build("detail", "细节图", background=True)
    assert "背景、画面边缘和不重要的角落做平整、柔化处理" in background
    assert "人工特意做的折痕" not in background
    assert "明显的褶皱、压痕必须熨平" in background
    assert "人工特意做的折痕" not in _build("main", "主图")


def test_detail_background_defaults_to_efefef_and_respects_config():
    detail = _build("detail", "细节图")
    assert "#EFEFEF" in detail and "239,239,239" in detail
    assert "#DCDBD5" not in detail
    custom = build_prompt(PROMPT.read_text(encoding="utf-8"), part="细节图",
                          kind="detail", has_background=True, iron=True,
                          detail_bg="#112233")
    assert "#112233" in custom and "17,34,51" in custom


def test_detail_background_prompt_forbids_smears_brush_marks_and_patchiness():
    prompt = _build("detail", "细节图", background=True)
    for text in ("涂抹", "笔触", "修补", "色块", "明暗不均"):
        assert text in prompt, text
    # 无背景的面料特写不出现换纯色背景的约束
    material = _build("detail", "细节图", background=False)
    assert "涂抹" not in material


def test_detail_background_prompt_preserves_real_shadows():
    prompt = _build("detail", "细节图", background=True)
    assert "只在外沿很小范围" not in prompt
    assert "只保留一圈" not in prompt
    assert "不画投影、接触阴影或地面阴影" not in prompt
    assert "主体外不要出现任何暗部" not in prompt
    for text in ("真实阴影", "接触阴影", "自然投影", "台面", "不得抹掉",
                 "无影平涂", "不得提亮", "参考图没有的暗影"):
        assert text in prompt, text
    # 主图透明底仍然不能带地面投影
    assert "地面或阴影" in _build("main", "主图")


def test_detail_prompt_enforces_material_and_part_fidelity():
    for iron in (True, False):
        prompt = _build("detail", "细节图", iron=iron)
        for text in ("材质保真", "不得把一种织纹改成另一种",
                     "不得重绘、替换或强化面料纹理", "部件与构图保真",
                     "不得复制、镜像、拼接或新增部件", "袖子",
                     "例如把一只袖子生成两只", "不裁切、不扩画幅"):
            assert text in prompt, (iron, text)
        assert "扩画幅补齐" not in prompt
        assert "双画幅构图" not in prompt


def test_prompt_keeps_zipper_opening_state():
    for kind, part in (("main", "主图"), ("detail", "细节图")):
        prompt = _build(kind, part)
        for text in ("开合状态保真", "拉链已拉合到领口顶部", "拉头停在领顶",
                     "不得把拉链拉开", "领口或前襟分开"):
            assert text in prompt, (kind, text)
    main = _build("main", "主图")
    assert "去除衣架后只自然补全被遮挡的内里" in main
    shaped = _build("main", "主图", color="藏青色", base_color="咖色", shape_ref=True)
    assert "开合状态与拉头/纽扣位置以本颜色" in shaped
    assert "不得沿用 `in/版型参考.jpg` 的开合状态" in shaped


def test_prompt_enforces_color_fidelity():
    for kind, part in (("main", "主图"), ("detail", "细节图")):
        for background in (True, False):
            if kind == "main" and not background:
                continue
            prompt = _build(kind, part, background=background)
            for text in ("颜色保真", "保持参考图的色相、冷暖、明度与饱和度",
                         "不得偏黄、偏暖", "提饱和", "套滤镜", "银灰", "香槟",
                         "不得改成金黄/暖棕"):
                assert text in prompt, (kind, background, text)


def test_main_prompt_preserves_seams_stitching_and_style():
    for iron in (True, False):
        main = _build("main", "主图", iron=iron)
        for text in ("结构保真", "缝线", "绗线", "不加重、不加粗"):
            assert text in main, (iron, text)
    main = _build("main", "主图")
    for text in ("主图专项要求", "版型保持成人款", "自然下垂感",
                 "不生成参考图上看不见或不存在的细节", "光影通透自然",
                 "目标市场审美", "去除挂拍道具", "衣架", "挂钩",
                 "领标上的衣架钩", "成品中不得出现"):
        assert text in main
    assert "去除挂拍道具" not in _build("detail", "细节图")
    for kind, part in (("main", "主图"), ("detail", "细节图")):
        for iron in (True, False):
            prompt = _build(kind, part, iron=iron)
            for text in ("走线保真", "不得把暗线改成明线", "不得把车线提亮",
                         "拉链保真", "拉链外侧挡布", "拉链头/拉片上的图案",
                         "字母、数字、刻纹", "不替换成素面"):
                assert text in prompt, (kind, iron, text)


def test_main_rules_fallback_and_color_cleanliness():
    old = PROMPT.read_text(encoding="utf-8").replace("{{main}}", "")
    main = build_prompt(old, part="主图", kind="main", has_background=True, iron=True)
    detail = build_prompt(old, part="细节图", kind="detail", has_background=True, iron=True)
    assert "主图专项要求" in main
    assert "主图专项要求" not in detail
    for kind, part in (("main", "主图"), ("detail", "细节图")):
        prompt = _build(kind, part)
        assert "干净通透" in prompt
        assert "让画面发灰、发脏" in prompt


def test_brand_avoid_and_shape_reference_prompts():
    avoided = _build("detail", "细节图", brand_avoid="prompt")
    assert "品牌标志避让" in avoided
    assert "in/成品参考.jpg" not in avoided
    normal = _build("main", "主图", color="蓝色")
    assert "多色主图一致性" not in normal
    shaped = _build("main", "主图", color="蓝色", base_color="红色", shape_ref=True)
    assert "多色主图一致性" in shaped
    assert "in/版型参考.jpg" in shaped
    assert "红色" in shaped and "蓝色" in shaped
    assert "只把" in shaped or "只将" in shaped
    assert "in/成品参考.jpg" not in shaped


def test_multicolor_main_prompt_keeps_logos_and_prints_from_own_original():
    shaped = _build("main", "主图", color="藏青色", base_color="棕色", shape_ref=True)
    # 版型基准只约束版型/构图，不把主推色成品上的商标、印花复制到本颜色原图没有的位置
    for text in ("商标", "logo", "三角标", "印花", "品牌标志",
                 "禁止复制到成品上", "一律以本颜色 `in/参考图.jpg` 为准"):
        assert text in shaped, text


def test_prompt_requires_saving_final_image_to_out():
    for kind, part in (("main", "主图"), ("detail", "细节图"), ("wash", "水洗标")):
        prompt = _build(kind, part)
        assert "out/" in prompt
        assert "保存" in prompt
        assert "只返回图片链接不算完成" in prompt
        assert "禁止调用其他工具" in prompt


def test_main_prompt_requires_real_alpha_transparency_not_opaque_dark_fill():
    main = _build("main", "主图")
    for text in ("alpha=0", "不是用黑色、白色或灰色不透明底填充",
                 "不得输出全不透明的黑底/暗底图"):
        assert text in main, text
    detail = _build("detail", "细节图")
    assert "不得输出全不透明的黑底/暗底图" not in detail


def test_main_prompt_uses_real_transparent_workflow_without_conflicts():
    main = _build("main", "主图")
    for text in ('model_version: "seedream_5.5"',
                 "mediakit-cli image remove-image-background",
                 "--scene product", "--output-format png",
                 "transparent=true", "透明背景生成", "out/成品图.png",
                 "不要向该工具要求透明通道", "禁止调用其他工具",
                 "第1步成图本地路径", "上传参考图或成图"):
        assert text in main, text
    # 旧约束「禁止抠图/保存后不得抠图」与主图两步透明流程冲突，不能残留
    assert "拼接、抠图、调色" not in main
    assert "禁止抠图" not in main
    detail = _build("detail", "细节图")
    assert "mediakit-cli" not in detail and "model_version" not in detail
    assert "拼接、抠图、调色" in detail
    wash = _build("wash", "水洗标")
    assert "mediakit-cli" not in wash and "model_version" not in wash


def test_main_prompt_has_no_hanger_restore_conflict_and_stays_concise():
    main = _build("main", "主图")
    for text in ("保留挂衣钩", "保留挂钩", "恢复成原图"):
        assert text not in main, text
    # 去除挂拍道具后的补全是「不要臆造、补画」的明确例外
    assert "除上一条去除挂拍道具后的补全外" in main
    # 9850+ 字的长提示词会丢失中段约束：控制各分支长度（含主图轮廓比例/帽领约束）
    assert len(main) <= 4200
    detail = _build("detail", "细节图")
    assert len(detail) <= 4000
    assert "展示部位、主体位置与画面占比和参考图一致" in detail
    assert len(_build("wash", "水洗标")) <= 2000


def test_legacy_custom_template_canvas_rule_placeholder_is_cleared():
    """旧版自定义模板残留 {{canvas_rule}} 时不能把字面量发给模型。"""
    legacy = PROMPT.read_text(encoding="utf-8").replace("{{canvas}}", "{{canvas}}\n{{canvas_rule}}")
    for kind, part in (("main", "主图"), ("detail", "细节图"), ("wash", "水洗标")):
        prompt = build_prompt(legacy, part=part, kind=kind, has_background=True, iron=True)
        assert "{{" not in prompt, kind
