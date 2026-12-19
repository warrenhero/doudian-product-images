import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from pipeline import board_sync, state
from pipeline.board_sync import (BAD, COL_DETAIL, COL_DETAIL_34, COL_FAILURE, COL_INFO,
                                 COL_MAIN, COL_MAIN_34, COL_NOTE, COL_ORIGINAL, COL_PRODUCT,
                                 COL_REASON_DETAIL, COL_REASON_MAIN, COL_REASON_WASH,
                                 COL_REVIEW_DETAIL, COL_REVIEW_MAIN, COL_REVIEW_WASH,
                                 COL_SIZE, COL_SPEC, COL_STATUS, COL_WASH, COL_WHITE, NA, OK,
                                 PENDING, product_info, status_label)
from pipeline.orchestrator import Orchestrator, task_id_of
from pipeline.select import Selection
from pipeline.store import Decision, Store, Task

TBL = "tblWB"


def _img(path: Path, color=(255, 255, 255)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (32, 32), color).save(path)
    return path


class FakeBoard:
    task_table_id = TBL

    def __init__(self):
        self.records: list[dict] = []
        self.uploads: list[tuple[str, str, str, str]] = []
        self.removals: list[tuple[str, str, list[str]]] = []
        self._seq = 0

    def list_records(self, table_id: str) -> list[dict]:
        return [{"record_id": r["record_id"], "fields": dict(r["fields"])}
                for r in self.records]

    def batch_create(self, table_id: str, rows: list[dict]) -> list[str]:
        ids = []
        for fields in rows:
            self._seq += 1
            rid = f"rec{self._seq}"
            self.records.append({"record_id": rid, "fields": dict(fields)})
            ids.append(rid)
        return ids

    def batch_update(self, table_id: str, updates: dict[str, dict]) -> None:
        by_id = {r["record_id"]: r for r in self.records}
        for rid, fields in updates.items():
            by_id[rid]["fields"].update(fields)

    def upload_attachment(self, table_id: str, record_id: str, field: str, path: Path) -> None:
        self.uploads.append((table_id, record_id, field, str(path)))
        row = next(r for r in self.records if r["record_id"] == record_id)
        cell = list(row["fields"].get(field) or [])
        cell.append({"file_token": f"tok{len(self.uploads)}", "name": path.name})
        row["fields"][field] = cell

    def remove_attachment(self, table_id: str, record_id: str, field: str,
                          file_tokens: list[str]) -> None:
        self.removals.append((field, record_id, list(file_tokens)))
        row = next(r for r in self.records if r["record_id"] == record_id)
        drop = set(file_tokens)
        row["fields"][field] = [item for item in (row["fields"].get(field) or [])
                                if item.get("file_token") not in drop]


def _setup(tmp_path: Path, *, status: str = state.ARCHIVED, upload_images: bool = True,
           with_details: bool = True, with_wash: bool = True):
    product = tmp_path / "商品素材库" / "A123"
    source = product / "01_原始资料"
    source.mkdir(parents=True)
    _img(source / "主图原图.png")
    details = []
    if with_details:
        for index in (1, 2):
            _img(source / f"细节原图{index}.png")
            details.append(f"细节原图{index}.png")
    purposes = {}
    if with_wash:
        _img(source / "水洗标.png")
        purposes["水洗标.png"] = "wash_label"
    _img(source / "尺码原图.png")
    purposes["尺码原图.png"] = "model_size"

    finals = product / "03_成图"
    _img(finals / "主图" / "01_主图.png")
    _img(finals / "主图3x4" / "01_主图.png")
    _img(finals / "白底图" / "白底图.jpg")
    _img(finals / "规格图" / "规格图.jpg")
    _img(finals / "水洗标" / "01_水洗标.jpg")
    _img(finals / "细节图" / "01_细节图.jpg")
    _img(finals / "细节图" / "02_细节图.jpg")
    _img(finals / "细节图3x4" / "01_细节图.jpg")
    _img(finals / "细节图3x4" / "02_细节图.jpg")
    _img(finals / "模特尺码图" / "尺码图.jpg")
    _img(finals / "模特尺码图3x4" / "尺码图.jpg")

    tid = task_id_of(product)
    (tmp_path / ".state").mkdir(parents=True, exist_ok=True)
    store = Store(tmp_path / ".state" / "state.db")
    store.init()
    store.upsert_task(Task(tid, "A123", str(product), status, 1, "fp", 1000.0, review_round=1))
    selection = Selection("主图原图.png", details, category="top", material="棉",
                          purposes=purposes)
    store.append_event(tid, "selected", json.dumps(
        {"version": 1, "selection": selection.__dict__}, ensure_ascii=False), 0.5)

    board = FakeBoard()
    cfg = SimpleNamespace(staging_root=tmp_path / "staging", state_root=tmp_path / ".state",
                          input_dir="01_原始资料", variants=("iron",),
                          board=SimpleNamespace(upload_images=upload_images))
    return cfg, store, board, store.get_task(tid), product, finals


class FakeOrch:
    def __init__(self):
        self.actions: list = []
        self.replays: list = []

    def handle_card_action(self, action) -> str:
        self.actions.append(action)
        return "accepted"

    def handlers(self) -> dict:
        return {"reject_items": self.replays.append}


def _row(board: FakeBoard) -> dict:
    return board.records[0]["fields"]


def test_push_projects_one_row_with_roles_attachments_and_review_defaults(tmp_path):
    cfg, store, board, task, _product, _finals = _setup(tmp_path)

    stats = board_sync.push(cfg, store, board, log=lambda *_: None)

    assert stats["task_created"] == 1 and stats["errors"] == 0
    assert len(board.records) == 1
    row = _row(board)
    assert row[COL_PRODUCT] == "A123"
    assert row[COL_STATUS] == ["待审核"]
    assert "品类：上衣" in row[COL_INFO] and "材质：棉" in row[COL_INFO]
    assert row[COL_REVIEW_MAIN] == [PENDING]
    assert row[COL_REVIEW_DETAIL] == [PENDING]
    assert row[COL_REVIEW_WASH] == [PENDING]
    assert row[COL_REASON_MAIN] == "" and row[COL_REASON_DETAIL] == ""
    # 9 个附件列：原图 1 + 主图 1 + 主图3:4 1 + 白底 1 + 规格 1 + 细节 2 + 细节3:4 2 + 水洗标 1 + 尺码图 2
    assert stats["attachments_uploaded"] == 12
    for col in (COL_ORIGINAL, COL_MAIN, COL_MAIN_34, COL_WHITE, COL_SPEC,
                COL_DETAIL, COL_DETAIL_34, COL_WASH, COL_SIZE):
        assert row.get(col), col
    assert len(row[COL_DETAIL]) == 2 and len(row[COL_SIZE]) == 2

    again = board_sync.push(cfg, store, board, log=lambda *_: None)
    assert again == {"task_created": 0, "task_updated": 0, "attachments_uploaded": 0,
                     "attachments_removed": 0, "errors": 0}
    assert len(board.records) == 1 and len(board.uploads) == 12


def test_push_without_cloud_images_skips_attachments(tmp_path):
    cfg, store, board, _task, _product, _finals = _setup(tmp_path, upload_images=False)
    stats = board_sync.push(cfg, store, board, log=lambda *_: None)
    assert stats["attachments_uploaded"] == 0
    assert board.uploads == []
    assert COL_MAIN not in _row(board)


def test_pull_approves_when_all_three_groups_ok_then_push_marks_done(tmp_path):
    cfg, store, board, task, _product, _finals = _setup(tmp_path)
    board_sync.push(cfg, store, board, log=lambda *_: None)
    row = board.records[0]["fields"]
    row[COL_REVIEW_MAIN] = [OK]
    row[COL_REVIEW_DETAIL] = [OK]
    row[COL_REVIEW_WASH] = [OK]
    orch = FakeOrch()

    stats = board_sync.pull(cfg, store, orch, board, log=lambda *_: None)

    assert stats["accepted"] == 1
    action = orch.actions[0]
    assert (action.action, action.task_id, action.version, action.review_round) == \
        ("approve", task.task_id, 1, 1)
    assert action.form_value is None and action.operator == "审核表"
    assert store.put_decision(action.task_id, action.version, action.action,
                              action.operator, action.ts, review_round=action.review_round) is True
    board_sync.push(cfg, store, board, log=lambda *_: None)
    assert _row(board)[COL_STATUS] == ["已完成"]


def test_pull_reject_group_maps_to_all_keys_of_that_group(tmp_path):
    cfg, store, board, _task, _product, _finals = _setup(tmp_path)
    board_sync.push(cfg, store, board, log=lambda *_: None)
    row = board.records[0]["fields"]
    row[COL_REVIEW_MAIN] = [OK]
    row[COL_REVIEW_DETAIL] = [BAD]
    row[COL_REASON_DETAIL] = "褶皱没熨平"
    row[COL_REVIEW_WASH] = [OK]
    orch = FakeOrch()

    stats = board_sync.pull(cfg, store, orch, board, log=lambda *_: None)

    assert stats["accepted"] == 1
    action = orch.actions[0]
    assert action.action == "reject_items"
    assert action.form_value == {"rejections": {"detail:1": "褶皱没熨平",
                                                 "detail:2": "褶皱没熨平"}}
    assert action.review_round == 1


def test_pull_waits_when_reject_reason_missing(tmp_path):
    cfg, store, board, _task, _product, _finals = _setup(tmp_path)
    board_sync.push(cfg, store, board, log=lambda *_: None)
    row = board.records[0]["fields"]
    row[COL_REVIEW_MAIN] = [OK]
    row[COL_REVIEW_DETAIL] = [BAD]
    row[COL_REASON_DETAIL] = "  "
    row[COL_REVIEW_WASH] = [OK]
    orch = FakeOrch()

    stats = board_sync.pull(cfg, store, orch, board, log=lambda *_: None)

    assert stats["missing_reason"] == 1 and orch.actions == []


def test_push_marks_inapplicable_groups_na_and_pull_only_needs_applicable(tmp_path):
    cfg, store, board, _task, _product, _finals = _setup(
        tmp_path, with_details=False, with_wash=False)
    board_sync.push(cfg, store, board, log=lambda *_: None)
    row = board.records[0]["fields"]
    assert row[COL_REVIEW_MAIN] == [PENDING]
    assert row[COL_REVIEW_DETAIL] == [NA]
    assert row[COL_REVIEW_WASH] == [NA]

    row[COL_REVIEW_MAIN] = [OK]
    orch = FakeOrch()
    stats = board_sync.pull(cfg, store, orch, board, log=lambda *_: None)
    assert stats["accepted"] == 1 and orch.actions[0].action == "approve"


def test_pull_skips_row_when_task_not_in_review_state(tmp_path):
    cfg, store, board, task, _product, _finals = _setup(tmp_path)
    board_sync.push(cfg, store, board, log=lambda *_: None)
    row = board.records[0]["fields"]
    row[COL_REVIEW_MAIN] = row[COL_REVIEW_DETAIL] = row[COL_REVIEW_WASH] = [OK]
    store.upsert_task(replace(task, status=state.QUEUED))
    orch = FakeOrch()

    stats = board_sync.pull(cfg, store, orch, board, log=lambda *_: None)
    assert stats["accepted"] == 0 and orch.actions == []


def test_pull_replays_reject_items_when_decision_exists_without_handler(tmp_path):
    cfg, store, board, task, _product, _finals = _setup(tmp_path)
    board_sync.push(cfg, store, board, log=lambda *_: None)
    row = board.records[0]["fields"]
    row[COL_REVIEW_MAIN] = [OK]
    row[COL_REVIEW_DETAIL] = [BAD]
    row[COL_REASON_DETAIL] = "偏色"
    row[COL_REVIEW_WASH] = [OK]
    # 上次 put_decision 之后、handler 之前崩了：决策在，任务仍 archived
    store.put_decision(task.task_id, 1, "reject_items", "审核表", 1.0, review_round=1)
    orch = FakeOrch()

    stats = board_sync.pull(cfg, store, orch, board, log=lambda *_: None)

    assert stats["replayed"] == 1 and orch.actions == []
    assert len(orch.replays) == 1
    assert orch.replays[0].form_value == {"rejections": {"detail:1": "偏色",
                                                          "detail:2": "偏色"}}

    store.upsert_task(replace(store.get_task(task.task_id), status=state.QUEUED))
    again = board_sync.pull(cfg, store, orch, board, log=lambda *_: None)
    assert again["replayed"] == 0 and len(orch.replays) == 1


def test_push_writes_note_when_done_round_changed_in_table(tmp_path):
    cfg, store, board, task, _product, _finals = _setup(tmp_path)
    board_sync.push(cfg, store, board, log=lambda *_: None)
    store.put_decision(task.task_id, 1, "approve", "审核表", 1.0, review_round=1)
    board_sync.push(cfg, store, board, log=lambda *_: None)
    assert _row(board)[COL_STATUS] == ["已完成"]

    row = board.records[0]["fields"]
    row[COL_REVIEW_DETAIL] = [BAD]
    row[COL_REASON_DETAIL] = "后来改的"
    board_sync.push(cfg, store, board, log=lambda *_: None)

    assert _row(board)[COL_STATUS] == ["已完成"]
    assert "已按「合格」结案" in _row(board)[COL_NOTE] and "未生效" in _row(board)[COL_NOTE]
    assert "重做 A123" in _row(board)[COL_NOTE]
    # 审核人填的列不被 push 覆盖
    assert row[COL_REVIEW_DETAIL] == [BAD]


def test_new_round_resets_review_fields_and_replaces_changed_attachments(tmp_path):
    cfg, store, board, task, _product, finals = _setup(tmp_path)
    board_sync.push(cfg, store, board, log=lambda *_: None)
    assert len(board.uploads) == 12

    # 模拟审核打回后重做完成：轮次 +1，细节图换了新图
    row = board.records[0]["fields"]
    row[COL_REVIEW_MAIN] = [OK]
    row[COL_REVIEW_DETAIL] = [BAD]
    row[COL_REASON_DETAIL] = "重拍"
    row[COL_REVIEW_WASH] = [OK]
    _img(finals / "细节图" / "01_细节图.jpg", color=(200, 10, 10))
    store.upsert_task(replace(task, status=state.ARCHIVED, review_round=2))

    stats = board_sync.push(cfg, store, board, log=lambda *_: None)

    row = board.records[0]["fields"]
    assert row[COL_STATUS] == ["待审核"]
    assert row[COL_REVIEW_MAIN] == [PENDING] and row[COL_REVIEW_DETAIL] == [PENDING]
    assert row[COL_REVIEW_WASH] == [PENDING]
    assert row[COL_REASON_DETAIL] == ""
    # 细节图列：旧 2 个附件被移除，重新上传 2 个；其他列不动
    assert stats["attachments_removed"] == 1 and stats["attachments_uploaded"] == 2
    assert board.removals[0][0] == COL_DETAIL and len(board.removals[0][2]) == 2
    assert len(row[COL_DETAIL]) == 2
    assert all("细节图" in item["name"] for item in row[COL_DETAIL])


def test_status_label_mapping():
    base = Task("t", "p", "/tmp/p", state.QUEUED, 1, "fp", 1.0, review_round=1)
    reject = Decision("t", 1, 1, "reject_items", "x", 1.0)
    approve = Decision("t", 1, 1, "approve", "x", 1.0)
    assert status_label(base, None) == "待处理"
    assert status_label(base, reject) == "需返工"
    assert status_label(replace(base, status=state.REFINING), None) == "处理中"
    assert status_label(replace(base, status=state.AWAITING_REVIEW), None) == "待审核"
    archived = replace(base, status=state.ARCHIVED)
    assert status_label(archived, None) == "待审核"
    assert status_label(archived, approve) == "已完成"
    assert status_label(archived, reject) == "需返工"
    assert status_label(replace(archived, staging_only=True), None) == "已完成"
    assert status_label(replace(base, status=state.FAILED), None) == "失败"
    assert status_label(replace(base, status=state.MANUAL_REQUIRED), None) == "需人工"
    assert status_label(replace(base, status=state.EXPIRED), None) == "已过期"
    assert status_label(replace(base, status=state.HISTORY), None) == ""


def test_product_info_formats_category_material_and_colors():
    selection = Selection("a.png", ["b.png"], category="outerwear", material="羊毛",
                          multi_color=True,
                          colors=[SimpleNamespace(name="黑色", main="a.png"),
                                  SimpleNamespace(name="白色", main="c.png")],
                          purposes={"w.png": "wash_label", "s.png": "model_size"})
    text = product_info(selection)
    assert text.startswith("品类：外套｜材质：羊毛｜颜色：黑色、白色")
    assert "水洗标 1 张" in text and "含尺码表" in text
    assert product_info(None) == ""


def test_review_url_prefers_board_table_link():
    task = SimpleNamespace(task_id="t", version=1, review_round=1)
    cfg = SimpleNamespace(
        board=SimpleNamespace(enabled=True, review_view_url="https://x/base/b?table=tbl"),
        review=SimpleNamespace(enabled=False))
    assert Orchestrator._review_url(SimpleNamespace(cfg=cfg), task, 1) == \
        "https://x/base/b?table=tbl"

    cfg = SimpleNamespace(
        board=SimpleNamespace(enabled=True, review_view_url=""),
        review=SimpleNamespace(enabled=False))
    assert Orchestrator._review_url(SimpleNamespace(cfg=cfg), task, 1) is None