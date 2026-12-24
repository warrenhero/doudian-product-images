import json
from pathlib import Path

from PIL import Image

from pipeline import verify, visual_verify

ROOT = Path(__file__).resolve().parents[2]


def test_parse_results_strict_none_for_unparseable_or_missing_file():
    passed = json.dumps({"results": [{"file": "a.jpg", "passed": True, "issues": []}]})
    assert visual_verify.parse_results(passed, ["a.jpg"]) == {}
    assert visual_verify.parse_results("不是JSON", ["a.jpg"]) is None
    assert visual_verify.parse_results('{"results": []}', ["a.jpg"]) is None
    assert visual_verify.parse_results(
        json.dumps({"results": [{"file": "a.jpg", "passed": "yes"}]}), ["a.jpg"]) is None


def test_parse_results_returns_failures():
    raw = "```json\n" + json.dumps({"results": [
        {"file": "a.jpg", "passed": False, "issues": ["一只袖子变成两只"]}]}) + "\n```"
    assert visual_verify.parse_results(raw, ["a.jpg"]) == {"a.jpg": ["一只袖子变成两只"]}


def test_parse_results_handles_str_issues_and_missing_issues():
    raw = json.dumps({"results": [
        {"file": "a.jpg", "passed": False, "issues": "袖口复制"},
        {"file": "b.jpg", "passed": False},
    ]})
    got = visual_verify.parse_results(raw, ["a.jpg", "b.jpg"])
    assert got["a.jpg"] == ["袖口复制"]
    assert got["b.jpg"] and isinstance(got["b.jpg"], list)


def test_build_prompt_original_only_and_marks_multicolor_baseline():
    template = (ROOT / "assets/prompts/visual_check.md").read_text(encoding="utf-8")
    prompt = visual_verify.build_prompt(template, "top", [{
        "file": "蓝.jpg", "kind": "主图", "original": "in/01_orig.jpg",
        "generated": "in/01_gen.jpg", "reference": "in/01_ref.jpg"}])
    assert "版型基准成品" in prompt and "版型基准成品：in/01_ref.jpg" in prompt
    assert "多色版型一致性" in prompt
    assert "不得从版型基准成品复制" in prompt
    assert "商标" in prompt and "三角标" in prompt
    assert "3:4" not in prompt


def test_build_prompt_brand_avoid_note():
    template = "{{category}}\n{{pairs}}"
    prompt = visual_verify.build_prompt(template, "top", [{
        "file": "d.jpg", "kind": "细节图", "original": "in/01_orig.jpg",
        "generated": "in/01_gen.jpg", "brand_avoid": True}])
    assert "品牌标志避让" in prompt


def test_prepare_pair_writes_three_images_when_reference_given(tmp_path):
    orig, gen, ref = tmp_path / "o.jpg", tmp_path / "g.jpg", tmp_path / "r.jpg"
    for p in (orig, gen, ref):
        Image.new("RGB", (2000, 1500), "white").save(p)
    rels = visual_verify.prepare_pair(orig, gen, tmp_path / "work" / "in",
                                      1, reference=ref)
    assert rels == ("in/01_orig.jpg", "in/01_gen.jpg", "in/01_ref.jpg")
    with Image.open(tmp_path / "work" / rels[1]) as img:
        assert max(img.size) == 1280


def test_with_visual_failure_marks_verdict_failed_first():
    base = verify.Verdict(True, [verify.MetricResult("size", 1.0, True, "1200x1200")], [], [])
    failed = verify.with_visual_failure(base, "缝线变粗")
    assert failed.passed is False
    assert failed.failed == ["visual"]
