"""控制台提示词接口：品类表单、保存生效、版本回滚。"""

from types import SimpleNamespace

from pipeline import prompts
from pipeline.console_server import ConsoleServer


def _make(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    root = tmp_path / "prompts"
    prompts.ensure_prompts(root)
    cfg = SimpleNamespace(
        watch_root=tmp_path / "watch", input_dir="01_原始资料",
        staging_root=staging, prompts_root=root,
        console=SimpleNamespace(host="127.0.0.1", token="", token_required=False),
        review=SimpleNamespace(enabled=True, token_hours=72, base_url="", host="127.0.0.1"),
    )
    return ConsoleServer(cfg, tmp_path / "db.sqlite", deps=None), root


def test_state_lists_five_categories_and_labels(tmp_path):
    server, _root = _make(tmp_path)

    state = server.prompts_state()

    assert [c["key"] for c in state["categories"]] == [
        "outerwear", "pants", "top", "dress", "accessory"]
    assert state["category"] == "outerwear"
    assert "纹理与结构" in state["fields"]["texture"]


def test_save_updates_fields_and_creates_version(tmp_path):
    server, _root = _make(tmp_path)

    result = server.save_prompts({"category": "top",
                                  "fields": {"texture": "针织线圈要清晰", "parts": ""}})

    assert result["ok"]
    assert result["fields"]["texture"] == "针织线圈要清晰"
    assert "针织线圈要清晰" in result["preview"]
    assert len(result["versions"]) == 1


def test_save_rejects_unknown_category_and_empty_form(tmp_path):
    server, _root = _make(tmp_path)
    for body in ({"category": "nope", "fields": {"texture": "x"}},
                 {"category": "top", "fields": {"texture": ""}}):
        try:
            server.save_prompts(body)
        except ValueError:
            continue
        raise AssertionError(f"应拒绝：{body}")


def test_restore_rolls_back_and_keeps_undo_version(tmp_path):
    server, _root = _make(tmp_path)
    first = server.save_prompts({"category": "dress", "fields": {"texture": "一版"}})
    version = first["versions"][0]["id"]
    server.save_prompts({"category": "dress", "fields": {"texture": "二版"}})

    rolled = server.restore_prompts({"version": version, "category": "dress"})

    assert rolled["fields"]["texture"] == "一版"
    assert "回滚前" in [v["label"] for v in rolled["versions"]]
