"""去重准确性：模型判定的重复图必须通过图像相似度复核，不同角度/颜色不能被误删。"""

from __future__ import annotations

import json
from types import SimpleNamespace

from PIL import Image, ImageDraw, ImageEnhance

from pipeline import classify, deps as deps_mod
from pipeline.config import IntakeConfig
from pipeline.doubao import DailyLimit
from pipeline.orchestrator import build_deps
from pipeline.select import Selection


def _garment(color=(170, 55, 55), angle=0.0, pos=(0, 0), bg=(245, 245, 245)):
    img = Image.new("RGB", (300, 300), bg)
    draw = ImageDraw.Draw(img)
    cx, cy = 150 + pos[0], 150 + pos[1]
    draw.polygon([
        (cx - 55, cy - 80), (cx + 55, cy - 80), (cx + 78, cy - 10),
        (cx + 95, cy + 80), (cx + 55, cy + 85), (cx + 42, cy + 20),
        (cx + 46, cy + 110), (cx - 46, cy + 110), (cx - 42, cy + 20),
        (cx - 55, cy + 85), (cx - 95, cy + 80), (cx - 78, cy - 10),
    ], fill=color)
    for offset in (-30, -10, 10, 30):
        draw.line([(cx + offset, cy - 65), (cx + offset + 6, cy + 95)],
                  fill=tuple(max(0, c - 35) for c in color), width=2)
    if angle:
        img = img.rotate(angle, resample=Image.Resampling.BICUBIC, fillcolor=bg)
    return img


def _save(path, img):
    img.save(path, "JPEG", quality=92)
    return path


def test_near_duplicate_accepts_same_shot_burst(tmp_path):
    a = _save(tmp_path / "a.jpg", _garment())
    b = _save(tmp_path / "b.jpg", ImageEnhance.Brightness(_garment()).enhance(1.05))
    assert classify.images_near_duplicate(a, b) is True


def test_near_duplicate_rejects_different_angle(tmp_path):
    a = _save(tmp_path / "a.jpg", _garment())
    b = _save(tmp_path / "b.jpg", _garment(angle=28))
    assert classify.images_near_duplicate(a, b) is False


def test_near_duplicate_rejects_different_color_even_same_pose(tmp_path):
    a = _save(tmp_path / "a.jpg", _garment(color=(170, 55, 55)))
    b = _save(tmp_path / "b.jpg", _garment(color=(40, 70, 160)))
    assert classify.images_near_duplicate(a, b) is False


def test_validate_classification_rejects_unreliable_duplicate_claim(tmp_path):
    inputs = [_save(tmp_path / "a.jpg", _garment()),
              _save(tmp_path / "b.jpg", _garment(angle=28))]
    sel = Selection(main="a.jpg", details=["b.jpg"], duplicates={"b.jpg": "a.jpg"},
                    purposes={"a.jpg": "main", "b.jpg": "detail"})
    errors = classify.validate_classification(
        sel, inputs, {"details": [1, 1]},
        image_paths={"a.jpg": inputs[0], "b.jpg": inputs[1]})
    assert any("重复判定不可靠" in err and "b.jpg" in err for err in errors)

    ok = Selection(main="a.jpg", details=["b.jpg"], duplicates={},
                   purposes={"a.jpg": "main", "b.jpg": "detail"})
    assert classify.validate_classification(
        ok, inputs, {"details": [1, 1]},
        image_paths={"a.jpg": inputs[0], "b.jpg": inputs[1]}) == []


def _payload(details, duplicates, all_files=None):
    images = [{"file": "main.jpg", "purpose": "main", "has_background": True}]
    images += [{"file": name, "purpose": "detail", "has_background": True}
               for name in (all_files or details)]
    return {
        "images": images, "main": "main.jpg", "details": details,
        "category": "top", "material": "cotton", "multi_color": False,
        "primary_color": "", "colors": [], "dropped": {}, "duplicates": duplicates,
    }


def test_select_fn_retries_once_when_model_marks_different_angle_duplicate(tmp_path, monkeypatch):
    cfg = SimpleNamespace(
        staging_root=tmp_path / "staging", input_dir="01_原始资料",
        doubao=SimpleNamespace(cli="doubao.cmd", timeout_seconds=60,
                                daily_task_limit=100, model=None, effort=None,
                                permission_mode=None),
        feishu=SimpleNamespace(chat_id="", lark_cli="lark"),
        intake=IntakeConfig(table_ext=(".xlsx",), thumb_edge=256, thumb_quality=85),
    )
    limit = DailyLimit(tmp_path / "daily.json", limit=100,
                       day_fn=lambda now: "20261219")
    deps = build_deps(cfg, limit=limit)
    product = tmp_path / "watch" / "2026-12-19" / "p1"
    source = product / "01_原始资料"
    source.mkdir(parents=True)
    _save(source / "main.jpg", _garment())
    details = ["d1.jpg", "d2.jpg", "d3.jpg", "d4.jpg", "d5.jpg"]
    for i, name in enumerate(details):
        _save(source / name, _garment(pos=(4 * i, 0)))
    # d5 是明显不同的角度（28°），模型却误判为 d1 的重复图
    _save(source / "d5.jpg", _garment(angle=28))

    first = _payload(["d1.jpg", "d2.jpg", "d3.jpg", "d4.jpg"],
                     {"d5.jpg": "d1.jpg"}, all_files=details)
    second = _payload(details, {})
    prompts = []
    answers = [first, second]

    def fake_exec(cmd, cwd, timeout, remind, stdin_text=None, limit=None):
        prompts.append(stdin_text)
        return 0, json.dumps(answers[len(prompts) - 1], ensure_ascii=False)

    monkeypatch.setattr(deps_mod, "_exec_doubao", fake_exec)
    selection = deps.select_fn(product, 1)

    assert len(prompts) == 2, "重复判定不可靠应带反馈重试一次"
    assert "重复判定不可靠" in prompts[1] and "d5.jpg" in prompts[1]
    assert selection.duplicates == {}
    assert "d5.jpg" in selection.details
