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
                 "passed:false"):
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
                 "不得为了左右对称把袖子向外展开", "展开袖子或撑宽衣身",
                 "帽中缝", "帽檐折边", "尖顶", "只有在参考图本身是正面平铺时才允许"):
        assert word in text, word
    assert "服装本体的整体长宽比例" in text


def test_main_and_outerwear_prompts_keep_hanging_silhouette_and_hood_simple():
    from pipeline import seedream
    template = (ROOT / "assets/prompts/seedream.md").read_text(encoding="utf-8")
    main = seedream.build_prompt(template, part="主图", kind="main",
                                 has_background=True, iron=True)
    for word in ("整体外轮廓高宽比与参考图一致", "挂拍或垂挂保留垂挂轮廓",
                 "不得为对称改成展开平铺", "不新增帽中缝", "帽檐折边"):
        assert word in main, word
    assert "仅参考图正面平铺时" in main
    outer = (ROOT / "assets/prompts/categories/outerwear.md").read_text(encoding="utf-8")
    for word in ("整体外轮廓长宽比例与参考图一致", "挂拍/垂挂外套保持垂挂轮廓",
                 "兜帽/帽子的高度、宽度、外形轮廓与参考图一致", "不得新增帽中缝"):
        assert word in outer, word
