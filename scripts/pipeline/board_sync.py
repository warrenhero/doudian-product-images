"""单表工作台：把 SQLite 状态库投影到一张飞书多维表「商品图工作台」，并把表里的审核列回流成决策。

形态参考豆包工作案例库的三个案例：
- 案例 55：一行一款，原始图与成品图都在同一行的附件列（「产品白底图」直接回填）；
- 案例 340：状态列驱动（待处理 → 处理中 → 待审核 → 已完成；失败写原因改回待处理）；
- 案例 273：一张表按列推进，列按工种角色分组（精修师 → 产品摄影师 → 视觉设计师），
  每个角色列下挂该角色的成品图与审核结论。

约定：
- push：store → 表。每款一行（主键「款名」）；状态、商品信息、成品图附件、审核列初始化；
- pull：表 → orch.handle_card_action。三组审核全「合格」= approve；任一组「不合格」+ 理由 =
  reject_items（该组对应的图全部重做、版本不变）；「不合格」没填理由不提交；「不适用」跳过；
- 事实源仍是 `.state/state.db`：表可删了重建；审核列归审核人，push 只在「新一轮」时重置；
- 补偿：决策已落库但 handler 未跑（决策在、任务仍在待审核/已归档）时 pull 直接重放 handler；
  本轮已按合格结案后表里又被改成不合格，push 在「备注」写明未生效，不静默吞掉。
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from pipeline import staging as staging_mod
from pipeline import state
from pipeline.callbacks import CardAction
from pipeline.orchestrator import product_key
from pipeline.select import Selection
from pipeline.settle import input_root
from pipeline.state_paths import state_file

TABLE_NAME = "商品图工作台"

# ---- 表头列 ----------------------------------------------------------------
COL_PRODUCT = "款名"
COL_STATUS = "状态"
COL_INFO = "商品信息"
COL_ORIGINAL = "原始主图"
COL_UPDATED = "更新时间"
COL_FAILURE = "失败原因"
COL_NOTE = "备注"

# 角色列（案例 273：一张表按列推进，每列一个工种）
COL_MAIN = "精修师 · 主图"
COL_MAIN_34 = "精修师 · 主图3:4"
COL_WHITE = "精修师 · 白底图"
COL_SPEC = "精修师 · 规格图"
COL_DETAIL = "产品摄影师 · 细节图"
COL_DETAIL_34 = "产品摄影师 · 细节图3:4"
COL_WASH = "视觉设计师 · 水洗标"
COL_SIZE = "视觉设计师 · 尺码图"

COL_REVIEW_MAIN = "主图审核"
COL_REASON_MAIN = "主图不合格理由"
COL_REVIEW_DETAIL = "细节图审核"
COL_REASON_DETAIL = "细节图不合格理由"
COL_REVIEW_WASH = "水洗标审核"
COL_REASON_WASH = "水洗标不合格理由"

PENDING = "待审核"
OK = "合格"
BAD = "不合格"
NA = "不适用"

STATUS_OPTIONS = ("待处理", "处理中", "待审核", "已完成", "需返工", "失败", "需人工", "已过期", "已驳回")
REVIEW_OPTIONS = (PENDING, OK, BAD, NA)

# 审核分组：group -> (审核列, 理由列, 显示名, 角色名)
REVIEW_GROUPS = (
    ("main", COL_REVIEW_MAIN, COL_REASON_MAIN, "主图", "精修师"),
    ("detail", COL_REVIEW_DETAIL, COL_REASON_DETAIL, "细节图", "产品摄影师"),
    ("wash", COL_REVIEW_WASH, COL_REASON_WASH, "水洗标", "视觉设计师"),
)

# 附件列 -> final files 字典里的键
ATTACH_COLUMNS = (
    (COL_ORIGINAL, "original"),
    (COL_MAIN, "主图"),
    (COL_MAIN_34, "主图3x4"),
    (COL_WHITE, "白底图"),
    (COL_SPEC, "规格图"),
    (COL_DETAIL, "细节图"),
    (COL_DETAIL_34, "细节图3x4"),
    (COL_WASH, "水洗标"),
    (COL_SIZE, "尺码图"),
)

# 03_成图 子目录 -> 附件列分组键（尺码图两个画幅合并到一列）
FINAL_DIRS = {
    "主图": ("主图",),
    "主图3x4": ("主图3x4",),
    "白底图": ("白底图",),
    "规格图": ("规格图",),
    "细节图": ("细节图",),
    "细节图3x4": ("细节图3x4",),
    "水洗标": ("水洗标",),
    "尺码图": ("模特尺码图", "模特尺码图3x4"),
}

CATEGORY_ZH = {"outerwear": "外套", "pants": "裤子", "top": "上衣", "dress": "连衣裙",
               "accessory": "配饰", "tie": "领带"}

BOARD_STATE_FILE = "board_map.json"

_RUNNING_BUSY = {state.SELECTING, state.REFINING, state.LAYING_OUT, state.VERIFYING,
                 state.ARCHIVING, state.APPROVED}
_REVIEW_STATES = {state.AWAITING_REVIEW, state.REMINDED, state.ARCHIVED}


# ------------------------------------------------------------------ 表结构（建表用）

def workbench_fields() -> list[dict]:
    """「商品图工作台」表的完整字段（顺序即表格列顺序）。"""
    review_select = {"type": "select", "multiple": False,
                     "options": [{"name": name} for name in REVIEW_OPTIONS]}
    return [
        {"name": COL_PRODUCT, "type": "text"},
        {"name": COL_STATUS, "type": "select", "multiple": False,
         "options": [{"name": name} for name in STATUS_OPTIONS]},
        {"name": COL_INFO, "type": "text"},
        {"name": COL_ORIGINAL, "type": "attachment", "description": "原始资料里被选为主图的原图"},
        {"name": COL_UPDATED, "type": "datetime"},
        {"name": COL_FAILURE, "type": "text"},
        {"name": COL_NOTE, "type": "text"},

        {"name": COL_MAIN, "type": "attachment",
         "description": "精修师：白底正视图 / 主图成品（1:1，多色款含组合图）"},
        {"name": COL_MAIN_34, "type": "attachment", "description": "精修师：主图 3:4（随主图派生）"},
        {"name": COL_WHITE, "type": "attachment", "description": "精修师：白底图"},
        {"name": COL_SPEC, "type": "attachment", "description": "精修师：规格图"},
        {"name": COL_REVIEW_MAIN, **review_select},
        {"name": COL_REASON_MAIN, "type": "text"},

        {"name": COL_DETAIL, "type": "attachment", "description": "产品摄影师：细节特写图"},
        {"name": COL_DETAIL_34, "type": "attachment", "description": "产品摄影师：细节图 3:4（随细节图派生）"},
        {"name": COL_REVIEW_DETAIL, **review_select},
        {"name": COL_REASON_DETAIL, "type": "text"},

        {"name": COL_WASH, "type": "attachment", "description": "视觉设计师：水洗标美化成品"},
        {"name": COL_SIZE, "type": "attachment", "description": "视觉设计师：模特尺码图（1:1 与 3:4）"},
        {"name": COL_REVIEW_WASH, **review_select},
        {"name": COL_REASON_WASH, "type": "text"},
    ]


# ------------------------------------------------------------------ 单元格归一化

def cell_text(value) -> str:
    """把飞书单元格值归一成纯文本：文本/数字/单选数组/富文本对象都认。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return cell_text(value[0]) if value else ""
    if isinstance(value, dict):
        for key in ("text", "name", "value", "label"):
            item = value.get(key)
            if isinstance(item, str) and item.strip():
                return item.strip()
        return ""
    return str(value).strip()


def local_ts_text(ts: float) -> str:
    """把编排器的本地时钟秒（time.time()-time.timezone）转成飞书 datetime 文本。"""
    if not ts:
        return ""
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _cells_equal(current, desired) -> bool:
    if isinstance(desired, list):
        return cell_text(current) == cell_text(desired)
    if isinstance(desired, bool):
        return bool(current) == desired
    if isinstance(desired, (int, float)):
        try:
            return abs(float(current) - float(desired)) < 1e-9
        except (TypeError, ValueError):
            return False
    return cell_text(current) == cell_text(desired)


def _changed_fields(existing: dict, desired: dict) -> dict:
    """返回需要更新的字段子集（datetime 列仅在其他列变化时随更新一起写）。"""
    changed: dict = {}
    for key, want in desired.items():
        if key == COL_UPDATED:
            continue
        if not _cells_equal(existing.get(key), want):
            changed[key] = want
    if changed and desired.get(COL_UPDATED):
        changed[COL_UPDATED] = desired[COL_UPDATED]
    return changed


def _load_board_state(cfg) -> dict:
    try:
        data = json.loads(state_file(cfg, BOARD_STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_board_state(cfg, data: dict) -> None:
    path = state_file(cfg, BOARD_STATE_FILE)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _log(log, text: str) -> None:
    if log is not None:
        log(text)


# ------------------------------------------------------------------ store 读取辅助

def _selection(store, task) -> Selection | None:
    data = store.get_selection("selected", task.task_id, task.version)
    if isinstance(data, dict):
        try:
            return Selection.from_dict(data)
        except Exception:
            pass
    for event in reversed(store.list_events(task.task_id)):
        if event.kind != "selected":
            continue
        try:
            payload = json.loads(event.payload)
        except ValueError:
            continue
        if payload.get("version") != task.version:
            continue
        try:
            return Selection.from_dict(payload.get("selection") or {})
        except Exception:
            continue
    return None


def _latest_failed_reason(store, task_id: str) -> str:
    for event in reversed(store.list_events(task_id)):
        if event.kind != "failed":
            continue
        try:
            payload = json.loads(event.payload)
        except ValueError:
            return ""
        return str(payload.get("reason") or "")
    return ""


def _wash_names(selection: Selection | None) -> list[str]:
    if selection is None:
        return []
    return sorted(Path(name).name for name, purpose in selection.purposes.items()
                  if purpose == "wash_label")


def _group_keys(selection: Selection | None) -> dict[str, list[str]]:
    """审核分组 -> 该组对应的 review 键（与 orchestrator.review_keys 的键一致）。"""
    if selection is None:
        return {"main": [], "detail": [], "wash": []}
    if selection.multi_color and selection.colors:
        main_keys = [f"main:{group.name}" for group in selection.colors if group.name]
    else:
        main_keys = ["main"]
    detail_keys = [f"detail:{i}" for i in range(1, len(selection.details) + 1)]
    wash_keys = [f"wash:{i}" for i in range(1, len(_wash_names(selection)) + 1)]
    return {"main": main_keys, "detail": detail_keys, "wash": wash_keys}


def _applicable_groups(selection: Selection | None) -> set[str]:
    if selection is None:
        return {"main"}
    groups = {"main"}
    if selection.details:
        groups.add("detail")
    if _wash_names(selection):
        groups.add("wash")
    return groups


def product_info(selection: Selection | None) -> str:
    """「商品信息」文本：品类｜材质｜颜色｜张数，对应案例 55 的「产品信息」列。"""
    if selection is None:
        return ""
    parts: list[str] = []
    if selection.category:
        parts.append("品类：" + CATEGORY_ZH.get(selection.category, str(selection.category)))
    if selection.material:
        parts.append("材质：" + str(selection.material))
    if selection.multi_color and selection.colors:
        names = [group.name for group in selection.colors if group.name]
        if names:
            parts.append("颜色：" + "、".join(names))
    if selection.details:
        parts.append(f"细节图 {len(selection.details)} 张")
    wash = _wash_names(selection)
    if wash:
        parts.append(f"水洗标 {len(wash)} 张")
    if any(purpose == "model_size" for purpose in (selection.purposes or {}).values()):
        parts.append("含尺码表")
    return "｜".join(parts)


def _active_tasks(store) -> dict:
    """每个款名取最新的非 history 任务作为工作台里的那一行。"""
    latest: dict = {}
    for task in store.list_tasks():
        if task.status == state.HISTORY:
            continue
        current = latest.get(task.product)
        if current is None or (task.updated_at, task.task_id) > (current.updated_at, current.task_id):
            latest[task.product] = task
    return latest


def status_label(task, decision) -> str:
    """store 任务状态 + 当前轮决策 → 表「状态」单选。空串表示不写表（history）。"""
    status = task.status
    if status == state.HISTORY:
        return ""
    if status in (state.AWAITING_REVIEW, state.REMINDED):
        return "待审核"
    if status == state.ARCHIVED:
        if task.staging_only:
            return "已完成"
        if decision is None:
            return "待审核"
        if decision.action in ("approve", "approve_selected"):
            return "已完成"
        if decision.action == "reject_items":
            return "需返工"
        return "待审核"
    if status == state.FAILED:
        return "失败"
    if status in (state.MANUAL_REQUIRED, state.HANDED_OFF):
        return "需人工"
    if status == state.EXPIRED:
        return "已过期"
    if status == state.REJECTED:
        return "已驳回"
    if decision is not None and decision.action == "reject_items":
        return "需返工"
    if status in _RUNNING_BUSY:
        return "处理中"
    return "待处理"


# ------------------------------------------------------------------ 成品文件收集

def _final_files(cfg, store, task) -> dict[str, list[Path]]:
    """按附件列分组给出当前成品文件：归档后读 03_成图，归档前退回暂存 final_targets。"""
    result: dict[str, list[Path]] = {}
    selection = _selection(store, task)
    if selection is None:
        return result
    source = input_root(Path(task.dir), cfg.input_dir)
    main = source / Path(selection.main).name
    result["original"] = [main] if main.is_file() else []

    finals = Path(task.dir) / "03_成图"
    if finals.is_dir():
        for key, subs in FINAL_DIRS.items():
            paths: list[Path] = []
            for sub in subs:
                folder = finals / sub
                if folder.is_dir():
                    paths.extend(sorted(p for p in folder.iterdir() if p.is_file()))
            if paths:
                result[key] = paths
    if any(key != "original" for key in result):
        return result

    vdir = Path(cfg.staging_root) / product_key(Path(task.dir)) / f"v{task.version}"
    chosen = store.get_selection("review_selection", task.task_id, task.version,
                                 review_round=task.review_round)
    chosen = chosen if isinstance(chosen, dict) else {}
    variants = tuple(getattr(cfg, "variants", ("iron",)) or ("iron",))
    try:
        targets = staging_mod.final_targets(selection, chosen, variants)
    except Exception:
        targets = []
    rel_to_key = {"主图": "主图", "主图3x4": "主图3x4", "白底图": "白底图", "规格图": "规格图",
                  "细节图": "细节图", "细节图3x4": "细节图3x4", "水洗标": "水洗标",
                  "模特尺码图": "尺码图", "模特尺码图3x4": "尺码图"}
    for sub, src_name, rel in targets:
        key = rel_to_key.get(rel.split("/", 1)[0])
        if not key:
            continue
        path = vdir / sub / src_name
        if path.is_file():
            result.setdefault(key, []).append(path)
    for key in list(result):
        if key != "original":
            result[key] = sorted(set(result[key]))
    return result


def _paths_sig(paths: list[Path]) -> str:
    parts: list[str] = []
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            continue
        parts.append(f"{path.name}:{stat.st_size}:{stat.st_mtime_ns}")
    return "|".join(parts)


def _initial_review_fields(store, task) -> dict:
    """新一轮开始时的审核列初值：适用的组=待审核，不适用的组=不适用。"""
    selection = _selection(store, task)
    applicable = _applicable_groups(selection)
    fields: dict = {}
    for group, review_col, reason_col, _title, _role in REVIEW_GROUPS:
        fields[review_col] = [PENDING if group in applicable else NA]
        fields[reason_col] = ""
    return fields


def _group_verdicts(fields: dict) -> dict[str, tuple[str, str]]:
    return {
        "main": (cell_text(fields.get(COL_REVIEW_MAIN)) or PENDING,
                 cell_text(fields.get(COL_REASON_MAIN))),
        "detail": (cell_text(fields.get(COL_REVIEW_DETAIL)) or PENDING,
                   cell_text(fields.get(COL_REASON_DETAIL))),
        "wash": (cell_text(fields.get(COL_REVIEW_WASH)) or PENDING,
                 cell_text(fields.get(COL_REASON_WASH))),
    }


def _decide(group_verdicts: dict[str, tuple[str, str]], applicable: set[str],
            selection: Selection | None) -> tuple[str, dict]:
    """把表里三组审核结论归成 (action, rejections)。

    action: "approve" / "reject_items" / "missing_reason" / ""（还不能提交）。
    「不适用」跳过；不合格但没填理由 → missing_reason，不提交。
    """
    missing = False
    reasons: dict[str, str] = {}
    all_ok = True
    for group in ("main", "detail", "wash"):
        if group not in applicable:
            continue
        verdict, reason = group_verdicts.get(group, (PENDING, ""))
        if verdict == NA:
            continue
        if verdict == BAD:
            all_ok = False
            if not reason:
                missing = True
            else:
                reasons[group] = reason
        elif verdict != OK:
            all_ok = False
    if missing:
        return "missing_reason", {}
    if reasons:
        keys = _group_keys(selection)
        rejections: dict[str, str] = {}
        for group, reason in reasons.items():
            for key in keys.get(group, []):
                rejections[key] = reason
        if not rejections:
            return "", {}
        return "reject_items", rejections
    if all_ok and any(group in applicable for group in ("main", "detail", "wash")):
        return "approve", {}
    return "", {}


# ------------------------------------------------------------------ push：store → 表

def push(cfg, store, board, *, log=None) -> dict:
    """把 store 当前状态对齐到「商品图工作台」：行字段 upsert + 附件同步（含换图/清空）。"""
    stats = {"task_created": 0, "task_updated": 0, "attachments_uploaded": 0,
             "attachments_removed": 0, "errors": 0}
    upload_images = bool(getattr(cfg.board, "upload_images", True))
    rows = board.list_records(board.task_table_id)
    existing = {cell_text(row["fields"].get(COL_PRODUCT)): row for row in rows
                if cell_text(row["fields"].get(COL_PRODUCT))}

    board_state = _load_board_state(cfg)
    published = board_state.setdefault("published", {})
    uploads = board_state.setdefault("uploads", {})

    task_updates: dict[str, dict] = {}
    task_creates: list[dict] = []
    publish_marks: dict[str, str] = {}
    attach_plan: list[tuple[str, dict[str, list[Path]]]] = []

    for product, task in _active_tasks(store).items():
        decision = store.get_decision(task.task_id, task.version,
                                      review_round=task.review_round)
        label = status_label(task, decision)
        if not label:
            continue
        selection = _selection(store, task)
        existing_row = existing.get(product)
        existing_fields = existing_row["fields"] if existing_row else {}

        note = ""
        if (decision is not None and decision.action in ("approve", "approve_selected")
                and existing_fields
                and any(cell_text(existing_fields.get(col)) == BAD
                        for col in (COL_REVIEW_MAIN, COL_REVIEW_DETAIL, COL_REVIEW_WASH))):
            note = (f"本轮已按「{OK}」结案，后来的修改未生效；"
                    f"要重做请说「重做 {task.product}」")

        desired = {
            COL_PRODUCT: task.product,
            COL_STATUS: [label],
            COL_INFO: product_info(selection),
            COL_FAILURE: _latest_failed_reason(store, task.task_id) if label == "失败" else "",
            COL_NOTE: note,
            COL_UPDATED: local_ts_text(task.updated_at),
        }

        review_state = (task.status in _REVIEW_STATES and decision is None
                        and not task.staging_only)
        marker = f"{task.version}:{task.review_round}"
        reset_review = review_state and published.get(product) != marker
        if reset_review:
            desired.update(_initial_review_fields(store, task))

        if existing_row is None:
            if review_state and not reset_review:
                desired.update(_initial_review_fields(store, task))
            task_creates.append(desired)
        else:
            changed = _changed_fields(existing_fields, desired)
            if changed:
                task_updates[existing_row["record_id"]] = changed

        if reset_review or (existing_row is None and review_state):
            publish_marks[product] = marker
        if upload_images:
            attach_plan.append((product, _final_files(cfg, store, task)))

    new_ids: dict[str, str] = {}
    if task_updates:
        board.batch_update(board.task_table_id, task_updates)
        stats["task_updated"] += len(task_updates)
    if task_creates:
        ids = board.batch_create(board.task_table_id, task_creates)
        for index, rid in enumerate(ids):
            if rid and index < len(task_creates):
                new_ids[task_creates[index][COL_PRODUCT]] = rid
        stats["task_created"] += len(ids)

    for product, files in attach_plan:
        row = existing.get(product)
        record_id = row["record_id"] if row else new_ids.get(product, "")
        if not record_id:
            continue
        fields = row["fields"] if row else {}
        for col, key in ATTACH_COLUMNS:
            paths = files.get(key) or []
            sig = _paths_sig(paths)
            state_key = f"{product}|{col}"
            recorded = uploads.get(state_key)
            if recorded == sig:
                continue
            current_tokens = _attachment_tokens(fields.get(col))
            if current_tokens:
                if recorded is None and sig and len(current_tokens) == len(paths):
                    uploads[state_key] = sig
                    continue
                try:
                    board.remove_attachment(board.task_table_id, record_id, col, current_tokens)
                    stats["attachments_removed"] += 1
                except Exception as exc:
                    stats["errors"] += 1
                    _log(log, f"清理旧附件失败 {state_key}：{exc}")
                    continue
            if not sig:
                uploads.pop(state_key, None)
                continue
            ok_all = True
            for path in paths:
                try:
                    board.upload_attachment(board.task_table_id, record_id, col, path)
                    stats["attachments_uploaded"] += 1
                except Exception as exc:
                    ok_all = False
                    stats["errors"] += 1
                    _log(log, f"附件上传失败 {state_key} {path.name}：{exc}")
            if ok_all:
                uploads[state_key] = sig
            else:
                uploads.pop(state_key, None)

    published.update(publish_marks)
    _save_board_state(cfg, board_state)

    if any(stats[key] for key in ("task_created", "task_updated",
                                  "attachments_uploaded", "attachments_removed")):
        _log(log, "表对齐：" + "，".join(f"{key} {stats[key]}" for key in stats if stats[key]))
    return stats


def _attachment_tokens(value) -> list[str]:
    from pipeline.board import attachment_tokens
    return attachment_tokens(value)


# ------------------------------------------------------------------ pull：表 → 决策

def pull(cfg, store, orch, board, *, log=None) -> dict:
    """读「商品图工作台」的审核列 → 调 orch.handle_card_action()。返回统计。"""
    stats = {"accepted": 0, "already_decided": 0, "stale": 0, "replayed": 0,
             "missing_reason": 0, "ignored": 0}
    rows = board.list_records(board.task_table_id)
    active = _active_tasks(store)

    for row in rows:
        fields = row.get("fields", {})
        product = cell_text(fields.get(COL_PRODUCT))
        if not product:
            continue
        task = active.get(product)
        if task is None:
            continue
        if task.status not in _REVIEW_STATES:
            continue
        decision = store.get_decision(task.task_id, task.version,
                                      review_round=task.review_round)
        selection = _selection(store, task)
        verdicts = _group_verdicts(fields)
        applicable = _applicable_groups(selection)
        action_name, rejections = _decide(verdicts, applicable, selection)

        operator = "审核表"
        if decision is not None:
            if (decision.action == "reject_items" and action_name == "reject_items"
                    and task.status in _REVIEW_STATES):
                # 补偿：上次 put_decision 之后、handler 之前中断 → 直接重放 handler
                handler = orch.handlers().get("reject_items")
                if handler is not None:
                    action = CardAction(task.task_id, task.version, "reject_items",
                                        operator, time.time(),
                                        {"rejections": rejections}, task.review_round)
                    handler(action)
                    stats["replayed"] += 1
                    _log(log, f"表补偿重放 reject_items：{task.task_id} "
                              f"v{task.version} r{task.review_round}")
            continue

        if action_name == "missing_reason":
            stats["missing_reason"] += 1
            _log(log, f"表里有「{BAD}」但没填理由，暂不提交：{task.task_id} "
                      f"v{task.version} r{task.review_round}")
            continue
        if action_name == "reject_items":
            action = CardAction(task.task_id, task.version, "reject_items", operator,
                                time.time(), {"rejections": rejections}, task.review_round)
        elif action_name == "approve":
            action = CardAction(task.task_id, task.version, "approve", operator,
                                time.time(), None, task.review_round)
        else:
            continue
        result = orch.handle_card_action(action)
        stats[result] = stats.get(result, 0) + 1
        _log(log, f"表决策 {task.task_id} v{task.version} r{task.review_round} → "
                  f"{action.action}：{result}")
    return stats