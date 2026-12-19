import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import setup_board
from pipeline import board_sync, prompt_board
from pipeline.board import (Board, BoardError, attachment_tokens, configured,
                            create_base, extract_base_token, extract_table_id,
                            find_url)

TBL = "tblWB"
TBL_P = "tblPrompt"


def _ok(data: dict) -> tuple[int, str, str]:
    return 0, json.dumps({"ok": True, "data": data}, ensure_ascii=False), ""


class FakeRunner:
    """按子命令名返回预设响应并记录 argv。"""

    def __init__(self, handler):
        self.handler = handler
        self.cmds: list[list[str]] = []

    def __call__(self, cmd, timeout):
        self.cmds.append(list(cmd))
        return self.handler(cmd)


class FakeWorld:
    """有状态的 lark-cli base 假服务端：建表、字段、记录、视图调用都能回读。"""

    def __init__(self, *, tables=None, prompt_records=None):
        self.base_url = "https://x.feishu.cn/base/basNew"
        self.tables = list(tables) if tables is not None else [
            {"table_id": TBL, "name": "商品图工作台"}]
        self.workbench_fields = board_sync.workbench_fields()
        self.prompt_fields = prompt_board.prompt_fields()
        self.records: dict[str, list[dict]] = {
            TBL: [], TBL_P: list(prompt_records or []),
        }
        self.created_bases: list[list[str]] = []
        self.created_tables: list[tuple[str, str]] = []
        self.deleted_tables: list[str] = []
        self.field_creates: list[list[dict]] = []
        self.options: list[dict] = []
        self.view_calls: list[tuple[str, str, dict]] = []
        self._seq = 0
        self.views = {TBL: [{"id": "vew1", "type": "grid", "name": "表格"}],
                      TBL_P: [{"id": "vew2", "type": "grid", "name": "表格"}]}

    def _table(self, cmd) -> str:
        return cmd[cmd.index("--table-id") + 1]

    def _fields_for(self, table_id: str) -> list[dict]:
        return self.prompt_fields if table_id == TBL_P else self.workbench_fields

    def handler(self, cmd, timeout=None):
        sub = cmd[2]
        if sub == "+base-create":
            self.created_bases.append(cmd)
            return _ok({"base": {"base_token": "basNew", "url": self.base_url},
                        "table": {"table_id": TBL}})
        if sub == "+base-get":
            return _ok({"base": {"base_token": "basNew", "url": self.base_url}})
        if sub == "+table-list":
            return _ok({"tables": copy.deepcopy(self.tables)})
        if sub == "+table-create":
            name = cmd[cmd.index("--name") + 1]
            tid = TBL_P if name == prompt_board.TABLE_NAME else "tblOther"
            self.created_tables.append((name, tid))
            self.tables.append({"table_id": tid, "name": name})
            self.records.setdefault(tid, [])
            return _ok({"table_id": tid})
        if sub == "+table-delete":
            tid = cmd[cmd.index("--table-id") + 1]
            self.deleted_tables.append(tid)
            self.tables = [t for t in self.tables if t["table_id"] != tid]
            return _ok({})
        if sub == "+field-list":
            tid = self._table(cmd)
            spec = self._fields_for(tid)
            return _ok({"fields": copy.deepcopy(spec)})
        if sub == "+field-create":
            self.field_creates.append(json.loads(cmd[cmd.index("--json") + 1]))
            return _ok({"created": True})
        if sub == "+manage-select-options":
            self.options.append(json.loads(cmd[cmd.index("--json") + 1]))
            return _ok({})
        if sub == "+record-list":
            tid = self._table(cmd)
            rows = self.records.get(tid, [])
            names: list[str] = []
            for row in rows:
                for key in row["fields"]:
                    if key not in names:
                        names.append(key)
            matrix = [[row["fields"].get(name) for name in names] for row in rows]
            return _ok({"fields": names, "field_id_list": [f"f{i}" for i in range(len(names))],
                        "record_id_list": [row["record_id"] for row in rows],
                        "data": matrix, "has_more": False})
        if sub == "+record-batch-create":
            tid = self._table(cmd)
            body = json.loads(cmd[cmd.index("--json") + 1])
            ids = []
            for fields in body["create_records"]:
                self._seq += 1
                rid = f"rec{self._seq}"
                self.records.setdefault(tid, []).append(
                    {"record_id": rid, "fields": dict(fields)})
                ids.append(rid)
            return _ok({"record_id_list": ids})
        if sub == "+record-batch-update":
            tid = self._table(cmd)
            body = json.loads(cmd[cmd.index("--json") + 1])
            by_id = {row["record_id"]: row for row in self.records.get(tid, [])}
            for rid, fields in body["update_records"].items():
                if rid in by_id:
                    by_id[rid]["fields"].update(fields)
            return _ok({})
        if sub == "+view-list":
            return _ok({"views": copy.deepcopy(self.views.get(self._table(cmd), []))})
        if sub in ("+view-set-visible-fields", "+view-set-style"):
            self.view_calls.append((sub, self._table(cmd),
                                    json.loads(cmd[cmd.index("--json") + 1])))
            return _ok({})
        return _ok({})


def _prompt_records(keys=("outerwear", "pants", "top", "dress", "accessory")):
    return [{"record_id": f"p{key}",
             "fields": {prompt_board.COL_CATEGORY: prompt_board.label_of(key),
                        prompt_board.COL_KEY: key,
                        prompt_board.COL_ENABLED: [prompt_board.ENABLED_YES]}}
            for key in keys]


def test_list_records_parses_matrix_and_pages():
    calls = []

    def handler(cmd):
        calls.append(cmd)
        offset = int(cmd[cmd.index("--offset") + 1])
        if offset == 0:
            return _ok({
                "fields": ["款名", "状态", "版本"],
                "field_id_list": ["f1", "f2", "f3"],
                "record_id_list": ["rec1"],
                "data": [["A123", ["待审核"], 1]],
                "has_more": True,
            })
        return _ok({
            "fields": ["款名", "状态", "版本"],
            "field_id_list": ["f1", "f2", "f3"],
            "record_id_list": ["rec2"],
            "data": [["B456", ["已完成"], 2]],
            "has_more": False,
        })

    runner = FakeRunner(handler)
    board = Board("bas1", TBL, run_fn=runner)
    rows = board.list_records(TBL)

    assert rows == [
        {"record_id": "rec1", "fields": {"款名": "A123", "状态": ["待审核"], "版本": 1}},
        {"record_id": "rec2", "fields": {"款名": "B456", "状态": ["已完成"], "版本": 2}},
    ]
    assert len(calls) == 2
    assert calls[0][1:4] == ["base", "+record-list", "--base-token"]
    assert "--format" in calls[0] and calls[0][calls[0].index("--format") + 1] == "json"
    assert calls[0][-2:] == ["--as", "user"]


def test_batch_create_chunks_by_200_and_returns_ids():
    created_sizes: list[int] = []

    def handler(cmd):
        assert cmd[2] == "+record-batch-create"
        body = json.loads(cmd[cmd.index("--json") + 1])
        n = len(body["create_records"])
        created_sizes.append(n)
        return _ok({"record_id_list": [f"rec{i}" for i in range(n)]})

    board = Board("bas1", TBL, run_fn=FakeRunner(handler))
    ids = board.batch_create(TBL, [{"款名": f"p{i}"} for i in range(250)])

    assert created_sizes == [200, 50]
    assert len(ids) == 250 and ids[0] == "rec0" and ids[-1] == "rec49"


def test_batch_update_sends_update_records_mapping():
    captured = []

    def handler(cmd):
        captured.append(json.loads(cmd[cmd.index("--json") + 1]))
        return _ok({})

    board = Board("bas1", TBL, run_fn=FakeRunner(handler))
    board.batch_update(TBL, {"rec1": {"状态": ["已完成"]}, "rec2": {"备注": ""}})

    assert captured == [{"update_records": {
        "rec1": {"状态": ["已完成"]}, "rec2": {"备注": ""}}}]


def test_upload_attachment_uses_dedicated_command_and_checks_file(tmp_path):
    img = tmp_path / "成品.png"
    img.write_bytes(b"x")
    seen: list[Path] = []

    def handler(cmd):
        staged = Path(cmd[cmd.index("--file") + 1])
        seen.append(staged)
        assert staged.is_file() and staged.read_bytes() == b"x"
        return _ok({})

    runner = FakeRunner(handler)
    board = Board("bas1", TBL, run_fn=runner)

    board.upload_attachment(TBL, "rec1", "精修师 · 主图", img)

    cmd = runner.cmds[0]
    assert cmd[2] == "+record-upload-attachment"
    assert cmd[cmd.index("--record-id") + 1] == "rec1"
    assert cmd[cmd.index("--field-id") + 1] == "精修师 · 主图"
    # lark-cli 只允许白名单目录：实际传给 CLI 的是临时目录副本（同名），上传后已删除
    assert seen[0].name.endswith(img.name) and seen[0] != img
    assert not seen[0].exists()

    with pytest.raises(BoardError):
        board.upload_attachment(TBL, "rec1", "精修师 · 主图", tmp_path / "missing.png")


def test_remove_attachment_passes_tokens_and_yes():
    runner = FakeRunner(lambda cmd: _ok({}))
    board = Board("bas1", TBL, run_fn=runner)

    board.remove_attachment(TBL, "rec1", "精修师 · 主图", ["tokA", "tokB", ""])
    board.remove_attachment(TBL, "rec1", "精修师 · 主图", [])

    assert len(runner.cmds) == 1
    cmd = runner.cmds[0]
    assert cmd[2] == "+record-remove-attachment"
    assert cmd.count("--file-token") == 2
    assert "tokA" in cmd and "tokB" in cmd and "--yes" in cmd


def test_delete_table_passes_yes():
    runner = FakeRunner(lambda cmd: _ok({}))
    Board("bas1", TBL, run_fn=runner).delete_table("tblOld")
    cmd = runner.cmds[0]
    assert cmd[2] == "+table-delete"
    assert cmd[cmd.index("--table-id") + 1] == "tblOld" and "--yes" in cmd


def test_attachment_tokens_parses_readback_forms():
    value = [{"file_token": "tok1", "name": "a.png", "size": 1},
             {"file_token": "tok2", "name": "b.png", "size": 2}]
    assert attachment_tokens(value) == ["tok1", "tok2"]
    assert attachment_tokens({"file_token": "tok3"}) == ["tok3"]
    assert attachment_tokens(None) == [] and attachment_tokens([]) == []


def test_call_surfaces_error_message_when_exit_nonzero():
    def handler(cmd):
        return 1, json.dumps({"ok": False, "error": {"message": "field not found"}}), ""

    board = Board("bas1", TBL, run_fn=FakeRunner(handler))
    with pytest.raises(BoardError) as excinfo:
        board.list_records(TBL)
    assert "field not found" in str(excinfo.value)


def test_create_base_returns_data_and_helpers_extract_coordinates():
    def handler(cmd):
        assert "+base-create" in cmd
        return _ok({
            "base": {"base_token": "basNew", "url": "https://x.feishu.cn/base/basNew"},
            "table": {"table_id": "tblNew", "name": "商品图工作台"},
        })

    data = create_base("工作台", "商品图工作台", [{"name": "款名", "type": "text"}],
                       run_fn=FakeRunner(handler))

    assert extract_base_token(data) == "basNew"
    assert extract_table_id(data) == "tblNew"
    assert find_url(data) == "https://x.feishu.cn/base/basNew"


def test_extract_table_id_falls_back_to_tbl_prefixed_string():
    assert extract_table_id({"x": {"list": ["abc", "tblXYZ123"]}}) == "tblXYZ123"
    assert extract_base_token({"base": {"app_token": "basOld"}}) == "basOld"


def test_configured_requires_base_token_and_workbench_table():
    good = SimpleNamespace(board=SimpleNamespace(enabled=True, base_token="b", task_table_id="t"))
    assert configured(good) is True
    assert configured(SimpleNamespace(board=SimpleNamespace(
        enabled=True, base_token="", task_table_id="t"))) is False
    assert configured(SimpleNamespace(board=SimpleNamespace(
        enabled=False, base_token="b", task_table_id="t"))) is False
    assert configured(SimpleNamespace()) is False


def test_workbench_fields_include_three_roles_and_review_columns():
    names = [field["name"] for field in board_sync.workbench_fields()]
    assert names[0] == "款名"
    for expected in ("状态", "原始主图", "精修师 · 主图", "产品摄影师 · 细节图",
                     "视觉设计师 · 水洗标", "主图审核", "主图不合格理由",
                     "细节图审核", "水洗标审核"):
        assert expected in names
    review = next(f for f in board_sync.workbench_fields() if f["name"] == "主图审核")
    assert [opt["name"] for opt in review["options"]] == ["待审核", "合格", "不合格", "不适用"]
    assert len(names) == len(set(names))


def test_initialize_board_creates_tables_seeds_prompts_and_writes_config(tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({
        "feishu": {"lark_cli": "lark-cli"},
        "board": {"enabled": True, "max_tasks": 3, "image_table_id": "tblOldImg"},
    }, allow_unicode=True), encoding="utf-8")
    world = FakeWorld()

    info = setup_board.initialize_board(config_path, run_fn=world.handler,
                                        log=lambda *_: None)

    assert info["base_token"] == "basNew"
    assert info["task_table_id"] == TBL
    assert info["prompt_table_id"] == TBL_P
    assert info["review_view_url"] == f"https://x.feishu.cn/base/basNew?table={TBL}"
    assert info["prompt_view_url"] == f"https://x.feishu.cn/base/basNew?table={TBL_P}"
    assert len(world.created_bases) == 1
    # 建 Base 时直接带上「商品图工作台」+ 新字段
    fields_arg = json.loads(world.created_bases[0][
        world.created_bases[0].index("--fields") + 1])
    assert [f["name"] for f in fields_arg][:2] == ["款名", "状态"]
    # 第二张表「品类提示词」自动建好并灌入 5 个品类默认提示词
    assert world.created_tables == [("品类提示词", TBL_P)]
    prompt_rows = world.records[TBL_P]
    assert len(prompt_rows) == 5
    keys = [row["fields"][prompt_board.COL_KEY] for row in prompt_rows]
    assert keys == ["outerwear", "pants", "top", "dress", "accessory"]
    top_row = next(r["fields"] for r in prompt_rows if r["fields"][prompt_board.COL_KEY] == "top")
    assert top_row[prompt_board.COL_CATEGORY] == "上衣"
    assert "罗纹" in top_row["材质与纹理要点"]
    assert top_row[prompt_board.COL_ENABLED] == [prompt_board.ENABLED_YES]
    acc_row = next(r["fields"] for r in prompt_rows
                   if r["fields"][prompt_board.COL_KEY] == "accessory")
    assert acc_row[prompt_board.COL_ALIASES] == "bag、tie"

    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert saved["board"]["base_token"] == "basNew"
    assert saved["board"]["task_table_id"] == TBL
    assert saved["board"]["prompt_table_id"] == TBL_P
    assert saved["board"]["prompt_view_url"].endswith(f"table={TBL_P}")
    assert "image_table_id" not in saved["board"]
    assert saved["board"]["max_tasks"] == 3
    assert saved["board"]["enabled"] is True

    runner2 = FakeWorld(tables=[{"table_id": TBL, "name": "商品图工作台"},
                                {"table_id": TBL_P, "name": "品类提示词"}],
                        prompt_records=_prompt_records())
    setup_board.initialize_board(config_path, check_only=True, run_fn=runner2.handler,
                                 log=lambda *_: None)
    assert not runner2.created_bases and not runner2.created_tables


def test_initialize_board_adds_missing_field_and_select_option(tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"board": {"enabled": True}}, allow_unicode=True),
                           encoding="utf-8")
    world = FakeWorld(tables=[{"table_id": TBL, "name": "商品图工作台"},
                              {"table_id": TBL_P, "name": "品类提示词"}],
                      prompt_records=_prompt_records())
    world.workbench_fields = [f for f in world.workbench_fields if f["name"] != "备注"]
    for item in world.workbench_fields:
        if item["name"] == "主图审核":
            item["options"] = [{"name": "待审核"}, {"name": "合格"}]

    setup_board.initialize_board(config_path, run_fn=world.handler, log=lambda *_: None)

    assert [[f["name"] for f in batch] for batch in world.field_creates] == [["备注"]]
    assert world.options == [{"operations": [{"operation": "add", "name": "不合格"},
                                             {"operation": "add", "name": "不适用"}]}]
    # 提示词表已有 5 行，不重复灌入
    assert len(world.records[TBL_P]) == 5


def test_initialize_board_drops_legacy_tables_when_asked(tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"board": {"enabled": True}}, allow_unicode=True),
                           encoding="utf-8")
    world = FakeWorld(tables=[
        {"table_id": TBL, "name": "商品图工作台"},
        {"table_id": TBL_P, "name": "品类提示词"},
        {"table_id": "tblTaskOld", "name": "商品任务"},
        {"table_id": "tblImgOld", "name": "图片明细"},
    ], prompt_records=_prompt_records())

    info = setup_board.initialize_board(config_path, drop_legacy=True,
                                        run_fn=world.handler, log=lambda *_: None)
    assert world.deleted_tables == ["tblTaskOld", "tblImgOld"]
    assert info["removed_tables"] == ["商品任务", "图片明细"]


def test_initialize_board_reports_uninitialized_on_check(tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"board": {"enabled": True}}, allow_unicode=True),
                           encoding="utf-8")
    with pytest.raises(BoardError):
        setup_board.initialize_board(config_path, check_only=True, run_fn=FakeRunner(
            lambda cmd: _ok({})))


def test_fast_path_seeds_missing_prompt_rows_only(tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"board": {
        "enabled": True, "base_token": "basNew", "task_table_id": TBL,
        "prompt_table_id": TBL_P,
    }}, allow_unicode=True), encoding="utf-8")
    world = FakeWorld(tables=[{"table_id": TBL, "name": "商品图工作台"},
                              {"table_id": TBL_P, "name": "品类提示词"}],
                      prompt_records=_prompt_records(("outerwear", "pants", "top")))

    info = setup_board.initialize_board(config_path, run_fn=world.handler,
                                        log=lambda *_: None)

    assert not world.created_bases and not world.created_tables
    assert info["checked"] is True
    keys = [row["fields"][prompt_board.COL_KEY] for row in world.records[TBL_P]]
    assert keys == ["outerwear", "pants", "top", "dress", "accessory"]


def test_new_table_view_is_polished_to_workflow_order(tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"board": {"enabled": True}}, allow_unicode=True),
                           encoding="utf-8")
    world = FakeWorld()

    setup_board.initialize_board(config_path, run_fn=world.handler, log=lambda *_: None)

    by_table: dict[str, list[tuple[str, dict]]] = {}
    for sub, table_id, payload in world.view_calls:
        by_table.setdefault(table_id, []).append((sub, payload))

    wb_calls = by_table[TBL]
    assert [name for name, _ in wb_calls] == ["+view-set-visible-fields", "+view-set-style"]
    assert wb_calls[0][1]["visible_fields"] == [
        spec["name"] for spec in board_sync.workbench_fields()]
    assert wb_calls[1][1]["row_height"] == "extra_tall"
    widths = {item["field"]: item["width"] for item in wb_calls[1][1]["field_widths"]}
    assert widths["款名"] == 150 and widths["主图审核"] == 110

    prompt_calls = by_table[TBL_P]
    assert [name for name, _ in prompt_calls] == [
        "+view-set-visible-fields", "+view-set-style"]
    assert prompt_calls[0][1]["visible_fields"] == [
        spec["name"] for spec in prompt_board.prompt_fields()]
    assert prompt_calls[1][1]["row_height"] == "tall"
    p_widths = {item["field"]: item["width"] for item in prompt_calls[1][1]["field_widths"]}
    assert p_widths["品类"] == 110 and p_widths["版型要求"] == 420


def test_review_url_composition():
    assert setup_board._view_url("https://x.feishu.cn/base/bas1?table=tblA", "tblB") == \
        "https://x.feishu.cn/base/bas1?table=tblB"
    assert setup_board._view_url("", "tblB") == ""