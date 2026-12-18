"""水印配置：模板默认值、旧配置兼容、非法值容错。"""

from pathlib import Path

import yaml

from pipeline.config import WatermarkConfig, load_config

TEMPLATE = Path(__file__).resolve().parents[2] / "assets" / "config.yaml"


def test_template_has_empty_watermark_defaults():
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    assert data["watermark"] == {"text": "", "font": "msyh.ttc", "size": 68,
                                 "color": "#FFFFFF", "position_y": 0.5}


def test_layout_rule_has_no_brand_logo_fields():
    data = yaml.safe_load((TEMPLATE.parent / "rules" / "layout.yaml").read_text(encoding="utf-8"))
    assert not any(key.startswith("logo_") for key in data)


def test_missing_watermark_section_uses_defaults(tmp_path):
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    data.pop("watermark", None)
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    assert load_config(path).watermark == WatermarkConfig(text="", font="msyh.ttc", size=68,
                                                          color="#FFFFFF", position_y=0.5)


def test_invalid_watermark_values_fall_back(tmp_path):
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    data["watermark"] = {"text": "  ACME  ", "font": "", "size": "x",
                         "color": "white", "position_y": 2}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    wm = load_config(path).watermark
    assert (wm.text, wm.font, wm.size, wm.color, wm.position_y) == (
        "ACME", "msyh.ttc", 68, "#FFFFFF", 1.0)


def test_watermark_valid_values_and_clamp(tmp_path):
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    data["watermark"] = {"text": "Brand", "font": "arialbd.ttf", "size": 500,
                         "color": "#123abc", "position_y": -1}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    wm = load_config(path).watermark
    assert (wm.font, wm.size, wm.color, wm.position_y) == ("arialbd.ttf", 300, "#123abc", 0.0)
