"""豆包视觉自检：解析、合入验收结论、编排器关联失败与依赖调用。"""

import json
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from pipeline import deps as deps_mod
from pipeline import verify, visual_verify
from pipeline.config import (Config, DoubaoConfig, FeishuConfig,
                             ReferenceConfig, _parse_time)
from pipeline.deps import build_deps
from pipeline.doubao import DailyLimit
from pipeline.orchestrator import Orchestrator, _reason
from pipeline.refine import RefineResult, RefinedAsset
from pipeline.select import Selection
from pipeline.verify import MetricResult, Verdict


def test_build_prompt_fills_pairs():
    template = "品类：{{category}}\n{{pairs}}"
    pairs = [{"file": "细节1.jpg", "kind": "细节图",
              "original": "in/01_orig.jpg", "generated": "in/01_gen.jpg"}]

    text = visual_verify.build_prompt(template, "top", pairs)

    assert "品类：top" in text
    assert "细节1.jpg" in text and "细节图" in text
    assert "in/01_orig.jpg" in text and "in/01_gen.jpg" in text


def test_parse_results_accepts_fenced_json_and_filters_files():
    raw = """说明文字
```json
{"results": [
  {"file": "主图.jpg", "passed": true, "issues": []},
  {"file": "细节1.jpg", "passed": false, "issues": ["一只袖子变两只"]},
  {"file": "不存在.jpg", "passed": false, "issues": ["忽略"]}
]}
```"""
    got = visual_verify.parse_results(raw, ["主图.jpg", "细节1.jpg"])

    assert got == {"细节1.jpg": ["一只袖子变两只"]}


def test_parse_results_without_valid_json_returns_empty():
    assert visual_verify.parse_results("看不清", ["主图.jpg"]) == {}
    assert visual_verify.parse_results('{"results": []}', ["主图.jpg"]) == {}


def test_with_visual_failure_marks_verdict_failed_first():
    base = Verdict(True, [MetricResult("size", 1.0, True, "1200x1200")], [], [])

    failed = verify.with_visual_failure(base, "缝线变粗")

    assert failed.passed is False
    assert failed.failed == ["visual"]
    assert _reason(failed) == "视觉自检：缝线变粗"
    assert _reason(verify.with_visual_failure(base, "")) == "全部通过"


def test_orchestrator_verify_merges_visual_failures(tmp_path):
    product = tmp_path / "产品A"
    source = product / "01_原始资料"
    source.mkdir(parents=True)
    for name in ("主图.jpg", "细节1.jpg"):
        (source / name).write_bytes(b"x")
    main_out, detail_out = tmp_path / "out_main.png", tmp_path / "out_detail.jpg"
    main_out.write_bytes(b"x")
    detail_out.write_bytes(b"x")
    selection = Selection(main="主图.jpg", details=["细节1.jpg"], category="top")
    refined = RefineResult(assets=[
        RefinedAsset(kind="main", variant="iron", path=main_out, original="主图.jpg"),
        RefinedAsset(kind="detail", variant="iron", path=detail_out, original="细节1.jpg"),
    ])

    class FakeDeps:
        verify_main_fn = staticmethod(lambda *a, **k: Verdict(True, [], [], []))
        verify_detail_fn = staticmethod(lambda *a, **k: Verdict(True, [], [], []))
        visual_verify_fn = staticmethod(
            lambda *a, **k: {"细节1.jpg": "面料平纹变斜纹"})

    orch = object.__new__(Orchestrator)
    orch.cfg = SimpleNamespace(input_dir="01_原始资料")
    orch.deps = FakeDeps()

    results = orch._verify(product, selection, refined, tmp_path / "v1", 1)

    by_name = dict(results)
    assert by_name["主图.jpg"].passed is True
    assert by_name["细节1.jpg"].passed is False
    assert by_name["细节1.jpg"].failed == ["visual"]
    assert _reason(by_name["细节1.jpg"]) == "视觉自检：面料平纹变斜纹"


def test_visual_check_prompt_requires_3x4_consistent_with_1to1():
    text = (Path(__file__).resolve().parents[2] / "assets" / "prompts"
            / "visual_check.md").read_text(encoding="utf-8")
    assert "细节图3:4" in text
    assert "1:1" in text
    assert "统一" in text
    assert "颜色" in text and "细节" in text


def test_visual_check_prompt_allows_standard_white_padding_on_3x4():
    text = (Path(__file__).resolve().parents[2] / "assets" / "prompts"
            / "visual_check.md").read_text(encoding="utf-8")
    assert "标准版式" in text
    assert "纯白留白边" in text
    assert "不算大片空白" in text


def test_visual_check_prompt_rejects_large_blank_detail_areas():
    text = (Path(__file__).resolve().parents[2] / "assets" / "prompts"
            / "visual_check.md").read_text(encoding="utf-8")
    assert "大片空白" in text
    assert "纯色条带" in text
    assert "补齐" in text


def test_orchestrator_verify_attaches_3x4_visual_failure_separately(tmp_path, monkeypatch):
    product = tmp_path / "产品A"
    source = product / "01_原始资料"
    source.mkdir(parents=True)
    (source / "细节1.jpg").write_bytes(b"x")
    detail_out, tall_out = tmp_path / "d.jpg", tmp_path / "d-3x4.jpg"
    detail_out.write_bytes(b"x")
    tall_out.write_bytes(b"x")
    selection = Selection(main="", details=["细节1.jpg"], category="top")
    refined = RefineResult(assets=[
        RefinedAsset(kind="detail", variant="iron", path=detail_out, original="细节1.jpg"),
        RefinedAsset(kind="detail3x4", variant="iron", path=tall_out,
                     original="细节1.jpg", index=1),
    ])

    class FakeDeps:
        verify_detail_fn = staticmethod(lambda *a, **k: Verdict(True, [], [], []))
        visual_verify_fn = staticmethod(
            lambda *a, **k: {"细节1.jpg（3:4）": "颜色与 1:1 不统一"})

    monkeypatch.setattr(verify, "verify_detail_3x4", lambda *a, **k: Verdict(True, [], [], []))
    orch = object.__new__(Orchestrator)
    orch.cfg = SimpleNamespace(input_dir="01_原始资料", verify={})
    orch.deps = FakeDeps()

    by_name = dict(orch._verify(product, selection, refined, tmp_path / "v1", 1))

    assert by_name["细节1.jpg"].passed is True
    assert by_name["细节1.jpg（3:4）"].passed is False
    assert by_name["细节1.jpg（3:4）"].failed == ["visual"]
    assert _reason(by_name["细节1.jpg（3:4）"]) == "视觉自检：颜色与 1:1 不统一"


def _cfg(tmp_path, visual_check=True):
    doubao = DoubaoConfig(cli="doubao.cmd", timeout_seconds=60, occupied_retries=0,
                          occupied_retry_delay=0, kill_gui=False, kill_image="",
                          work_max_edge=2000, daily_task_limit=10)
    return Config(
        watch_root=tmp_path / "watch", staging_root=tmp_path / "staging", settle_seconds=0,
        run_window=(_parse_time("19:00"), _parse_time("08:00")), doubao=doubao,
        feishu=FeishuConfig(chat_id="", review_timeout_hours=12, expire_hours=24,
                            lark_cli="lark"),
        verify={"visual_check": visual_check},
        reference=ReferenceConfig(enabled=False, max_images=2, archive_root=tmp_path / "ref"),
        input_dir="01_原始资料", variants=("iron",))


def test_deps_visual_verify_calls_doubao_and_returns_failures(tmp_path, monkeypatch):
    product = tmp_path / "watch" / "2026-12-19" / "p1"
    source = product / "01_原始资料"
    source.mkdir(parents=True)
    Image.new("RGB", (64, 64), (230, 230, 230)).save(source / "细节1.jpg")
    gen = tmp_path / "gen_detail.jpg"
    Image.new("RGB", (64, 64), (200, 210, 200)).save(gen)
    refined = RefineResult(assets=[
        RefinedAsset(kind="detail", variant="iron", path=gen, original="细节1.jpg")])
    selection = Selection(main="", details=["细节1.jpg"], category="top")
    cfg = _cfg(tmp_path)
    limit = DailyLimit(tmp_path / "daily.json", limit=5, day_fn=lambda now: "20261219")
    deps = build_deps(cfg, limit=limit)
    captured = {}

    def fake_exec(cmd, cwd, timeout, on_occupied, stdin_text=None, limit=None):
        captured["prompt"] = stdin_text
        captured["cwd"] = cwd
        return 0, json.dumps({"results": [
            {"file": "细节1.jpg", "passed": False, "issues": ["一只袖子变两只"]}]},
            ensure_ascii=False)

    monkeypatch.setattr(deps_mod, "_exec_doubao", fake_exec)

    failures = deps.visual_verify_fn(product, selection, refined,
                                     tmp_path / "vdir" / "visual_check", 1)

    assert failures == {"细节1.jpg": "一只袖子变两只"}
    assert "细节1.jpg" in captured["prompt"]
    assert (captured["cwd"] / "in" / "01_orig.jpg").is_file()
    assert (captured["cwd"] / "in" / "01_gen.jpg").is_file()


def test_deps_visual_verify_includes_detail_3x4_with_1to1_reference(tmp_path, monkeypatch):
    product = tmp_path / "watch" / "2026-12-19" / "p1"
    source = product / "01_原始资料"
    source.mkdir(parents=True)
    Image.new("RGB", (64, 64), (230, 230, 230)).save(source / "细节1.jpg")
    one = tmp_path / "gen_detail.jpg"
    tall = tmp_path / "gen_detail_3x4.jpg"
    Image.new("RGB", (64, 64), (200, 210, 200)).save(one)
    Image.new("RGB", (48, 64), (205, 210, 200)).save(tall)
    refined = RefineResult(assets=[
        RefinedAsset(kind="detail", variant="iron", path=one, original="细节1.jpg", index=1),
        RefinedAsset(kind="detail3x4", variant="iron", path=tall,
                     original="细节1.jpg", index=1),
    ])
    selection = Selection(main="", details=["细节1.jpg"], category="top")
    cfg = _cfg(tmp_path)
    limit = DailyLimit(tmp_path / "daily.json", limit=5, day_fn=lambda now: "20261219")
    deps = build_deps(cfg, limit=limit)
    captured = {}

    def fake_exec(cmd, cwd, timeout, on_occupied, stdin_text=None, limit=None):
        captured["prompt"] = stdin_text
        captured["cwd"] = cwd
        return 0, json.dumps({"results": [
            {"file": "细节1.jpg", "passed": True, "issues": []},
            {"file": "细节1.jpg（3:4）", "passed": False,
             "issues": ["3:4 成品偏黄，颜色与 1:1 不统一"]},
        ]}, ensure_ascii=False)

    monkeypatch.setattr(deps_mod, "_exec_doubao", fake_exec)

    failures = deps.visual_verify_fn(product, selection, refined,
                                     tmp_path / "vdir" / "visual_check", 1)

    assert failures == {"细节1.jpg（3:4）": "3:4 成品偏黄，颜色与 1:1 不统一"}
    prompt = captured["prompt"]
    assert "细节1.jpg（3:4）" in prompt
    assert "类型：细节图3:4" in prompt
    assert "1:1成品：" in prompt
    assert (captured["cwd"] / "in" / "02_orig.jpg").is_file()
    assert (captured["cwd"] / "in" / "02_ref.jpg").is_file()
    assert (captured["cwd"] / "in" / "02_gen.jpg").is_file()


def test_deps_visual_verify_includes_uncropped_assets(tmp_path, monkeypatch):
    product = tmp_path / "watch" / "2026-12-19" / "p1"
    source = product / "01_原始资料"
    source.mkdir(parents=True)
    Image.new("RGB", (64, 48), (230, 230, 230)).save(source / "main.jpg")
    Image.new("RGB", (48, 64), (230, 230, 230)).save(source / "d1.jpg")
    Image.new("RGB", (48, 48), (230, 230, 230)).save(source / "w1.jpg")
    main = tmp_path / "main.png"
    detail = tmp_path / "detail.jpg"
    full_main = tmp_path / "full_main.jpg"
    full_detail = tmp_path / "full_detail.jpg"
    full_wash = tmp_path / "full_wash.jpg"
    Image.new("RGB", (64, 64), (200, 210, 200)).save(main)
    Image.new("RGB", (64, 64), (200, 210, 200)).save(detail)
    Image.new("RGB", (64, 48), (200, 210, 220)).save(full_main)
    Image.new("RGB", (48, 64), (200, 210, 220)).save(full_detail)
    Image.new("RGB", (48, 48), (240, 240, 240)).save(full_wash)
    refined = RefineResult(assets=[
        RefinedAsset(kind="main", variant="iron", path=main, original="main.jpg"),
        RefinedAsset(kind="detail", variant="iron", path=detail,
                     original="d1.jpg", index=1),
        RefinedAsset(kind="uncropped", variant="iron", path=full_main,
                     original="main.jpg", purpose="main"),
        RefinedAsset(kind="uncropped", variant="iron", path=full_detail,
                     original="d1.jpg", index=1, purpose="detail"),
        RefinedAsset(kind="uncropped", variant="iron", path=full_wash,
                     original="w1.jpg", index=1, purpose="wash"),
    ])
    selection = Selection(main="main.jpg", details=["d1.jpg"], category="top",
                          purposes={"w1.jpg": "wash_label"})
    cfg = _cfg(tmp_path)
    limit = DailyLimit(tmp_path / "daily.json", limit=5, day_fn=lambda now: "20261219")
    deps = build_deps(cfg, limit=limit)
    captured = {}
    suffix = visual_verify.SUFFIX_UNCROPPED
    assert suffix == "（原图比例）"

    def fake_exec(cmd, cwd, timeout, on_occupied, stdin_text=None, limit=None):
        captured["prompt"] = stdin_text
        captured["cwd"] = cwd
        return 0, json.dumps({"results": [
            {"file": "main.jpg", "passed": True, "issues": []},
            {"file": f"main.jpg{suffix}", "passed": False, "issues": ["颜色偏黄"]},
            {"file": f"d1.jpg{suffix}", "passed": True, "issues": []},
        ]}, ensure_ascii=False)

    monkeypatch.setattr(deps_mod, "_exec_doubao", fake_exec)

    failures = deps.visual_verify_fn(product, selection, refined,
                                     tmp_path / "vdir" / "visual_check", 1)

    assert failures == {f"main.jpg{suffix}": "颜色偏黄"}
    prompt = captured["prompt"]
    assert f"main.jpg{suffix}" in prompt
    assert f"d1.jpg{suffix}" in prompt
    assert "w1.jpg" not in prompt
    assert prompt.count("类型：原图比例") == 2
    assert prompt.count("同款1:1成品：") == 2
    for index in ("01", "02", "03", "04"):
        assert (captured["cwd"] / "in" / f"{index}_orig.jpg").is_file()
        assert (captured["cwd"] / "in" / f"{index}_gen.jpg").is_file()
    for index in ("03", "04"):
        assert (captured["cwd"] / "in" / f"{index}_ref.jpg").is_file()
    assert not (captured["cwd"] / "in" / "01_ref.jpg").exists()
    assert not (captured["cwd"] / "in" / "02_ref.jpg").exists()


def test_deps_visual_verify_can_be_disabled(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, visual_check=False)
    limit = DailyLimit(tmp_path / "daily.json", limit=5, day_fn=lambda now: "20261219")
    deps = build_deps(cfg, limit=limit)

    def fail_exec(*a, **k):
        raise AssertionError("关闭视觉自检后不应调用豆包")

    monkeypatch.setattr(deps_mod, "_exec_doubao", fail_exec)

    assert deps.visual_verify_fn(SimpleNamespace(), SimpleNamespace(), RefineResult(),
                                 tmp_path / "work", 1) == {}


def test_build_prompt_marks_multicolor_main_shape_baseline():
    template = "品类：{{category}}\n{{pairs}}"
    pairs = [{"file": "蓝色.jpg", "kind": "主图", "original": "in/01_orig.jpg",
              "reference": "in/01_ref.jpg", "generated": "in/01_gen.jpg"}]
    text = visual_verify.build_prompt(template, "top", pairs)
    assert "版型基准成品：in/01_ref.jpg" in text
    assert "多色版型一致性：是" in text
    assert "1:1成品" not in text


def test_visual_check_prompt_requires_consistent_multicolor_main():
    text = (Path(__file__).resolve().parents[2] / "assets" / "prompts"
            / "visual_check.md").read_text(encoding="utf-8")
    assert "多色主图一致性" in text
    assert "版型基准成品" in text


def test_deps_visual_verify_compares_other_color_main_with_primary(tmp_path, monkeypatch):
    product = tmp_path / "watch" / "2026-12-19" / "p1"
    source = product / "01_原始资料"
    source.mkdir(parents=True)
    Image.new("RGB", (64, 64), (190, 40, 40)).save(source / "red.jpg")
    Image.new("RGB", (64, 64), (40, 70, 190)).save(source / "blue.jpg")
    red_main, blue_main = tmp_path / "main-red.png", tmp_path / "main-blue.png"
    Image.new("RGB", (64, 64), (190, 40, 40)).save(red_main)
    Image.new("RGB", (64, 64), (40, 70, 190)).save(blue_main)
    from pipeline.select import ColorGroup
    selection = Selection(
        main="", details=[], category="top", multi_color=True, primary_color="红色",
        colors=[ColorGroup("红色", "red.jpg"), ColorGroup("蓝色", "blue.jpg")])
    refined = RefineResult(assets=[
        RefinedAsset(kind="main", variant="iron", path=red_main, original="red.jpg",
                     color="红色"),
        RefinedAsset(kind="main", variant="iron", path=blue_main, original="blue.jpg",
                     color="蓝色"),
    ])
    cfg = _cfg(tmp_path)
    limit = DailyLimit(tmp_path / "daily.json", limit=5, day_fn=lambda now: "20261219")
    deps = build_deps(cfg, limit=limit)
    captured = {}

    def fake_exec(cmd, cwd, timeout, on_occupied, stdin_text=None, limit=None):
        captured["prompt"] = stdin_text
        captured["cwd"] = cwd
        return 0, json.dumps({"results": [
            {"file": "red.jpg", "passed": True, "issues": []},
            {"file": "blue.jpg", "passed": False, "issues": ["版型与主推色不一致"]},
        ]}, ensure_ascii=False)

    monkeypatch.setattr(deps_mod, "_exec_doubao", fake_exec)
    failures = deps.visual_verify_fn(product, selection, refined,
                                     tmp_path / "vdir" / "visual_check", 1)

    assert failures == {"blue.jpg": "版型与主推色不一致"}
    prompt = captured["prompt"]
    assert "red.jpg" in prompt and "blue.jpg" in prompt
    assert "版型基准成品：" in prompt
    assert "多色版型一致性：是" in prompt
    in_dir = captured["cwd"] / "in"
    assert not (in_dir / "01_ref.jpg").exists(), "主推色自身不需要版型基准"
    assert (in_dir / "02_ref.jpg").is_file(), "非主推色要附主推色成品作为版型基准"


def test_visual_check_prompt_rejects_stitch_color_and_zipper_part_changes():
    text = (Path(__file__).resolve().parents[2] / "assets" / "prompts"
            / "visual_check.md").read_text(encoding="utf-8")
    for term in ("暗线", "明线", "挡布", "拉片", "刻纹", "不替换成素面",
                 "拉链头/拉片上的原有图案", "不属于被避让的商标"):
        assert term in text, term
