"""同款内并发生图：并发上限、结果顺序、失败隔离与占用串行重试。"""

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from pipeline import refine
from pipeline.refine import refine_product
from pipeline.select import Selection

IRON = "成品图"


@pytest.fixture(autouse=True)
def _fast_images(monkeypatch):
    """小画布 + 桩掉构图/软键，测试只关注并发与顺序。"""
    monkeypatch.setattr(refine, "MAIN_CANVAS", (64, 64))
    monkeypatch.setattr(refine, "DETAIL_SIZE", (64, 64))
    monkeypatch.setattr(refine, "DETAIL_3X4_SIZE", (48, 64))
    monkeypatch.setattr(refine, "_fit_detail", lambda img: img)
    monkeypatch.setattr(
        refine, "normalize_composition",
        lambda rgba, canvas, height_range: rgba.convert("RGBA"))
    monkeypatch.setattr(refine.softkey, "to_rgba", lambda img: img.convert("RGBA"))
    monkeypatch.setattr(
        refine.ImageOps, "fit", lambda img, size, method=None, **kwargs: img)


def _selection(details, wash=()):
    return Selection(
        main="main.jpg",
        details=list(details),
        has_background={name: True for name in details},
        purposes={name: "wash_label" for name in wash},
    )


def _cfg(parallel):
    return SimpleNamespace(work_max_edge=2000, parallel_tasks=parallel)


def _product(work_dir, tag):
    path = Path(work_dir) / f"product-{tag}.png"
    Image.new("RGB", (16, 16), (200, 200, 200)).save(path)
    return path


def _detail_pair(work_dir, tag):
    """细节图一次生成的两张成品：1:1 与 3:4 都按测试规格产出。"""
    base = Path(work_dir) / "seedream" / tag / "out"
    base.mkdir(parents=True, exist_ok=True)
    square = base / "square.jpg"
    tall = base / "tall.jpg"
    Image.new("RGB", refine.DETAIL_SIZE, (200, 200, 200)).save(square, "JPEG")
    Image.new("RGB", refine.DETAIL_3X4_SIZE, (200, 200, 200)).save(tall, "JPEG")
    return square, tall


def _refine(tmp_path, monkeypatch, selection, cfg, fake, progress=None, reuse=False):
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "seedream.md").write_text(
        "{{part}} {{color}} {{background}} {{iron}}\n"
        "<!-- wash:begin -->{{part}} {{color}} {{canvas}}\n"
        "{{background}}<!-- wash:end -->",
        encoding="utf-8")
    monkeypatch.setattr(refine.seedream, "generate", fake)
    monkeypatch.setattr(refine.seedream, "generate_detail_pair", fake)
    return refine_product(
        tmp_path, selection, tmp_path / "work", cfg, {},
        run_fn=lambda *_args, **_kwargs: None, variants=("iron",),
        prompts_root=prompts, progress=progress, reuse=reuse)


def test_parallel_limit_caps_running_jobs(tmp_path, monkeypatch):
    """同时运行的作业数不超过 parallel_tasks，作业足够时用满上限。"""
    state = {"active": 0, "peak": 0}
    lock = threading.Lock()
    arrived = threading.Event()

    def fake(original, work_dir, prompt, cfg, run_fn, tag, max_edge=4000, rotate=0.0):
        with lock:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            if state["active"] >= 2:
                arrived.set()
        try:
            arrived.wait(timeout=2.0)
            time.sleep(0.05)
            return _detail_pair(work_dir, tag) if tag.startswith("detail") else _product(work_dir, tag)
        finally:
            with lock:
                state["active"] -= 1

    result = _refine(
        tmp_path, monkeypatch,
        _selection(["d1.jpg", "d2.jpg", "d3.jpg", "d4.jpg"]),
        _cfg(2), fake)

    assert result.failures == []
    assert state["peak"] == 2


def test_results_keep_declaration_order_when_completion_shuffles(tmp_path, monkeypatch):
    """完成顺序打乱时，assets/failures 仍按主图、细节图、水洗标的声明顺序收集。"""
    delays = {
        "main-single-iron": 0.25,
        "detail-1-iron": 0.01,
        "detail-2-iron": 0.06,
        "wash-1-iron": 0.12,
    }
    failed = {"main-single-iron", "detail-1-iron"}
    completion = []
    lock = threading.Lock()

    def fake(original, work_dir, prompt, cfg, run_fn, tag, max_edge=4000, rotate=0.0):
        time.sleep(delays[tag])
        with lock:
            completion.append(tag)
        if tag in failed:
            raise RuntimeError(f"boom-{tag}")
        return _detail_pair(work_dir, tag) if tag.startswith("detail") else _product(work_dir, tag)

    result = _refine(
        tmp_path, monkeypatch,
        _selection(["d1.jpg", "d2.jpg"], wash=["w1.jpg"]),
        _cfg(3), fake)

    declaration = ["main-single-iron", "detail-1-iron", "detail-2-iron", "wash-1-iron"]
    assert completion != declaration  # 完成顺序确实被打乱
    assert [(item["file"], item["variant"]) for item in result.failures] == [
        ("main.jpg", "iron"), ("d1.jpg", "iron")]
    assert [asset.path.name for asset in result.assets] == [
        f"细节图-2-{IRON}.jpg", f"细节图-2-{IRON}-3x4.jpg",
        f"水洗标-1-{IRON}.jpg"]


def test_one_job_failure_does_not_affect_others(tmp_path, monkeypatch):
    """单作业异常只记该图失败，其余图照常产出。"""

    def fake(original, work_dir, prompt, cfg, run_fn, tag, max_edge=4000, rotate=0.0):
        if tag == "detail-1-iron":
            raise RuntimeError("boom")
        return _detail_pair(work_dir, tag) if tag.startswith("detail") else _product(work_dir, tag)

    result = _refine(
        tmp_path, monkeypatch,
        _selection(["bad.jpg", "good.jpg"]),
        _cfg(2), fake)

    assert result.failures == [{
        "file": "bad.jpg", "variant": "iron", "reason": "细节图生成失败：boom"}]
    names = [asset.path.name for asset in result.assets]
    assert f"主图-{IRON}.png" in names
    assert f"细节图-2-{IRON}.jpg" in names
    assert f"细节图-2-{IRON}-3x4.jpg" in names
    assert f"细节图-1-{IRON}.jpg" not in names
    assert f"细节图-1-{IRON}-3x4.jpg" not in names


def test_occupied_failures_are_retried_serially(tmp_path, monkeypatch):
    """首次占用失败后串行重试一次；成功不计失败，进度也不重复计数。"""
    attempts = {}
    lock = threading.Lock()
    retry_state = {"active": 0, "peak": 0}
    progress_calls = []

    def fake(original, work_dir, prompt, cfg, run_fn, tag, max_edge=4000, rotate=0.0):
        with lock:
            attempts[tag] = attempts.get(tag, 0) + 1
            attempt = attempts[tag]
            if attempt > 1:
                retry_state["active"] += 1
                retry_state["peak"] = max(retry_state["peak"],
                                          retry_state["active"])
        try:
            if attempt == 1:
                time.sleep(0.05)  # 让两个首次尝试在池内重叠
                raise RuntimeError("Seedream 失败（occupied）")
            return _detail_pair(work_dir, tag) if tag.startswith("detail") else _product(work_dir, tag)
        finally:
            if attempt > 1:
                with lock:
                    retry_state["active"] -= 1

    def progress(done, total, current):
        with lock:
            progress_calls.append((done, total, current))

    result = _refine(
        tmp_path, monkeypatch,
        _selection(["d1.jpg"]),
        _cfg(2), fake, progress=progress)

    assert result.failures == []
    names = [asset.path.name for asset in result.assets]
    assert f"主图-{IRON}.png" in names
    assert f"细节图-1-{IRON}.jpg" in names
    assert f"细节图-1-{IRON}-3x4.jpg" in names
    assert attempts == {"main-single-iron": 2, "detail-1-iron": 2}
    assert retry_state["peak"] == 1  # 重试阶段串行
    assert max(done for done, _total, _current in progress_calls) == 2
    assert progress_calls[-1][0] == 2


def test_daily_limit_stops_the_whole_product(tmp_path, monkeypatch):
    """出图上限不是单张图的毛病：必须整款中止并抛 DailyLimitReached，不能记成图失败。"""
    started = []
    lock = threading.Lock()

    def fake(original, work_dir, prompt, cfg, run_fn, tag, max_edge=4000, rotate=0.0):
        with lock:
            started.append(tag)
        raise refine.DailyLimitReached("上限")

    with pytest.raises(refine.DailyLimitReached):
        _refine(tmp_path, monkeypatch, _selection(["d1.jpg", "d2.jpg"]), _cfg(1), fake)

    assert started == ["main-single-iron"]  # 后面的图没有再开始
