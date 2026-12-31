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
    assert "不要整烫、熨平、压平或抹平" in material
    assert "不旋转、不裁切、不扩画幅" in material
    assert "参考图已预先旋转" not in material
    background = _build("detail", "细节图", background=True)
    assert "背景与角落平整柔化" in background
    assert "人工特意做的折痕" not in background
    # 所有细节图都不得继承主图的“明显褶皱必须熨平”，避免主褶皱被熨平
    assert "明显的褶皱、压痕必须熨平" not in background
    assert "明显褶皱熨平" not in background
    assert "不得熨平、压平或变浅消失" in background
    assert "不要整烫、熨平、压平或抹平" in background
    assert "人工特意做的折痕" not in _build("main", "主图")


def test_detail_pure_texture_macro_folds_run_diagonally_45_degrees():
    for background in (True, False):
        for iron in (True, False):
            detail = _build("detail", "细节图", background=background, iron=iron)
            for text in ("所有纹理细节图主褶皱走向（最高优先级",
                         "主褶皱/主折痕必须沿从左下角到右上角的斜45°方向",
                         "不得左上→右下、水平或垂直",
                         "允许重排主褶皱的走向", "覆盖前文保留原图折痕",
                         "主褶皱已呈左下→右上斜45°的，保持该走向与形态原样不动",
                         "不得熨平、压平、抹平、变浅或删除",
                         "仅当参考图是完全平整的平铺面料微距/满幅织纹特写、"
                         "没有任何可见主折痕/折线/波浪起伏时",
                         "针织/罗纹等竖向织纹", "织纹必须沿布面连续贯通，不得拉丝、错位、断层",
                         "不得随褶皱旋转、斜切、重绘或改向"):
                assert text in detail, (background, iron, text)
            assert "有明显主褶皱时按下方规则调整为左下→右上45°" in detail
    main = _build("main", "主图")
    assert "所有纹理细节图主褶皱走向" not in main
    assert "斜45°" not in main


def test_detail_texture_rule_is_always_included_for_detail_images():
    # 材质不再豁免：所有细节图都必须带 45° 主褶皱与织纹方向/连续性保真要求
    for background in (True, False):
        for iron in (True, False):
            detail = _build("detail", "细节图", background=background, iron=iron)
            assert "主褶皱/主折痕必须沿从左下角到右上角的斜45°方向布局" in detail
            assert "不得随褶皱旋转、斜切、重绘或改向" in detail
            assert "织纹必须沿布面连续贯通" in detail


def test_main_hanging_garment_is_symmetrized_without_unfolding_sleeves():
    for iron in (True, False):
        main = _build("main", "主图", iron=iron)
        for text in ("挂拍或垂挂保持垂挂轮廓并做左右对称整理",
                     "保持原图外轮廓、肩宽、衣宽、袖型外扩角度与下摆位置",
                     "原图自然外扩/宽松/喇叭袖型保持原外扩角度与宽度",
                     "整体扶正不歪斜", "不得改成展开平铺",
                     "不得额外撑宽或压短",
                     "保持袖子顺直贴身下垂、窄长高宽比与完整衣长",
                     "不得把袖子/袖口向外撑开、撑宽肩线衣身或缩短衣身"):
            assert text in main, (iron, text)
        assert "袖子向内收拢贴身" not in main
        if iron:
            for text in ("必须把左右调对称", "挂拍或垂挂只纠正歪斜不对称一侧",
                         "保持原图垂挂轮廓、袖型原本角度"):
                assert text in main, text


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
    for text in ("真实接触阴影", "自然投影", "台面", "不得抹掉",
                 "无影平涂", "可适度减淡", "不得过黑、过硬或明显加重",
                 "参考图没有的暗影"):
        assert text in prompt, text
    # 主图透明底仍然不能带地面投影
    assert "地面或阴影" in _build("main", "主图")


def test_prompts_require_soft_indoor_studio_lighting():
    for kind, part in (("main", "主图"), ("detail", "细节图")):
        for background in (True, False):
            if kind == "main" and not background:
                continue
            for iron in (True, False):
                prompt = _build(kind, part, background=background, iron=iron)
                for text in ("柔光棚拍", "室内摄影棚柔光漫反射",
                             "整体低到中等对比", "亮面不过曝、保留纹理颜色",
                             "暗部阴影浅淡柔和、不过黑过硬",
                             "不用强烈侧光/聚光/硬阴影或高对比",
                             "颜色材质纹理仍按参考图保真"):
                    assert text in prompt, (kind, background, iron, text)
    main = _build("main", "主图")
    detail = _build("detail", "细节图")
    for text in ("光影柔和均匀、低对比，亮面不过曝", "细节图真实接触阴影与自然投影浅淡柔和"):
        assert text in detail, text
    assert "光影柔和均匀、低对比，亮面不过曝" in main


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


def test_prompt_keeps_collar_and_placket_edge_by_edge_for_main_and_detail():
    for kind, part in (("main", "主图"), ("detail", "细节图")):
        prompt = _build(kind, part)
        for text in ("领口与门襟逐边保真", "逐边按参考图同侧保留", "翻折方向",
                     "不得把左领与右领对调", "不得把参考图敞开的领口强行合拢",
                     "门襟的左右搭叠方向", "不得擅自合拢"):
            assert text in prompt, (kind, text)
    detail = _build("detail", "细节图")
    for text in ("细节图领口逐边保真", "不得镜像、对称化、拉平、合并或重画成其他领型",
                 "参考图领口本身左右不对称敞开的", "保持原样不对称", "不要强行整理对称"):
        assert text in detail, text
    main = _build("main", "主图")
    assert "细节图领口逐边保真" not in main


def test_main_prompt_symmetrizes_collar_while_preserving_type_and_opening_state():
    main = _build("main", "主图")
    for text in ("主图领口对称整理", "仅主图，覆盖上条对领口外形的保真限制",
                 "保持原领型（立领/翻领/毛领）、领高领宽、翻折方向与开合状态不变",
                 "把凌乱、歪斜的领口/立领/毛领整理得规整对称",
                 "左右领片与毛领的高度、宽度、外翻角度、轮廓弧线、毛量蓬松度左右一致",
                 "消除一边高一低", "单侧外翻过大、塌陷或堆叠杂乱",
                 "敞开的领口不得借此合拢", "以衣身中轴为基准",
                 "领口/立领/毛领、门襟、兜帽、口袋左右一致",
                 "衣身不一边宽一边窄、不歪斜"):
        assert text in main, text
    detail = _build("detail", "细节图")
    assert "主图领口对称整理" not in detail
    assert "细节图领口逐边保真" in detail


def test_prompt_enforces_hardware_material_and_topstitching_and_forbids_invented_labels():
    for kind, part in (("main", "主图"), ("detail", "细节图")):
        prompt = _build(kind, part)
        for text in ("不得新增参考图没有的领标、标签、织带、挂耳、小标、贴布",
                     "金属/树脂/尼龙", "齿距与大小比例", "不得放大、加粗、改细或改材质",
                     "明线/压线/绗线/肩缝明线保持明线做法", "不得改成暗线、藏线、消失或弱化",
                     "不得把暗线改成明线"):
            assert text in prompt, (kind, text)
    main = _build("main", "主图")
    for text in ("原图服装本身可见的领标", "其余暴露处按周围面料素净延续",
                 "不得把衣架上的字母/品牌字样画到衣物上"):
        assert text in main, text


def test_prompt_preserves_color_brightness_and_matte_or_glossy_finish():
    for kind, part in (("main", "主图"), ("detail", "细节图")):
        prompt = _build(kind, part)
        for text in ("不得整体压暗、加深、变深灰/炭灰/黑色",
                     "不得提亮、偏黄、偏暖、偏棕、提饱和、加对比度或套滤镜",
                     "不得为了立体感/高级感加深颜色或加重阴影",
                     "中性色不得改成深灰/黑",
                     "面料光泽保真", "哑光面料保持哑光柔和漫反射",
                     "不得变成光面、油亮、塑料感或出现镜面高光/强烈反光",
                     "光面/漆皮/缎面保持原有光泽与反射",
                     "不得新增高光、提亮反光或抛光褶皱"):
            assert text in prompt, (kind, text)


def test_prompt_enforces_color_fidelity():
    for kind, part in (("main", "主图"), ("detail", "细节图")):
        for background in (True, False):
            if kind == "main" and not background:
                continue
            prompt = _build(kind, part, background=background)
            for text in ("颜色保真", "保持参考图的色相、冷暖、明度与饱和度",
                         "不得偏黄、偏暖", "提饱和", "套滤镜", "银灰", "香槟",
                         "不得改成深灰/黑或金黄/暖棕"):
                assert text in prompt, (kind, background, text)


def test_prompt_preserves_cuff_and_hem_edge_finish_design():
    for kind, part in (("main", "主图"), ("detail", "细节图")):
        for background in (True, False):
            if kind == "main" and not background:
                continue
            for iron in (True, False):
                prompt = _build(kind, part, background=background, iron=iron)
                for text in ("袖口/下摆收边保真", "收边方式（锁边/包边/卷边/折边/罗纹收口）",
                             "锁边线圈针脚", "边缘轮廓与织纹延伸",
                             "不得改成平滑折边或光面无针脚", "不得抹平边缘罗纹"):
                    assert text in prompt, (kind, background, iron, text)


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
    # 过长的提示词会丢失中段约束：控制各分支长度（新增拉链锁头/罗纹辅料颜色材质保真后适度放宽）
    assert len(main) <= 6000
    detail = _build("detail", "细节图")
    assert len(detail) <= 4900
    assert "展示部位、主体位置与画面占比和参考图一致" in detail
    assert len(_build("wash", "水洗标")) <= 2000


def test_legacy_custom_template_canvas_rule_placeholder_is_cleared():
    """旧版自定义模板残留 {{canvas_rule}} 时不能把字面量发给模型。"""
    legacy = PROMPT.read_text(encoding="utf-8").replace("{{canvas}}", "{{canvas}}\n{{canvas_rule}}")
    for kind, part in (("main", "主图"), ("detail", "细节图"), ("wash", "水洗标")):
        prompt = build_prompt(legacy, part=part, kind=kind, has_background=True, iron=True)
        assert "{{" not in prompt, kind


def test_main_prompt_removes_pins_and_keeps_zipper_color_and_edges_sharp():
    main = _build("main", "主图")
    for text in ("去除临时固定物", "别针、珠针、定型针、白色小圆点",
                 "不得误删纽扣", "水钻", "钻链",
                 "深灰、枪黑、藏青、古铜", "不得提亮成亮银、浅银或发白",
                 "银色不得变黑或变金", "拉链布带/挡布颜色不变",
                 "主体轮廓清晰锐利不虚化", "不得只去背景而原样照搬歪斜版型",
                 "保持参考图原始取景范围与主体占画面的自然比例"):
        assert text in main, text
    assert "去除临时固定物" not in _build("detail", "细节图")


def test_texture_prompt_prioritizes_weave_fidelity_over_fold_rotation():
    for background in (True, False):
        detail = _build("detail", "细节图", background=background)
        for text in ("织纹保真高于褶皱调整", "平铺面料微距",
                     "完全平整", "没有任何可见主折痕/折线/波浪起伏",
                     "只要能看到明显主折痕/隆起/波浪，就按上述规则调整走向",
                     "优先保留织纹，仅调整主褶走向与立体形态",
                     "不得把斜纹重绘成平纹/针织", "不得把细密织纹磨平、变模糊或变成粗纹"):
            assert text in detail, (background, text)
