"""版本元数据与更新仓库配置。"""

from pathlib import Path

import yaml

from pipeline import app_version
from pipeline.config import load_config

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "assets" / "config.yaml"


def test_parse_version_accepts_v_prefix_and_rejects_garbage():
    assert app_version.parse_version("v1.2.3") == (1, 2, 3)
    assert app_version.parse_version("1.2.3") == (1, 2, 3)
    assert app_version.parse_version("latest") is None


def test_is_newer_compares_numerically():
    assert app_version.is_newer("1.10.0", "1.9.9") is True
    assert app_version.is_newer("1.6.0", "1.6.0") is False
    assert app_version.is_newer("bad", "1.6.0") is False


def test_current_version_reads_version_file(tmp_path, monkeypatch):
    version_file = tmp_path / "VERSION"
    version_file.write_text("2.3.4\n", encoding="utf-8")
    monkeypatch.setattr(app_version, "VERSION_FILE", version_file)
    assert app_version.current_version() == "2.3.4"
    assert app_version.parse_version(
        (ROOT / "VERSION").read_text(encoding="utf-8").strip()) is not None


def test_update_repo_defaults_empty_and_reads_override(tmp_path):
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    assert data["update"]["repo"] == ""
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    assert load_config(path).update_repo == ""

    data["update"]["repo"] = "me/app"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    assert load_config(path).update_repo == "me/app"
