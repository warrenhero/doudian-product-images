"""公网隧道默认关闭：模板里不写 tunnel_enabled 时不得自动拉起。"""

from pathlib import Path

import yaml

from pipeline.config import load_config

TEMPLATE = Path(__file__).resolve().parents[2] / "assets" / "config.yaml"


def test_tunnel_disabled_by_default(tmp_path):
    cfg = load_config(TEMPLATE)

    assert cfg.review.tunnel_enabled is False


def test_tunnel_can_still_be_enabled_explicitly(tmp_path):
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    data["review"]["tunnel_enabled"] = True
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    assert load_config(path).review.tunnel_enabled is True
