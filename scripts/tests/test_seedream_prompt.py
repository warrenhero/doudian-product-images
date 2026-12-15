from pathlib import Path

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
    assert "4000×4000" in _build("main", "主图")
    assert "6000×4000" in _build("detail", "细节图")
    assert "1200×1200" in _build("wash", "水洗标")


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


def test_detail_prompt_keeps_only_prominent_folds():
    """材质细节特写只留最突出的褶皱，背景与边角做平整美化；主图不适用。"""
    iron = _build("detail", "细节图")
    assert "只保留最突出的一两处自然褶皱" in iron
    assert "背景、画面边缘和不重要的角落做平整、柔化处理" in iron
    assert "褶皱只留最突出的" not in _build("main", "主图")


def test_faith_detail_prompt_keeps_folds():
    """保真版的细节图不能顺手熨平衣物本身的褶皱。"""
    faith = _build("detail", "细节图", iron=False)
    assert "衣物本身的褶皱保持参考图原样" in faith
    assert "只保留最突出" not in faith


def test_color_cleanliness_in_all_prompts():
    """所有图都要颜色干净通透，不许加显脏的对比色。"""
    for kind, part in (("main", "主图"), ("detail", "细节图")):
        prompt = _build(kind, part)
        assert "干净通透" in prompt
        assert "让画面发灰、发脏" in prompt
