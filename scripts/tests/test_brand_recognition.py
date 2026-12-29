"""真实依赖 build_deps 的品牌识别步骤：准备细节图与商标参考图、解析并回传命中。"""

import json
from types import SimpleNamespace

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
    from datetime import time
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


def _product(tmp_path):
    product = tmp_path / "watch" / "2026-12-19" / "p1"
    source = product / "01_原始资料"
    source.mkdir(parents=True)
    Image.new("RGB", (80, 80), (220, 220, 220)).save(source / "细节1.jpg")
    Image.new("RGB", (80, 80), (200, 200, 200)).save(source / "细节2.jpg")
    return product


def _deps(tmp_path):
    limit = DailyLimit(tmp_path / "daily.json", limit=20,
                       day_fn=lambda now: "20261219")
    return build_deps(_cfg(tmp_path), limit=limit)


def test_brand_fn_prepares_images_calls_doubao_and_returns_hits(tmp_path, monkeypatch):
    product = _product(tmp_path)
    deps = _deps(tmp_path)
    selection = Selection(main="", details=["细节1.jpg", "细节2.jpg"], category="top")
    captured = {}

    def fake_exec(cmd, cwd, timeout, remind, stdin_text=None, limit=None):
        captured["prompt"] = stdin_text
        captured["cwd"] = cwd
        return 0, json.dumps({"results": [
            {"file": "细节1.jpg", "brand_id": "PRADA",
             "boxes": [[0.1, 0.2, 0.3, 0.4]]},
            {"file": "细节2.jpg", "brand_id": "none", "boxes": []},
        ]}, ensure_ascii=False)

    monkeypatch.setattr(deps_mod, "_exec_doubao", fake_exec)

    hits = deps.brand_fn(product, selection, 1)

    assert list(hits) == ["细节1.jpg"]
    hit = hits["细节1.jpg"]
    assert hit.brand_id == "prada" and hit.brand_name == "PRADA"
    assert hit.boxes == ((0.1, 0.2, 0.3, 0.4),)
    prompt = captured["prompt"]
    assert "细节1.jpg" in prompt and "in/detail-01.jpg" in prompt
    assert "品牌ID：prada" in prompt
    # 每个品牌的所有商标图都导出并写入提示词
    assert "in/brand-prada-1.jpg" in prompt
    assert "in/brand-prada-2.jpg" in prompt
    assert "in/brand-prada-3.jpg" in prompt
    assert "无（按品牌名称识别）" not in prompt  # 默认 9 个都有商标图
    work = captured["cwd"]
    assert (work / "in" / "detail-01.jpg").is_file()
    assert (work / "in" / "detail-02.jpg").is_file()
    for slot in (1, 2, 3):
        assert (work / "in" / f"brand-prada-{slot}.jpg").is_file()


def test_brand_fn_retries_once_on_unparseable_output(tmp_path, monkeypatch):
    product = _product(tmp_path)
    deps = _deps(tmp_path)
    selection = Selection(main="", details=["细节1.jpg"], category="top")
    outputs = [
        "抱歉，我无法确定。",
        json.dumps({"results": [
            {"file": "细节1.jpg", "brand_id": "Saint Laurent",
             "boxes": [[0.2, 0.2, 0.2, 0.2]]}]}, ensure_ascii=False),
    ]
    prompts = []

    def fake_exec(cmd, cwd, timeout, remind, stdin_text=None, limit=None):
        prompts.append(stdin_text)
        return 0, outputs.pop(0)

    monkeypatch.setattr(deps_mod, "_exec_doubao", fake_exec)

    hits = deps.brand_fn(product, selection, 1)

    assert len(prompts) == 2
    assert hits["细节1.jpg"].brand_id == "ysl"


def test_brand_fn_raises_when_output_stays_unparseable(tmp_path, monkeypatch):
    product = _product(tmp_path)
    deps = _deps(tmp_path)
    selection = Selection(main="", details=["细节1.jpg"], category="top")

    monkeypatch.setattr(deps_mod, "_exec_doubao",
                        lambda *a, **k: (0, "不是 JSON"))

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
    captured = {}

    def fake_exec(cmd, cwd, timeout, remind, stdin_text=None, limit=None):
        captured["prompt"] = stdin_text
        return 0, json.dumps({"results": [
            {"file": "细节1.jpg", "brand_id": "NoLogoBrand", "boxes": []}]},
            ensure_ascii=False)

    monkeypatch.setattr(deps_mod, "_exec_doubao", fake_exec)

    hits = deps.brand_fn(product, selection, 1)

    assert "品牌ID：nologobrand" in captured["prompt"]
    assert "无（按品牌名称识别）" in captured["prompt"]
    assert hits["细节1.jpg"].brand_name == "NoLogoBrand"


def test_brand_fn_retries_when_shared_service_unavailable(tmp_path, monkeypatch):
    """豆包共享服务偶发超时（code=3）属暂时故障，等待后重试，不直接判整款失败。"""
    product = _product(tmp_path)
    deps = _deps(tmp_path)
    selection = Selection(main="", details=["细节1.jpg"], category="top")
    outputs = [
        (3, "service_unavailable: 连接共享服务超时，请稍后重试"),
        (0, json.dumps({"results": [
            {"file": "细节1.jpg", "brand_id": "none", "boxes": []}]},
            ensure_ascii=False)),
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
