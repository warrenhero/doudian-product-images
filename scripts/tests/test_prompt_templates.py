"""官方提示词模板：基线/状态、差异、编辑保存、三方合并与恢复默认。"""

from types import SimpleNamespace

import pytest

from pipeline import prompts
from pipeline.console_server import ConsoleServer


def _src(tmp_path):
    src = tmp_path / "official"
    src.mkdir()
    (src / "seedream.md").write_text("a\nb\nc\n", encoding="utf-8")
    (src / "classify.md").write_text("分类默认\n", encoding="utf-8")
    return src


def _root_with_official(tmp_path, src):
    root = tmp_path / "prompts"
    prompts.ensure_prompts(root, src)
    return root


def test_ensure_prompts_records_baseline_and_reports_same(tmp_path):
    src = _src(tmp_path)
    root = _root_with_official(tmp_path, src)

    assert (root / ".official.json").is_file()
    items = {item["name"]: item for item in prompts.template_status(root, src)}
    assert items["seedream.md"]["state"] == "same"
    assert items["seedream.md"]["state_label"] == "已是最新"
    assert items["classify.md"]["diff"] == ""


def test_default_prompts_root_is_readonly_and_does_not_write_meta(tmp_path):
    src = _src(tmp_path)

    assert prompts.ensure_prompts(src, src) == []
    items = {item["name"]: item for item in prompts.template_status(src, src)}
    assert items["seedream.md"]["state"] == "same"
    assert not (src / ".official.json").exists()


def test_template_states_update_local_both_and_same(tmp_path):
    src = _src(tmp_path)
    root = _root_with_official(tmp_path, src)

    (src / "seedream.md").write_text("a\nb\nc2\n", encoding="utf-8")
    items = {i["name"]: i for i in prompts.template_status(root, src)}
    assert items["seedream.md"]["state"] == "update"
    assert "+c2" in items["seedream.md"]["diff"]

    (root / "seedream.md").write_text("a\nb\nc\n", encoding="utf-8")
    (root / "classify.md").write_text("本地分类\n", encoding="utf-8")
    items = {i["name"]: i for i in prompts.template_status(root, src)}
    assert items["classify.md"]["state"] == "local"

    (src / "classify.md").write_text("官方分类新版\n", encoding="utf-8")
    (root / "seedream.md").write_text("a\nb\nc2\n", encoding="utf-8")
    # 双方各自把 seedream 改成一样 -> same
    items = {i["name"]: i for i in prompts.template_status(root, src)}
    assert items["seedream.md"]["state"] == "same"
    assert items["classify.md"]["state"] == "both"


def test_old_workspace_without_baseline_is_diverged(tmp_path):
    src = _src(tmp_path)
    root = tmp_path / "prompts"
    root.mkdir()
    (root / "seedream.md").write_text("客户改过\n", encoding="utf-8")

    prompts.ensure_prompts(root, src)

    items = {i["name"]: i for i in prompts.template_status(root, src)}
    assert items["seedream.md"]["state"] == "diverged"
    assert items["classify.md"]["state"] == "same"
    with pytest.raises(ValueError):
        prompts.merge_official(root, "seedream.md", src)


def test_ensure_prompts_auto_updates_untouched_official_template(tmp_path):
    src = _src(tmp_path)
    root = _root_with_official(tmp_path, src)
    (src / "seedream.md").write_text("a\nb\nc2\n", encoding="utf-8")

    changed = prompts.ensure_prompts(root, src)

    assert "seedream.md" in changed
    assert (root / "seedream.md").read_text(encoding="utf-8") == "a\nb\nc2\n"
    items = {i["name"]: i for i in prompts.template_status(root, src)}
    assert items["seedream.md"]["state"] == "same"


def test_ensure_prompts_keeps_modified_template_when_official_changes(tmp_path):
    src = _src(tmp_path)
    root = _root_with_official(tmp_path, src)
    (root / "seedream.md").write_text("本地修改\n", encoding="utf-8")
    (src / "seedream.md").write_text("a\nb\nc2\n", encoding="utf-8")

    assert prompts.ensure_prompts(root, src) == []
    assert (root / "seedream.md").read_text(encoding="utf-8") == "本地修改\n"


def test_three_way_merge_keeps_both_when_not_overlapping():
    merged, conflicts = prompts.three_way_merge(
        "a\nb\nc\nd\n", "A\nb\nc\nd\n", "a\nb\nc\nD\n")

    assert conflicts == 0
    assert merged == "A\nb\nc\nD\n"


def test_three_way_merge_overlap_keeps_local_and_counts_conflict():
    merged, conflicts = prompts.three_way_merge(
        "a\nb\nc\n", "a\nLOCAL\nc\n", "a\nOFFICIAL\nc\n")

    assert conflicts == 1
    assert "LOCAL" in merged and "OFFICIAL" not in merged


def test_three_way_merge_same_change_is_not_duplicated_or_conflicting():
    merged, conflicts = prompts.three_way_merge(
        "a\nb\nc\n", "a\nSAME\nc\n", "a\nSAME\nc\n")

    assert conflicts == 0
    assert merged == "a\nSAME\nc\n"


def test_save_template_validates_and_snapshots(tmp_path):
    src = _src(tmp_path)
    root = _root_with_official(tmp_path, src)

    detail = prompts.save_template(root, "classify.md", "新分类", src)
    assert detail["local"] == "新分类\n"
    assert detail["state"] == "local"
    assert prompts.versions(root)
    with pytest.raises(ValueError):
        prompts.save_template(root, "classify.md", "  ", src)
    with pytest.raises(ValueError):
        prompts.save_template(root, "nope.md", "x", src)


def test_merge_official_writes_merged_and_advances_baseline(tmp_path):
    src = _src(tmp_path)
    root = _root_with_official(tmp_path, src)
    prompts.save_template(root, "seedream.md", "A\nb\nc\n", src)
    (src / "seedream.md").write_text("a\nb\nc\nD\n", encoding="utf-8")

    detail = prompts.merge_official(root, "seedream.md", src)

    assert detail["conflicts"] == 0
    assert "A" in detail["local"] and "D" in detail["local"]
    assert detail["state"] == "local"  # 已同步到新官方基线，本地相对新基线有改动
    assert detail["baseline"] == "a\nb\nc\nD\n"


def test_apply_official_restores_default_and_baseline(tmp_path):
    src = _src(tmp_path)
    root = _root_with_official(tmp_path, src)
    prompts.save_template(root, "classify.md", "乱改", src)

    detail = prompts.apply_official(root, "classify.md", src)

    assert detail["local"] == "分类默认\n"
    assert detail["state"] == "same"
    assert prompts.versions(root)


def _make_server(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    root = tmp_path / "prompts"
    prompts.ensure_prompts(root)
    cfg = SimpleNamespace(
        watch_root=tmp_path / "watch", input_dir="01_原始资料",
        staging_root=staging, prompts_root=root,
        console=SimpleNamespace(host="127.0.0.1", token="", token_required=False),
        review=SimpleNamespace(enabled=True, token_hours=72, base_url="", host="127.0.0.1"),
        doubao=SimpleNamespace(daily_task_limit=10),
    )
    return ConsoleServer(cfg, tmp_path / "db.sqlite", deps=None), root


def test_console_state_lists_templates_and_template_detail(tmp_path):
    server, _root = _make_server(tmp_path)

    state = server.prompts_state()
    names = {item["name"] for item in state["templates"]}
    assert {"seedream.md", "classify.md", "visual_check.md", "suggest.md"} <= names

    detail = server.prompt_template("classify.md")
    assert detail["ok"] is True
    assert detail["name"] == "classify.md"
    assert detail["local"] == detail["official"]


def test_console_save_merge_and_restore_template(tmp_path):
    server, root = _make_server(tmp_path)

    saved = server.save_prompt_template({
        "name": "classify.md", "action": "save", "content": "自定义分类", "category": "top"})
    assert saved["ok"] is True
    assert "自定义分类" in (root / "classify.md").read_text(encoding="utf-8")
    assert saved["templates"]

    restored = server.save_prompt_template({
        "name": "classify.md", "action": "restore_official", "category": "top"})
    assert restored["template"]["state"] == "same"
    assert "自定义分类" not in (root / "classify.md").read_text(encoding="utf-8")


def test_console_suggest_without_reasons_returns_no_suggestion(tmp_path):
    server, _root = _make_server(tmp_path)

    out = server.suggest_prompts({"category": "top"})

    assert out["ok"] is True
    assert out["suggested"] is False
    assert out["fields"] == {}
    assert "还没有打回" in out["summary"]
