"""1:1 成品尺寸规则与旧工作区配置迁移。"""

from pathlib import Path

import yaml
from PIL import Image

from pipeline import verify
from pipeline.config import load_config

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "assets" / "config.yaml"
VERIFY_RULE = ROOT / "assets" / "rules" / "verify.yaml"
SIZE_KEYS = ("size_default", "size_tie", "detail_size")


def test_verify_size_defaults_are_1200_in_template_and_rule():
    template = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    rule = yaml.safe_load(VERIFY_RULE.read_text(encoding="utf-8"))
    for key in SIZE_KEYS:
        assert template["verify"][key] == [1200, 1200], key
        assert rule[key] == [1200, 1200], key


def test_load_config_migrates_legacy_verify_sizes(tmp_path):
    """旧工作区 config.yaml 仍写着 4000/5982/6000 时自动迁移，避免新成品全被尺寸打回。"""
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    data["verify"]["size_default"] = [4000, 4000]
    data["verify"]["size_tie"] = [5982, 5982]
    data["verify"]["detail_size"] = [6000, 4000]
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    cfg = load_config(path)

    for key in SIZE_KEYS:
        assert cfg.verify[key] == [1200, 1200], key


def test_load_config_keeps_custom_verify_size(tmp_path):
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    data["verify"]["size_default"] = [1500, 1500]
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    cfg = load_config(path)

    assert cfg.verify["size_default"] == [1500, 1500]


def test_verify_main_and_detail_expect_1200(tmp_path):
    rules = yaml.safe_load(VERIFY_RULE.read_text(encoding="utf-8"))
    main = tmp_path / "主图.png"
    Image.new("RGB", (1200, 1200), (255, 255, 255)).save(main)
    with Image.open(main) as img:
        assert verify._size_main(main, img, rules, "top").passed is True

    detail = tmp_path / "细节图.jpg"
    Image.new("RGB", (1200, 1200), (220, 219, 213)).save(detail)
    with Image.open(detail) as img:
        assert verify._size_detail(detail, img, rules).passed is True
