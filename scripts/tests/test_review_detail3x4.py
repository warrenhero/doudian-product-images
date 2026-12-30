"""审核页细节图：展示抖音排版成品 3:4，单版本时不渲染不可取消的假复选控件。"""

import json
import os
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageDraw

from pipeline import state
from pipeline.review_dashboard import build_manifest, media_path
from pipeline.select import Selection
from pipeline.store import Store, Task


def _cfg(tmp_path):
    return SimpleNamespace(
        staging_root=tmp_path / "staging", input_dir="", variants=("iron",),
        review=SimpleNamespace(auto_archive=False, enabled=False),
        console=SimpleNamespace(enabled=False))


def _vdir(tmp_path):
    return tmp_path / "staging" / "20261219" / "p1" / "v1"


def _img(path, size, color=(180, 190, 200)):
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color)
    ImageDraw.Draw(img).rectangle((0, 0, size[0] // 2, size[1] // 2), fill=(120, 160, 210))
    img.save(path, "JPEG", quality=95)
    return path


def test_manifest_includes_detail_3x4_and_media_route(tmp_path):
    product = tmp_path / "20261219" / "p1"
    vdir = _vdir(tmp_path)
    layout = _img(vdir / "layout" / "细节图-1-成品图.jpg", (120, 120))
    out = _img(vdir / "detail3x4" / "细节图-1-成品图.jpg", (90, 120),
               color=(150, 170, 210))
    store = Store(tmp_path / "db.sqlite")
    store.init()
    store.upsert_task(Task("t1", "p1", str(product), state.AWAITING_REVIEW, 1, "fp",
                           0.0, review_round=1))
    selection = Selection(main="main.jpg", details=["d.jpg"])
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": asdict(selection)}), 1.0)
    try:
        data = build_manifest(_cfg(tmp_path), store, store.get_task("t1"),
                              {"token": "tok", "round": 1})
        task = store.get_task("t1")
    finally:
        store.close()

    card = next(c for c in data["groups"] if c["kind"] == "detail")
    item = card["items"][0]
    assert item["layout"]["thumb"].startswith("/media/tok/layout/")
    assert item["layout3x4"]["thumb"].startswith("/media/tok/detail3x4/")
    with Image.open(out) as img:
        assert img.size == (90, 120)
    assert media_path(_cfg(tmp_path), task, "detail3x4", out.name) == out

    # 排版源更新不会重裁已有的 3:4 成品（3:4 由 Seedream 同次生成，不是裁切派生）
    before = out.read_bytes()
    newer = _img(vdir / "layout" / "细节图-1-成品图.jpg", (200, 200),
                 color=(180, 60, 60))
    stamp = out.stat().st_mtime + 5
    os.utime(newer, (stamp, stamp))
    store = Store(tmp_path / "db.sqlite")
    try:
        data = build_manifest(_cfg(tmp_path), store, store.get_task("t1"),
                              {"token": "tok", "round": 1})
    finally:
        store.close()
    item = next(c for c in data["groups"] if c["kind"] == "detail")["items"][0]
    assert item["layout3x4"]
    assert out.read_bytes() == before
    with Image.open(out) as img:
        assert img.size == (90, 120)


def test_manifest_detail_3x4_missing_returns_none_without_crop(tmp_path):
    product = tmp_path / "20261219" / "p1"
    vdir = _vdir(tmp_path)
    _img(vdir / "layout" / "细节图-1-成品图.jpg", (120, 120))
    store = Store(tmp_path / "db.sqlite")
    store.init()
    store.upsert_task(Task("t1", "p1", str(product), state.AWAITING_REVIEW, 1, "fp",
                           0.0, review_round=1))
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": asdict(Selection(main="main.jpg",
                                                     details=["d.jpg"]))}), 1.0)
    try:
        data = build_manifest(_cfg(tmp_path), store, store.get_task("t1"),
                              {"token": "tok", "round": 1})
    finally:
        store.close()
    item = next(c for c in data["groups"] if c["kind"] == "detail")["items"][0]
    assert item["layout3x4"] is None
    assert not (vdir / "detail3x4" / "细节图-1-成品图.jpg").exists()


def test_review_js_shows_detail_3x4_and_static_single_version():
    js = (Path(__file__).resolve().parents[1] / "pipeline" / "static" /
          "review.js").read_text(encoding="utf-8")
    assert "it.layout3x4" in js
    assert "it.layout3x4 || it.main3x4" in js
    assert "成品图·3:4" in js
    assert "fixed-version" in js
    assert "g.items.length === 1" in js
    assert "fixed.dataset.variant" in js
