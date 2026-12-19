import json
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import tick
from pipeline import board_sync, prompt_board, prompts


class FakePromptBoard:
    """只实现提示词表用到的三个方法：列记录 / 批量建 / 批量改。"""

    def __init__(self, rows=None):
        self.records = [{"record_id": r.get("record_id") or f"rec{i}",
                         "fields": dict(r.get("fields") or {})}
                        for i, r in enumerate(rows or [])]
        self.created: list[dict] = []
        self.updated: dict[str, dict] = {}
        self._seq = len(self.records)

    def list_records(self, table_id):
        return [{"record_id": r["record_id"], "fields": dict(r["fields"])}
                for r in self.records]

    def batch_create(self, table_id, rows):
        ids = []
        for fields in rows:
            self._seq += 1
            rid = f"rec{self._seq}"
            self.created.append(fields)
            self.records.append({"record_id": rid, "fields": dict(fields)})
            ids.append(rid)
        return ids

    def batch_update(self, table_id, updates):
        self.updated.update(updates)
        by_id = {r["record_id"]: r for r in self.records}
        for rid, fields in updates.items():
            by_id[rid]["fields"].update(fields)


def _cfg(tmp_path: Path, table_id: str = "tblPrompt"):
    return SimpleNamespace(
        prompts_root=tmp_path / "prompts",
        board=SimpleNamespace(prompt_table_id=table_id))


def _row(key: str, *, enabled: str = "是", texture: str = "", shape: str = "",
         parts: str = "", forbid: str = "", extra: str = "",
         record_id: str = "") -> dict:
    return {"record_id": record_id or f"r-{key}", "fields": {
        prompt_board.COL_CATEGORY: prompt_board.label_of(key),
        prompt_board.COL_KEY: key,
        prompt_board.COL_ENABLED: [enabled],
        "材质与纹理要点": texture,
        "不可改动的部件": parts,
        "版型要求": shape,
        "禁止出现的内容": forbid,
        "补充说明": extra,
    }}


def test_prompt_fields_order_and_columns():
    names = [f["name"] for f in prompt_board.prompt_fields()]
    assert names[:4] == ["品类", "品类键", "别名", "启用"]
    for expected in ("材质与纹理要点", "不可改动的部件", "版型要求", "禁止出现的内容",
                     "补充说明", "更新时间"):
        assert expected in names
    enabled = next(f for f in prompt_board.prompt_fields() if f["name"] == "启用")
    assert [o["name"] for o in enabled["options"]] == ["是", "否"]


def test_seed_table_fills_only_missing_categories_with_defaults(tmp_path):
    board = FakePromptBoard([_row("top", texture="自定义上衣")])

    stats = prompt_board.seed_table(board, "tblPrompt", log=lambda *_: None)

    assert stats == {"created": 4, "existing": 1}
    created_keys = [fields["品类键"] for fields in board.created]
    assert created_keys == ["outerwear", "pants", "dress", "accessory"]
    top = next(f for f in board.created if f["品类键"] == "outerwear")
    assert top["品类"] == "外套" and "呢料" in top["材质与纹理要点"]
    acc = next(f for f in board.created if f["品类键"] == "accessory")
    assert acc["别名"] == "bag、tie" and acc["启用"] == ["是"]
    # 已有行不被覆盖
    assert board.records[0]["fields"]["材质与纹理要点"] == "自定义上衣"


def test_seed_table_uses_workspace_prompts_when_available(tmp_path):
    root = tmp_path / "prompts"
    prompts.save_category(root, "top", {"texture": "工作区里的上衣纹理"})
    board = FakePromptBoard()

    prompt_board.seed_table(board, "tblPrompt", root=root, log=lambda *_: None)

    top = next(f for f in board.created if f["品类键"] == "top")
    assert top["材质与纹理要点"] == "工作区里的上衣纹理"


def test_pull_writes_changed_enabled_rows_and_skips_unchanged_or_disabled(tmp_path):
    prompts.ensure_prompts(tmp_path / "prompts")
    cfg = _cfg(tmp_path)
    board = FakePromptBoard([
        _row("top", texture="新版针织线圈", shape="肩线平直"),
        _row("pants", texture=prompts.fields_of(tmp_path / "prompts", "pants")["texture"]),
        _row("dress", enabled="否", texture="停用的裙子提示词"),
    ])

    stats = prompt_board.pull_from_board(cfg, board, log=lambda *_: None)

    assert stats["updated"] == ["top"]
    assert stats["skipped_disabled"] == ["dress"]
    top = prompts.seedream_template(tmp_path / "prompts", "top")
    assert "新版针织线圈" in top and "肩线平直" in top
    assert "罗纹竖条宽度" not in top  # 被新段落覆盖
    # 停用的裙子不改本地文件；未变的裤子不重写
    dress_path = tmp_path / "prompts" / "categories" / "dress.md"
    assert "停用的裙子提示词" not in dress_path.read_text(encoding="utf-8")
    assert len(prompts.versions(tmp_path / "prompts")) == 1  # 只给改动的上衣留快照


def test_pull_is_idempotent_when_table_and_files_match(tmp_path):
    prompts.ensure_prompts(tmp_path / "prompts")
    cfg = _cfg(tmp_path)
    fields = prompts.fields_of(tmp_path / "prompts", "outerwear")
    board = FakePromptBoard([_row("outerwear", **fields)])

    first = prompt_board.pull_from_board(cfg, board, log=lambda *_: None)
    second = prompt_board.pull_from_board(cfg, board, log=lambda *_: None)

    assert first["updated"] == [] and second["updated"] == []
    assert prompts.versions(tmp_path / "prompts") == []


def test_pull_accepts_custom_category_row_added_by_user(tmp_path):
    prompts.ensure_prompts(tmp_path / "prompts")
    cfg = _cfg(tmp_path)
    row = _row("skirt", texture="百褶裙褶线顺直", shape="腰头水平")
    row["fields"]["品类"] = "半身裙"
    board = FakePromptBoard([row])

    stats = prompt_board.pull_from_board(cfg, board, log=lambda *_: None)

    assert stats["updated"] == ["skirt"]
    text = prompts.seedream_template(tmp_path / "prompts", "skirt")
    assert "百褶裙褶线顺直" in text and "腰头水平" in text
    keys = [item["key"] for item in prompts.categories(tmp_path / "prompts")]
    assert "skirt" in keys


def test_sync_from_board_handles_missing_table_config_and_errors(tmp_path):
    cfg = _cfg(tmp_path, table_id="")
    assert prompt_board.sync_from_board(cfg, FakePromptBoard(), log=lambda *_: None)[
        "skipped"] == "未配置提示词表"

    class Broken:
        def list_records(self, table_id):
            raise RuntimeError("boom")

    cfg2 = _cfg(tmp_path)
    result = prompt_board.sync_from_board(cfg2, Broken(), log=lambda *_: None)
    assert result["updated"] == [] and "boom" in result["error"]


def test_push_to_board_updates_changed_columns_without_flipping_enabled(tmp_path):
    prompts.ensure_prompts(tmp_path / "prompts")
    prompts.save_category(tmp_path / "prompts", "top", {"texture": "本地新纹理"})
    cfg = _cfg(tmp_path)
    old_fields = _row("top", enabled="否", texture="旧纹理",
                      record_id="r-top")["fields"]
    board = FakePromptBoard([
        {"record_id": "r-top", "fields": old_fields},
    ])

    stats = prompt_board.push_to_board(cfg, board, log=lambda *_: None)

    assert stats == {"created": 4, "updated": 1}
    update = board.updated["r-top"]
    assert update["材质与纹理要点"] == "本地新纹理"
    assert "启用" not in update  # 不擅自把用户停用的品类重新启用
    assert [f["品类键"] for f in board.created] == ["outerwear", "pants", "dress", "accessory"]


def test_run_tick_syncs_prompts_before_pull(monkeypatch, tmp_path):
    cfg = SimpleNamespace(
        board=SimpleNamespace(max_tasks=2, prompt_table_id="tblPrompt"),
        prompts_root=tmp_path / "prompts",
        service=SimpleNamespace(scan_seconds=5))
    order: list[str] = []
    monkeypatch.setattr(prompt_board, "sync_from_board",
                        lambda cfg, board, log=None: order.append("prompts") or {
                            "updated": ["top"], "rows": 5, "skipped_disabled": []})
    monkeypatch.setattr(board_sync, "pull",
                        lambda cfg, store, orch, board, log=None: order.append("pull") or {})
    monkeypatch.setattr(board_sync, "push",
                        lambda cfg, store, board, log=None: order.append("push") or {})

    class FakeStore:
        pass

    class FakeOrch:
        store = FakeStore()

    class FakeSvc:
        def init_store(self):
            pass

        @contextmanager
        def _open(self):
            yield FakeOrch()

        def run_once(self):
            order.append("run")
            return ""

    summary = tick.run_tick(cfg, max_tasks=1, board=object(), svc=FakeSvc(),
                            log=lambda *_: None)

    assert order == ["prompts", "pull", "run", "push"]
    assert summary["prompts"]["updated"] == ["top"]