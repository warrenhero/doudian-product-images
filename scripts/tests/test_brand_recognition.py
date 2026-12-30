"""真实依赖 build_deps 的品牌识别步骤：两阶段放大识别、标注与构图框预生成。"""

import json
from datetime import time

import pytest
from PIL import Image

from pipeline import deps as deps_mod
from pipeline.config import (Config, DoubaoConfig, FeishuConfig,
                             ReferenceConfig)
from pipeline.doubao import DailyLimit
from pipeline.orchestrator import build_deps
from pipeline.select import Selection


def _time(text: str):
    hour, minute = text.split(":")
    return time(int(hour), int(minute))


def _cfg(tmp_path):
    doubao = DoubaoConfig(cli="doubao.cmd", timeout_seconds=60, occupied_retries=0,
                          occupied_retry_delay=0, kill_gui=False, kill_image="",
                          work_max_edge=2000, daily_task_limit=10)
    return Config(
        watch_root=tmp_path / "watch", staging_root=tmp_path / "staging",
        settle_seconds=0, run_window=(_time("19:00"), _time("08:00")),
        doubao=doubao,
        feishu=FeishuConfig(chat_id="", review_timeout_hours=12, expire_hours=24,
                            lark_cli="lark"),
        verify={"visual_check": False},
        reference=ReferenceConfig(enabled=False, max_images=2,
                                  archive_root=tmp_path / "ref"),
        input_dir="01_原始资料", variants=("iron",),
        prompts_root=tmp_path / "prompts")


def _product(tmp_path, size=(80, 80)):
    product = tmp_path / "watch" / "2026-12-19" / "p1"
    source = product / "01_原始资料"
    source.mkdir(parents=True)
    Image.new("RGB", size, (220, 220, 220)).save(source / "细节1.jpg")
    Image.new("RGB", size, (200, 200, 200)).save(source / "细节2.jpg")
    return product


def _deps(tmp_path):
    limit = DailyLimit(tmp_path / "daily.json", limit=20,
                       day_fn=lambda now: "20261219")
    return build_deps(_cfg(tmp_path), limit=limit)


def _scan(files):
    return json.dumps({"results": files}, ensure_ascii=False)


def _check(files):
    return json.dumps({"results": files}, ensure_ascii=False)


def test_brand_fn_scans_candidates_zooms_and_returns_hits(tmp_path, monkeypatch):
    product = _product(tmp_path)
    deps = _deps(tmp_path)
    selection = Selection(main="", details=["细节1.jpg", "细节2.jpg"], category="top")
    prompts = []
    work_dirs = []
    outputs = [
        _scan([
            {"file": "细节1.jpg", "candidates": [[0.1, 0.2, 0.3, 0.4]]},
            {"file": "细节2.jpg", "candidates": []},
        ]),
        _check([{"file": "细节1.jpg", "brand_id": "PRADA", "tiles": [1]}]),
    ]

    def fake_exec(cmd, cwd, timeout, remind, stdin_text=None, limit=None):
        prompts.append(stdin_text)
        work_dirs.append(cwd)
        return 0, outputs.pop(0)

    monkeypatch.setattr(deps_mod, "_exec_doubao", fake_exec)

    hits = deps.brand_fn(product, selection, 1)

    assert len(prompts) == 2
    assert list(hits) == ["细节1.jpg"]
    hit = hits["细节1.jpg"]
    assert hit.brand_id == "prada" and hit.brand_name == "PRADA"
    assert hit.boxes == ((0.1, 0.2, 0.3, 0.4),)
    assert set(hit.crops) == {"crop_1x1", "crop_3x4"}
    # 阶段一：整图细节预览扫描候选，不带品牌资料
    scan_prompt = prompts[0]
    assert "细节1.jpg" in scan_prompt and "in/detail-01.jpg" in scan_prompt
    assert "候选" in scan_prompt
    # 阶段二：只放大有候选的图，附带全部商标参考图与候选编号
    check_prompt = prompts[1]
    assert "细节1.jpg" in check_prompt and "in/zoom-01.jpg" in check_prompt
    assert "候选数量：1" in check_prompt
    assert "细节2.jpg" not in check_prompt
    assert "品牌ID：prada" in check_prompt
    assert "in/brand-prada-1.jpg" in check_prompt
    assert "in/brand-prada-2.jpg" in check_prompt
    assert "in/brand-prada-3.jpg" in check_prompt
    assert "无（按品牌名称识别）" not in check_prompt  # 默认 9 个都有商标图
    work = work_dirs[0]
    assert (work / "in" / "detail-01.jpg").is_file()
    assert (work / "in" / "detail-02.jpg").is_file()
    assert (work / "in" / "zoom-01.jpg").is_file()
    assert not (work / "in" / "zoom-02.jpg").exists()
    for slot in (1, 2, 3):
        assert (work / "in" / f"brand-prada-{slot}.jpg").is_file()
    # 命中后在原图上标注避让框并保存
    assert hit.marked == "marked/marked-01.jpg"
    assert (work / "marked" / "marked-01.jpg").is_file()


def test_brand_fn_uses_only_selected_candidate_boxes_for_multiple_tiles(tmp_path, monkeypatch):
    product = _product(tmp_path)
    deps = _deps(tmp_path)
    selection = Selection(main="", details=["细节1.jpg"], category="top")
    outputs = [
        _scan([{"file": "细节1.jpg", "candidates": [
            [0.05, 0.05, 0.1, 0.1], [0.4, 0.4, 0.1, 0.1], [0.8, 0.8, 0.1, 0.1]]}]),
        _check([{"file": "细节1.jpg", "brand_id": "dior", "tiles": [2, 3]}]),
    ]

    monkeypatch.setattr(deps_mod, "_exec_doubao",
                        lambda *a, **k: (0, outputs.pop(0)))

    hits = deps.brand_fn(product, selection, 1)

    hit = hits["细节1.jpg"]
    assert hit.boxes == ((0.4, 0.4, 0.1, 0.1), (0.8, 0.8, 0.1, 0.1))
    assert set(hit.crops) == {"crop_1x1", "crop_3x4"}


def test_brand_fn_skips_second_call_without_candidates(tmp_path, monkeypatch):
    product = _product(tmp_path)
    deps = _deps(tmp_path)
    selection = Selection(main="", details=["细节1.jpg", "细节2.jpg"], category="top")
    prompts = []
    outputs = [
        _scan([{"file": "细节1.jpg", "candidates": []},
               {"file": "细节2.jpg", "candidates": []}]),
    ]

    def fake_exec(cmd, cwd, timeout, remind, stdin_text=None, limit=None):
        prompts.append(stdin_text)
        return 0, outputs.pop(0)

    monkeypatch.setattr(deps_mod, "_exec_doubao", fake_exec)

    assert deps.brand_fn(product, selection, 1) == {}
    assert len(prompts) == 1


def test_brand_fn_retries_once_on_unparseable_output(tmp_path, monkeypatch):
    product = _product(tmp_path)
    deps = _deps(tmp_path)
    selection = Selection(main="", details=["细节1.jpg"], category="top")
    outputs = [
        "抱歉，我无法确定。",
        _scan([{"file": "细节1.jpg", "candidates": [[0.2, 0.2, 0.2, 0.2]]}]),
        _check([{"file": "细节1.jpg", "brand_id": "Saint Laurent",
                 "tiles": [1]}]),
    ]
    prompts = []

    def fake_exec(cmd, cwd, timeout, remind, stdin_text=None, limit=None):
        prompts.append(stdin_text)
        return 0, outputs.pop(0)

    monkeypatch.setattr(deps_mod, "_exec_doubao", fake_exec)

    hits = deps.brand_fn(product, selection, 1)

    assert len(prompts) == 3
    assert "上次输出无法解析" in prompts[1]
    assert hits["细节1.jpg"].brand_id == "ysl"
    assert hits["细节1.jpg"].boxes == ((0.2, 0.2, 0.2, 0.2),)


def test_brand_fn_raises_when_scan_output_stays_unparseable(tmp_path, monkeypatch):
    product = _product(tmp_path)
    deps = _deps(tmp_path)
    selection = Selection(main="", details=["细节1.jpg"], category="top")

    monkeypatch.setattr(deps_mod, "_exec_doubao",
                        lambda *a, **k: (0, "不是 JSON"))

    with pytest.raises(RuntimeError, match="品牌扫描结果无法解析"):
        deps.brand_fn(product, selection, 1)


def test_brand_fn_raises_when_check_output_stays_unparseable(tmp_path, monkeypatch):
    product = _product(tmp_path)
    deps = _deps(tmp_path)
    selection = Selection(main="", details=["细节1.jpg"], category="top")
    outputs = [_scan([{"file": "细节1.jpg", "candidates": [[0.2, 0.2, 0.2, 0.2]]}])]

    def fake_exec(cmd, cwd, timeout, remind, stdin_text=None, limit=None):
        return 0, outputs.pop(0) if outputs else "不是 JSON"

    monkeypatch.setattr(deps_mod, "_exec_doubao", fake_exec)

    with pytest.raises(RuntimeError, match="品牌识别结果无法解析"):
        deps.brand_fn(product, selection, 1)


def test_brand_fn_returns_empty_without_details_or_calls(tmp_path, monkeypatch):
    product = _product(tmp_path)
    deps = _deps(tmp_path)
    selection = Selection(main="m.jpg", details=[], category="top")

    def fail_exec(*a, **k):
        raise AssertionError("没有细节图时不应调用豆包")

    monkeypatch.setattr(deps_mod, "_exec_doubao", fail_exec)
    assert deps.brand_fn(product, selection, 1) == {}


def test_brand_fn_falls_back_to_brand_name_when_logo_missing(tmp_path, monkeypatch):
    product = _product(tmp_path)
    cfg = _cfg(tmp_path)
    limit = DailyLimit(tmp_path / "daily.json", limit=20,
                       day_fn=lambda now: "20261219")
    deps = build_deps(cfg, limit=limit)
    # 先初始化品牌库并加入一个没有商标图的品牌
    from pipeline import brands
    brands.add_brand(tmp_path / "brands", "NoLogoBrand")
    selection = Selection(main="", details=["细节1.jpg"], category="top")
    prompts = []
    outputs = [
        _scan([{"file": "细节1.jpg", "candidates": [[0.1, 0.1, 0.2, 0.2]]}]),
        _check([{"file": "细节1.jpg", "brand_id": "NoLogoBrand", "tiles": [1]}]),
    ]

    def fake_exec(cmd, cwd, timeout, remind, stdin_text=None, limit=None):
        prompts.append(stdin_text)
        return 0, outputs.pop(0)

    monkeypatch.setattr(deps_mod, "_exec_doubao", fake_exec)

    hits = deps.brand_fn(product, selection, 1)

    check_prompt = prompts[1]
    assert "品牌ID：nologobrand" in check_prompt
    assert "无（按品牌名称识别）" in check_prompt
    assert hits["细节1.jpg"].brand_name == "NoLogoBrand"


def test_brand_fn_retries_when_shared_service_unavailable(tmp_path, monkeypatch):
    """豆包共享服务偶发超时（code=3）属暂时故障，等待后重试，不直接判整款失败。"""
    product = _product(tmp_path)
    deps = _deps(tmp_path)
    selection = Selection(main="", details=["细节1.jpg"], category="top")
    outputs = [
        (3, "service_unavailable: 连接共享服务超时，请稍后重试"),
        (0, _scan([{"file": "细节1.jpg", "candidates": []}])),
    ]
    calls = []

    def fake_default_exec(cmd, cwd, timeout, stdin_text=None):
        calls.append(1)
        return outputs.pop(0)

    monkeypatch.setattr(deps_mod, "_default_exec", fake_default_exec)
    monkeypatch.setattr(deps_mod.time, "sleep", lambda _: None)

    assert deps.brand_fn(product, selection, 1) == {}
    assert len(calls) == 2


def test_brand_fn_reports_cli_output_when_shared_service_stays_unavailable(
        tmp_path, monkeypatch):
    product = _product(tmp_path)
    deps = _deps(tmp_path)
    selection = Selection(main="", details=["细节1.jpg"], category="top")

    monkeypatch.setattr(deps_mod, "_default_exec", lambda *a, **k: (
        3, "service_unavailable: 连接共享服务超时，请稍后重试"))
    monkeypatch.setattr(deps_mod.time, "sleep", lambda _: None)

    with pytest.raises(RuntimeError) as excinfo:
        deps.brand_fn(product, selection, 1)
    assert "品牌识别调用失败（code=3）" in str(excinfo.value)
    assert "service_unavailable" in str(excinfo.value)
