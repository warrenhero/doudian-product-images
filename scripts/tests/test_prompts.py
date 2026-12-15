"""提示词管理：工作区落盘、品类覆盖、热加载与版本快照。"""

import time

from pipeline import prompts

BASE = """# 基础

## 细节保真

1. <!-- block: texture -->基础纹理<!-- /block -->
2. <!-- block: parts -->基础部件<!-- /block -->

<!-- block: shape -->
<!-- /block -->

## 禁止

<!-- block: forbid -->
<!-- /block -->

<!-- block: extra -->
<!-- /block -->
"""


def _root(tmp_path):
    root = tmp_path / "prompts"
    (root / "categories").mkdir(parents=True)
    (root / "seedream.md").write_text(BASE, encoding="utf-8")
    return root


def test_ensure_prompts_copies_missing_defaults(tmp_path):
    src = tmp_path / "src"
    (src / "categories").mkdir(parents=True)
    (src / "classify.md").write_text("分类", encoding="utf-8")
    (src / "categories" / "top.md").write_text("上衣", encoding="utf-8")

    copied = prompts.ensure_prompts(tmp_path / "prompts", src)

    assert "classify.md" in copied
    assert "categories/top.md" in copied
    assert (tmp_path / "prompts" / "classify.md").read_text(encoding="utf-8") == "分类"


def test_ensure_prompts_keeps_existing(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "classify.md").write_text("默认", encoding="utf-8")
    root = tmp_path / "prompts"
    root.mkdir()
    (root / "classify.md").write_text("用户改过", encoding="utf-8")

    assert prompts.ensure_prompts(root, src) == []
    assert (root / "classify.md").read_text(encoding="utf-8") == "用户改过"


def test_category_patch_overrides_only_named_blocks(tmp_path):
    root = _root(tmp_path)
    (root / "categories" / "top.md").write_text(
        "<!-- block: texture -->针织线圈<!-- /block -->", encoding="utf-8")

    text = prompts.seedream_template(root, "top")

    assert "针织线圈" in text
    assert "基础纹理" not in text
    assert "基础部件" in text


def test_unknown_category_uses_base_and_drops_empty_markers(tmp_path):
    root = _root(tmp_path)

    text = prompts.seedream_template(root, "nope")

    assert "基础纹理" in text
    assert "block: forbid" not in text  # 空 block 不应留在提示词里


def test_category_alias_points_to_accessory(tmp_path):
    root = _root(tmp_path)
    (root / "categories" / "accessory.md").write_text(
        "<!-- block: parts -->五金件<!-- /block -->", encoding="utf-8")

    assert "五金件" in prompts.seedream_template(root, "tie")
    assert "五金件" in prompts.seedream_template(root, "bag")


def test_plain_category_file_becomes_extra(tmp_path):
    root = _root(tmp_path)
    (root / "categories" / "pants.md").write_text("# 裤子\n\n裤线顺直。\n", encoding="utf-8")

    assert "裤线顺直。" in prompts.seedream_template(root, "pants")


def test_hot_reload_after_file_change(tmp_path):
    root = _root(tmp_path)
    assert "基础纹理" in prompts.seedream_template(root, "top")

    time.sleep(0.01)
    (root / "seedream.md").write_text(
        BASE.replace("基础纹理", "新版纹理"), encoding="utf-8")

    assert "新版纹理" in prompts.seedream_template(root, "top")


def test_save_category_writes_blocks_and_snapshot(tmp_path):
    root = _root(tmp_path)

    prompts.save_category(root, "top", {"texture": "针织线圈", "shape": "肩线平直"})

    text = prompts.seedream_template(root, "top")
    assert "针织线圈" in text
    assert "肩线平直" in text
    versions = prompts.versions(root)
    assert len(versions) == 1
    assert versions[0]["label"].startswith("保存")


def test_fields_roundtrip(tmp_path):
    root = _root(tmp_path)
    prompts.save_category(root, "pants", {"texture": "斜纹", "extra": "别补画"})

    got = prompts.fields_of(root, "pants")

    assert got["texture"] == "斜纹"
    assert got["extra"] == "别补画"
    assert got["parts"] == ""


def test_snapshot_keeps_latest_six(tmp_path):
    root = _root(tmp_path)
    base = root / ".versions"
    for i in range(8):
        (base / f"20260101-00000{i}").mkdir(parents=True)

    prompts.snapshot(root, label="最新")

    ids = [v["id"] for v in prompts.versions(root)]
    assert len(ids) == 6
    assert ids[0].startswith("2026")
    assert ids[-1] == "20260101-000003"


def test_restore_brings_back_snapshot(tmp_path):
    root = _root(tmp_path)
    prompts.save_category(root, "top", {"texture": "一版"})
    version = prompts.versions(root)[0]["id"]
    prompts.save_category(root, "top", {"texture": "二版"})

    prompts.restore(root, version)

    assert "一版" in prompts.seedream_template(root, "top")


def test_restore_rejects_path_traversal(tmp_path):
    root = _root(tmp_path)

    try:
        prompts.restore(root, "../../etc")
    except ValueError as exc:
        assert "版本不存在" in str(exc)
    else:
        raise AssertionError("越界版本名应被拒绝")


def test_default_templates_cover_five_categories():
    """随技能发布的默认模板：五个品类补丁齐全，基础模板带全部 block 标记。"""
    assert {p.stem for p in (prompts.DEFAULT_ROOT / "categories").glob("*.md")} == {
        "outerwear", "pants", "top", "dress", "accessory"}
    base = (prompts.DEFAULT_ROOT / "seedream.md").read_text(encoding="utf-8")
    for name, _label in prompts.FIELDS:
        assert f"<!-- block: {name} -->" in base


def test_select_rules_use_five_categories_and_bag_is_automatic():
    import yaml

    rules = yaml.safe_load(
        (prompts.DEFAULT_ROOT.parent / "rules" / "select.yaml").read_text(encoding="utf-8"))

    assert {"outerwear", "pants", "top", "dress", "accessory"} <= set(rules)
    assert "bag" not in rules  # 包袋不再单独转人工
    assert rules["tie"].get("rotate") == 90
