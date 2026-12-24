import json
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from pipeline import staging, state
from pipeline.review_dashboard import build_manifest, media_path
from pipeline.select import Selection
from pipeline.store import Store, Task

ROOT = Path(__file__).resolve().parents[2]


def test_required_finals_skips_failed_and_crop_failed_keys():
    sel = Selection(main="main.jpg", details=["d1.jpg", "d2.jpg"],
                    purposes={"w.jpg": "wash_label"})
    required = staging.required_finals(
        sel, ("iron",), failed_keys={"main", "detail:1"},
        crop_failed_keys={"detail:2", "wash:1"})
    assert not any(r.startswith(("主图/", "主图3x4/", "白底图/", "规格图/",
                                 "细节图/", "水洗标/")) for r in required)
    assert "00_新建文件夹/d2.jpg" in required and "00_新建文件夹/w.jpg" in required
    assert "00_新建文件夹/main.png" not in required and "00_新建文件夹/d1.jpg" not in required


def test_archive_finals_copies_main3x4_directly(tmp_path):
    vdir = tmp_path / "v1"
    (vdir / "refined").mkdir(parents=True)
    (vdir / "refined" / "main3x4").mkdir(parents=True)
    Image.new("RGBA", (120, 120), (255, 0, 0, 255)).save(vdir / "refined" / "主图-成品图.png")
    Image.new("RGBA", (90, 120), (0, 0, 255, 255)).save(
        vdir / "refined" / "main3x4" / "主图-成品图.png")
    product = tmp_path / "p"
    sel = Selection(main="main.jpg", details=[])
    staging.archive_finals(vdir, product, tmp_path / "backup", sel, {}, ("iron",))
    dst = product / "03_成图/主图3x4/01_主图.png"
    with Image.open(dst) as img:
        assert img.getpixel((45, 60))[:3] == (0, 0, 255)


def test_manifest_reads_main3x4_and_failure_reason(tmp_path):
    product = tmp_path / "20261219" / "p1"
    vdir = tmp_path / "staging/20261219/p1/v1"
    (vdir / "refined").mkdir(parents=True)
    Image.new("RGBA", (1200, 1200), (0, 0, 0, 0)).save(vdir / "refined/主图-成品图.png")
    (vdir / "refined/main3x4").mkdir(parents=True)
    Image.new("RGBA", (900, 1200), (0, 0, 0, 0)).save(
        vdir / "refined/main3x4/主图-成品图.png")
    (vdir / "failures.json").write_text(json.dumps([{
        "file": "d.jpg", "variant": "iron", "key": "detail:1",
        "stage": "generate", "reason": "一只衣袖变成两只", "attempts": 4}],
        ensure_ascii=False), encoding="utf-8")
    store = Store(tmp_path / "db.sqlite")
    store.init()
    store.upsert_task(Task("t1", "p1", str(product), state.AWAITING_REVIEW, 1, "fp", 0.0,
                           review_round=1))
    sel = Selection(main="main.jpg", details=["d.jpg"])
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": sel.__dict__}), 1.0)
    cfg = SimpleNamespace(staging_root=tmp_path / "staging", input_dir="",
                          variants=("iron",),
                          review=SimpleNamespace(auto_archive=False, enabled=False),
                          console=SimpleNamespace(enabled=False))
    try:
        data = build_manifest(cfg, store, store.get_task("t1"), {"token": "t", "round": 1})
        task = store.get_task("t1")
    finally:
        store.close()
    main_card = next(c for c in data["groups"] if c["kind"] == "main")
    assert main_card["items"][0]["main3x4"]["thumb"].startswith("/media/t/main3x4/")
    detail_card = next(c for c in data["groups"] if c["kind"] == "detail")
    assert detail_card["failure"] == "一只衣袖变成两只"
    assert detail_card["items"][0]["failure"] == "一只衣袖变成两只"
    assert media_path(cfg, task, "main3x4", "主图-成品图.png") == \
        vdir / "refined/main3x4/主图-成品图.png"


def test_failure_map_includes_attempt_history(tmp_path):
    from pipeline.review_dashboard import _failure_map

    vdir = tmp_path / "v"
    vdir.mkdir()
    (vdir / "failures.json").write_text(json.dumps([{
        "file": "m.jpg", "variant": "iron", "key": "main", "stage": "generate",
        "reason": "袖口复制", "attempts": 4,
        "attempt_reasons": ["整体亮度：均值 20.0", "袖口复制"]}],
        ensure_ascii=False), encoding="utf-8")

    reason = _failure_map(vdir)[("main", "iron")]

    assert "袖口复制" in reason and "整体亮度" in reason


def test_review_js_shows_failure_hint_instead_of_generic_empty():
    js = (ROOT / "scripts/pipeline/static/review.js").read_text(encoding="utf-8")
    assert "hint || '暂无'" in js
    assert "it.failure || g.failure" in js
