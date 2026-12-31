from pathlib import Path

from pipeline import prompts

ROOT = Path(__file__).resolve().parents[2]


def test_visual_check_enforces_opening_state():
    text = (ROOT / "assets/prompts/visual_check.md").read_text(encoding="utf-8")
    for word in ("开合状态保真", "拉头", "拉合到领口顶部", "领口/前襟分开",
                 "不得拉开", "以本项原图为准"):
        assert word in text, word


def test_visual_check_preserves_real_detail_shadows():
    text = (ROOT / "assets/prompts/visual_check.md").read_text(encoding="utf-8")
    for word in ("细节图阴影保真", "接触阴影", "自然投影", "不得抹掉",
                 "提亮", "抹平", "参考图没有的假阴影", "不得当成",
                 "可比参考图更柔和、更浅", "passed:false"):
        assert word in text, word


def test_visual_check_enforces_soft_indoor_studio_lighting():
    text = (ROOT / "assets/prompts/visual_check.md").read_text(encoding="utf-8")
    for word in ("光影柔光棚拍", "主图与细节图都适用", "室内摄影棚大面积柔光",
                 "整体低到中等对比", "曝光适中", "亮面/受光面明显过曝",
                 "发白死白", "高光溢出", "阴影过黑、过硬、过重",
                 "强烈侧光", "聚光", "硬阴影", "高对比/HDR",
                 "压住亮面过曝", "减淡并柔化阴影", "整体光线均匀、低对比",
                 "不得借柔光把主体颜色洗浅、漂白、改材质或抹平纹理",
                 "passed:false"):
        assert word in text, word


def test_visual_check_enforces_collar_and_placket_structure_for_main_and_detail():
    text = (ROOT / "assets/prompts/visual_check.md").read_text(encoding="utf-8")
    for word in ("领口与门襟结构保真", "主图与细节图都适用", "逐边",
                 "翻折方向", "不得把左右翻领对调", "对称化",
                 "参考图领口本身左右不对称敞开的", "门襟左右搭叠方向",
                 "不得把敞开的领口或门襟合拢", "逐边按原图还原",
                 "右侧翻领被拉平"):
        assert word in text, word


def test_visual_check_symmetrizes_main_collar_but_keeps_detail_edge_by_edge():
    text = (ROOT / "assets/prompts/visual_check.md").read_text(encoding="utf-8")
    for word in ("主图在保持原领型、翻折方向与开合状态不变的前提下，允许并按要求对凌乱歪斜的领口/立领/毛领做左右对称整理",
                 "主图可把敞开领口两侧杂乱的外轮廓、毛领高度与宽度整理得协调对称",
                 "领口/立领/毛领歪斜凌乱或一侧偏高偏低偏宽偏窄/外翻过大/塌陷",
                 "领口轮廓规整对称，保持原领型与开合状态",
                 "主图把凌乱歪斜的领口/毛领整理对称规整不属于新增细节",
                 "细节图必须逐边保留参考图同侧形状",
                 "不得强行合拢或改成其他领型"):
        assert word in text, word


def test_visual_check_enforces_no_invented_labels_hardware_material_and_topstitching():
    text = (ROOT / "assets/prompts/visual_check.md").read_text(encoding="utf-8")
    for word in ("部件、五金与走线做法保真", "不得无中生有",
                 "不得出现参考图没有的领标、标签、织带、挂耳、小标、贴布",
                 "不得把衣架上的字母、logo 或品牌字样画到领口内里或衣物上",
                 "金属/树脂/尼龙", "齿距、粗细以及相对尺寸比例", "不放大、不改变材质",
                 "明线/暗线做法逐部位核对", "肩缝",
                 "不得改成暗线、藏线、消失、变淡或弱化",
                 "按原图恢复明线做法", "主图与细节图都适用"):
        assert word in text, word
    assert "不得新增或减少内里" in text
    assert "纯白" not in text and "3:4" not in text and "原图比例" not in text


def test_visual_check_enforces_cuff_and_hem_edge_finish_structure():
    text = (ROOT / "assets/prompts/visual_check.md").read_text(encoding="utf-8")
    for word in ("袖口/下摆收边结构保真", "主图与细节图都适用",
                 "收边方式（锁边、包边、卷边、折边、罗纹收口）",
                 "边缘锁边线圈/针脚", "织纹是否延伸到边缘",
                 "改成平滑折边、光面无针脚", "不得重新设计袖口/下摆",
                 "passed:false"):
        assert word in text, word


def test_visual_check_enforces_color_brightness_and_matte_or_glossy_finish():
    text = (ROOT / "assets/prompts/visual_check.md").read_text(encoding="utf-8")
    for word in ("面料光泽保真", "主图与细节图都适用", "不得压暗、加深、加对比或加重阴影",
                 "浅灰/银灰/冷灰变成深灰、炭灰、黑色", "保持原图哑光面料质感",
                 "哑光变光面/出现镜面高光/油亮", "去掉新增反光与镜面高光",
                 "光面、漆皮、缎面等有光泽材质", "不得改成哑光、磨砂或失去光泽"):
        assert word in text, word


def test_visual_check_enforces_color_fidelity():
    text = (ROOT / "assets/prompts/visual_check.md").read_text(encoding="utf-8")
    for word in ("颜色保真", "面料主体本身为准", "冷灰", "香槟", "偏黄", "偏暖",
                 "饱和度", "套滤镜", "passed:false"):
        assert word in text, word


def test_visual_check_has_severe_structure_rules_and_no_old_pairs():
    text = (ROOT / "assets/prompts/visual_check.md").read_text(encoding="utf-8")
    assert "严重结构错误" in text
    assert "一只袖子变成两只" in text
    for word in ("衣袖", "袖口", "领口", "下摆", "口袋", "拉链", "纽扣",
                 "第二个主体", "重影", "拼接", "passed:false"):
        assert word in text
    assert "3:4" not in text and "原图比例" not in text and "同款 1:1 成品" not in text
    assert "主图背景" in text and "透明" in text
    assert "纯白" not in text


def test_visual_check_rejects_uneven_or_smeared_detail_background():
    text = (ROOT / "assets/prompts/visual_check.md").read_text(encoding="utf-8")
    for word in ("背景颜色均匀", "涂抹", "笔触", "修补", "色块", "渐变", "明暗不均"):
        assert word in text, word
    assert "细节图背景" in text and "passed:false" in text


def test_visual_check_tolerates_faint_detail_background_tones():
    text = (ROOT / "assets/prompts/visual_check.md").read_text(encoding="utf-8")
    assert "肉眼能明显看出" in text
    assert "轻微到几乎看不出的明暗过渡" in text and "不算问题" in text


def test_crop_plan_prompt_requires_normalized_json_without_outpaint():
    text = (ROOT / "assets/prompts/crop_plan.md").read_text(encoding="utf-8")
    for word in ("{{kind}}", "{{image}}", "crop_1x1", "crop_3x4",
                 "只输出一个 JSON", "不扩画幅", "0", "1",
                 "直接目视", "不要编写或运行脚本"):
        assert word in text
    assert "[x, y, w, h]" in text


def test_ensure_prompts_upgrades_unmodified_official_template_but_keeps_edits(tmp_path):
    old = tmp_path / "old"
    old.mkdir()
    (old / "visual_check.md").write_text("旧规则\n", encoding="utf-8")
    root = tmp_path / "work" / "prompts"
    prompts.ensure_prompts(root, old)
    assert (root / "visual_check.md").read_text(encoding="utf-8") == "旧规则\n"

    new = tmp_path / "new"
    new.mkdir()
    (new / "visual_check.md").write_text("新规则\n", encoding="utf-8")
    prompts.ensure_prompts(root, new)
    assert (root / "visual_check.md").read_text(encoding="utf-8") == "新规则\n"

    (root / "visual_check.md").write_text("客户自定义\n", encoding="utf-8")
    newer = tmp_path / "newer"
    newer.mkdir()
    (newer / "visual_check.md").write_text("再新版\n", encoding="utf-8")
    prompts.ensure_prompts(root, newer)
    assert (root / "visual_check.md").read_text(encoding="utf-8") == "客户自定义\n"


def test_visual_check_rejects_logos_copied_from_multicolor_baseline():
    text = (ROOT / "assets/prompts/visual_check.md").read_text(encoding="utf-8")
    for word in ("三角标", "版型基准成品上有、而该项原图没有", "视为凭空新增",
                 "不得以版型基准成品为准"):
        assert word in text, word


def test_visual_check_main_removes_hanger_and_tolerates_minor_alpha_edges():
    text = (ROOT / "assets/prompts/visual_check.md").read_text(encoding="utf-8")
    for word in ("主图挂拍道具", "去除挂拍道具", "不得要求恢复挂钩",
                 "衣架上原有的品牌字母", "衣架/挂钩上的字母随挂拍道具去除",
                 "下文关于部件、字母、印花、品牌标志保真的通用要求，不适用于主图的衣架/挂钩及其上的字母",
                 "不受下文「严重结构错误」及部件保真中与原图位置、遮挡关系一致要求的约束",
                 "1～2px", "正常抗锯齿", "不算问题", "不要裁切放大", "直接输出 JSON"):
        assert word in text, word
    assert "恢复成原图中那根" not in text


def test_visual_check_checks_main_silhouette_ratio_and_hood_details():
    text = (ROOT / "assets/prompts/visual_check.md").read_text(encoding="utf-8")
    for word in ("主图整体版型比例与帽领结构", "整体长宽比例", "挂拍或自然垂挂",
                 "挂拍或垂挂保持垂挂轮廓并做左右对称整理",
                 "袖子保持参考图袖型",
                 "保持参考图整体高宽比、肩宽、衣宽与袖型外扩角度",
                 "不得把参考图本身宽短、外扩袖型的衣服整体收窄拉长",
                 "不得额外向外撑宽、压短或改成展开平铺",
                 "仍明显左右不对称", "明显未整理对称的按上文判不合格",
                 "判断衣长、下摆与袖口相对高度时严格以参考图为准",
                 "下摆本来就高于袖口末端的，成品保持同样关系不算“衣身变短、袖子过长”",
                 "帽中缝", "帽檐折边", "尖顶"):
        assert word in text, word
    assert "服装本体的整体长宽比例" in text
    assert "只允许把外展或歪斜的一侧向内收拢对齐另一侧" not in text


def test_visual_check_checks_pure_texture_macro_folds_diagonally():
    text = (ROOT / "assets/prompts/visual_check.md").read_text(encoding="utf-8")
    for word in ("纹理细节图主褶皱走向", "所有面料纹理细节图都适用",
                 "针织、罗纹、毛线", "带罗纹收边、压线、包边、缝线等结构的纹理特写",
                 "主褶皱/主折痕必须沿从左下角到右上角的斜45°方向走向布局",
                 "不能是左上到右下", "不能是水平或垂直的平行褶皱",
                 "主褶皱改为从左下角到右上角斜45度走向布局",
                 "不得因为成品主褶皱走向与参考图不同",
                 "织纹方向与连续性必须正确", "织纹必须沿布面连续贯通"):
        assert word in text, word
    # 针织、罗纹等有固定织纹方向的面料不再豁免 45° 主褶皱要求
    assert "有固定织纹方向的面料，以及带罗纹收边" not in text
    assert "普通细节图不适用本条" not in text


def test_visual_check_checks_texture_direction_and_continuity():
    text = (ROOT / "assets/prompts/visual_check.md").read_text(encoding="utf-8")
    for word in ("## 纹理走向与连续性保真", "针织/罗纹的竖向纹路",
                 "旋转、扭斜、改成斜向拉丝",
                 "把细密罗纹改成粗罗纹",
                 "不连贯、错位、断层",
                 "连续贯通",
                 "所有面料纹理细节图都适用", "针织、罗纹、毛线",
                 "带罗纹收边、压线、包边、缝线等结构的纹理特写",
                 "不得随褶皱旋转、斜切、重绘或改向",
                 "即使如此，也不得改变面料本身的织纹方向与连续性"):
        assert word in text, word


def test_main_and_outerwear_prompts_keep_hanging_silhouette_and_hood_simple():
    from pipeline import seedream
    template = (ROOT / "assets/prompts/seedream.md").read_text(encoding="utf-8")
    main = seedream.build_prompt(template, part="主图", kind="main",
                                 has_background=True, iron=True)
    for word in ("整体外轮廓高宽比与参考图一致", "挂拍或垂挂保持垂挂轮廓并做左右对称整理",
                 "保持原图外轮廓、肩宽、衣宽、袖型外扩角度与下摆位置", "不得改成展开平铺",
                 "不得额外撑宽或压短", "不新增帽中缝", "帽檐折边",
                 "保持袖子顺直贴身下垂、窄长高宽比与完整衣长",
                 "不得把袖子/袖口向外撑开、撑宽肩线衣身或缩短衣身",
                 "不得修成上窄下宽的A字摆、喇叭摆或伞摆",
                 "原图直筒窄长款保持衣身两侧基本竖直平行",
                 "原图衣身已有的刺绣字母、同色暗纹logo、织唛小标也须原位保留",
                 "不得误当白色圆点删除"):
        assert word in main, word
    assert "袖子向内收拢贴身" not in main
    outer = (ROOT / "assets/prompts/categories/outerwear.md").read_text(encoding="utf-8")
    for word in ("整体外轮廓长宽比例与参考图一致", "挂拍/垂挂外套保持原垂挂轮廓",
                 "并做左右对称整理", "只把歪斜不对称的一侧扶正对齐",
                 "参考图袖子自然贴身顺直下垂的保持贴身顺直、不向外张开",
                 "不得把贴身窄长袖型撑宽压短",
                 "兜帽/帽子的高度、宽度、外形轮廓与参考图一致", "不得新增帽中缝"):
        assert word in outer, word
    top = (ROOT / "assets/prompts/categories/top.md").read_text(encoding="utf-8")
    for word in ("保持袖子顺直贴身、衣身两侧竖直平行与窄长高宽比",
                 "不得把袖子向外撑开、撑宽肩线衣身或压短衣长",
                 "不得修成上窄下宽的A字摆、喇叭摆或伞摆",
                 "原图外扩/宽松袖型保持原外扩角度与宽度"):
        assert word in top, word
    assert "两侧袖子向内收拢对齐" not in outer


def test_visual_check_has_new_fidelity_guards():
    text = (ROOT / "assets/prompts/visual_check.md").read_text(encoding="utf-8")
    for word in ("主图临时固定物必须去除", "白色小圆点", "不得把服装原有的纽扣、按扣、铆钉、水钻、钻链、装饰珠、刺绣当别针删除",
                 "深灰/枪黑/藏青/古铜", "被提亮成亮银/浅银/发白",
                 "属于未完成主图整理", "不得只做去背景",
                 "主体轮廓明显虚化、发糊", "宽幅柔边", "去掉宽幅柔边与灰白光晕",
                 "织纹保真优先于褶皱调整", "把织纹磨平、变模糊、变平滑",
                 "不得抹平、模糊或重绘织纹", "不得超过总画幅的 1/3",
                 "主体边缘像被硬抠图",
                 "完全平整的平铺面料微距/满幅织纹特写、画面里没有任何可见主折痕",
                 "不得再旋转、翻转或重排改变角度",
                 "成品有明显主褶皱但被熨平、压平、变浅或删除",
                 "原图同色尼龙/树脂拉链（如浅米色哑光树脂链）不得改成亮银金属拉链齿或金属锁头",
                 "锁头/拉头/拉片：原图深色/哑光/同色锁头不得变成亮银",
                 "灰色罗纹下摆变成深灰/炭灰", "恢复原图罗纹/辅料的颜色、明度与材质"):
        assert word in text, word


def test_crop_prompt_limits_blank_and_forbids_upscaling_tiny_crops():
    text = (ROOT / "assets/prompts/crop_plan.md").read_text(encoding="utf-8")
    for word in ("没有识别到品牌规避时，不得选出过小的裁切框把一小块区域放大再裁",
                 "空白（纯色/透明背景区域）面积都不得超过总画幅的 1/3",
                 "也绝不在衣服主体直接贴边的那一边添加空白画布",
                 "空白桌面必须整体色调统一、光影过渡自然",
                 "不得出现生硬的纯色条带或明暗断层",
                 "以关键部件完整为优先",
                 "关键部件（领口、帽檐、帽沿、袖口、肩部）必须完整显示在画面内",
                 "不要出现缺角或被边缘切掉一部分"):
        assert word in text, word
