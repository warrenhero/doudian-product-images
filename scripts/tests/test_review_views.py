"""逐图审核四图展示：原图 / 成品图·原比例 / 成品图·1:1 / 成品图·3:4。"""

import json
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from pipeline import state
from pipeline.review_dashboard import build_manifest, media_path
from pipeline.select import Selection
from pipeline.store import Store, Task

BASE = Path(__file__).resolve().parents[1] / "pipeline"


def _cfg(tmp_path):
    return SimpleNamespace(
        staging_root=tmp_path / "staging", input_dir="", variants=("iron",),
        review=SimpleNamespace(auto_archive=False, enabled=False),
        console=SimpleNamespace(enabled=False))


def _img(path, size=(120, 120), color=(180, 190, 200)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path)
    return path


def _manifest(tmp_path):
    product = tmp_path / "20261219" / "p1"
    vdir = tmp_path / "staging" / "20261219" / "p1" / "v1"
    store = Store(tmp_path / "db.sqlite")
    store.init()
    store.upsert_task(Task("t1", "p1", str(product), state.AWAITING_REVIEW, 1,
                           "fp", 0.0, review_round=1))
    selection = Selection(main="main.jpg", details=["d.jpg"])
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": asdict(selection)}), 1.0)
    try:
        data = build_manifest(_cfg(tmp_path), store, store.get_task("t1"),
                              {"token": "tok", "round": 1})
        task = store.get_task("t1")
    finally:
        store.close()
    return data, task, vdir


def test_manifest_exposes_uncropped_for_main_and_detail(tmp_path):
    vdir = tmp_path / "staging" / "20261219" / "p1" / "v1"
    _img(vdir / "uncropped" / "main.png", (160, 120))
    _img(vdir / "uncropped" / "d.jpg", (120, 120))

    data, task, _ = _manifest(tmp_path)

    main_card = next(c for c in data["groups"] if c["kind"] == "main")
    detail_card = next(c for c in data["groups"] if c["kind"] == "detail")
    assert main_card["uncropped"]["thumb"].startswith("/media/tok/uncropped/main.png")
    assert detail_card["uncropped"]["thumb"].startswith("/media/tok/uncropped/d.jpg")
    assert media_path(_cfg(tmp_path), task, "uncropped", "main.png") == \
        vdir / "uncropped" / "main.png"
    assert media_path(_cfg(tmp_path), task, "uncropped", "d.jpg") == \
        vdir / "uncropped" / "d.jpg"


def test_review_page_shows_four_views_and_prefers_douyin_layout():
    js = (BASE / "static" / "review.js").read_text(encoding="utf-8")
    html = (BASE / "review_ui.html").read_text(encoding="utf-8")
    css = (BASE / "static" / "review.css").read_text(encoding="utf-8")

    assert "成品图·原比例" in js
    assert "成品图·1:1" in js
    assert "成品图·3:4" in js
    # 1:1、3:4 优先展示抖音排版，缺失时回退到普通成品
    assert "it.layout || it.refined" in js
    assert "it.layout3x4 || it.main3x4" in js
    # 弹窗左右键翻页
    assert "ArrowLeft" in js and "ArrowRight" in js
    assert 'id="modal-prev"' in html and 'id="modal-next"' in html
    assert ".modal .nav" in css
