"""品类提示词表：把各品类的生图提示词沉淀到飞书多维表格，支持表里改完即生效。

表「品类提示词」每行一个品类（外套 / 裤子 / 上衣 / 连衣裙 / 配饰，可自行加行），
每行就是该品类覆盖基础模板的 5 个段落（与 prompts.FIELDS 一一对应）。

同步方向以表为准：tick 每轮开跑前把表里启用的行写回工作区
`<prompts_root>/categories/<品类键>.md`（内容不变不写、不留版本快照），
现有 `prompts.seedream_template()` 按文件热加载，下一次生图即用新提示词。
本地文件仍可独立工作——表没建、没网、读失败时自动回退本地文件，不阻塞出图。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from pipeline import prompts as prompt_store
from pipeline.board_sync import cell_text

TABLE_NAME = "品类提示词"

COL_CATEGORY = "品类"          # 主字段：中文名，如 外套
COL_KEY = "品类键"             # 程序匹配用：outerwear / pants / top / dress / accessory
COL_ALIASES = "别名"           # 归类到本品类的细分键，如 bag、tie
COL_ENABLED = "启用"
COL_UPDATED = "更新时间"

ENABLED_YES = "是"
ENABLED_NO = "否"

# (prompt block 名, 表里列名, 说明) —— 与 prompts.FIELDS 的 5 个段落一致
PROMPT_COLUMNS = (
    ("texture", "材质与纹理要点", "覆盖基础模板的「纹理与结构」段"),
    ("parts", "不可改动的部件", "覆盖基础模板的「部件」段"),
    ("shape", "版型要求", "覆盖基础模板的「版型」段"),
    ("forbid", "禁止出现的内容", "覆盖基础模板的「禁止」段"),
    ("extra", "补充说明", "附加在该品类提示词末尾"),
)
FIELD_TO_COL = {name: title for name, title, _ in PROMPT_COLUMNS}


def prompt_fields() -> list[dict]:
    """「品类提示词」表的完整字段（顺序即表格列顺序）。"""
    fields: list[dict] = [
        {"name": COL_CATEGORY, "type": "text"},
        {"name": COL_KEY, "type": "text",
         "description": "程序用来匹配品类，一般不用改；如 outerwear / pants / top / dress / accessory"},
        {"name": COL_ALIASES, "type": "text", "description": "归类到本品类的细分品类键"},
        {"name": COL_ENABLED, "type": "select", "multiple": False,
         "options": [{"name": ENABLED_YES}, {"name": ENABLED_NO}],
         "description": "选「否」则该品类改用基础模板，不读本行提示词"},
    ]
    for _name, title, desc in PROMPT_COLUMNS:
        fields.append({"name": title, "type": "text", "description": desc})
    fields.append({"name": COL_UPDATED, "type": "datetime"})
    return fields


def _now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def label_of(key: str) -> str:
    return prompt_store.CATEGORY_LABELS.get(key, key)


def aliases_of(key: str) -> str:
    """品类键对应的细分别名（如 accessory → bag、tie）。"""
    return "、".join(alias for alias, target in prompt_store.CATEGORY_ALIASES.items()
                     if target == key)


def _default_fields(root: Path, key: str) -> dict[str, str]:
    """取该品类提示词：优先工作区当前文件，缺省回退技能自带默认模板。"""
    found = prompt_store.fields_of(root, key)
    if not any(found.values()):
        found = prompt_store.fields_of(prompt_store.DEFAULT_ROOT, key)
    return {name: str(found.get(name) or "").strip() for name in FIELD_TO_COL}


def _row_fields(key: str, values: dict[str, str], updated: str,
                enabled: str = ENABLED_YES) -> dict:
    fields: dict = {
        COL_CATEGORY: label_of(key),
        COL_KEY: key,
        COL_ALIASES: aliases_of(key),
        COL_ENABLED: [enabled],
        COL_UPDATED: updated,
    }
    for name, title, _desc in PROMPT_COLUMNS:
        fields[title] = str(values.get(name) or "").strip()
    return fields


def _row_key(fields: dict) -> str:
    """表里一行的品类键：优先「品类键」，缺了就用「品类」中文名反查。"""
    raw = cell_text(fields.get(COL_KEY))
    if not raw:
        label = cell_text(fields.get(COL_CATEGORY))
        for key, name in prompt_store.CATEGORY_LABELS.items():
            if label == name:
                return key
        raw = label
    return prompt_store.canonical(raw)


def _log(log, text: str) -> None:
    if log is not None:
        log(text)


# ------------------------------------------------------------------ 初始灌入

def seed_table(board, table_id: str, *, root: Path | None = None, log=None) -> dict:
    """把本地/默认提示词补进表：只补缺的品类行，已有行（含用户改动）不覆盖。"""
    root = Path(root or prompt_store.DEFAULT_ROOT)
    rows = board.list_records(table_id)
    existing = {_row_key(row.get("fields", {})) for row in rows}
    existing.discard("")
    creates: list[dict] = []
    now = _now_text()
    for item in prompt_store.categories(prompt_store.DEFAULT_ROOT):
        key = item["key"]
        if key in existing:
            continue
        values = _default_fields(root, key)
        creates.append(_row_fields(key, values, now))
    if creates:
        board.batch_create(table_id, creates)
        _log(log, f"品类提示词表已灌入默认内容：{'、'.join(label_of(_row_key(c)) for c in creates)}")
    return {"created": len(creates), "existing": len(existing)}


# ------------------------------------------------------------------ 表 → 本地文件

def pull_from_board(cfg, board, *, root: Path | None = None, log=None) -> dict:
    """读表里启用的品类行 → 写回工作区 prompts/categories/<键>.md；内容没变不写。"""
    board_cfg = getattr(cfg, "board", None)
    table_id = str(getattr(board_cfg, "prompt_table_id", "") or "")
    if not table_id:
        return {"updated": [], "rows": 0, "skipped_disabled": [], "skipped": "未配置提示词表"}
    root = Path(root or prompt_store.root_of(cfg))
    rows = board.list_records(table_id)

    updated: list[str] = []
    skipped_disabled: list[str] = []
    for row in rows:
        fields = row.get("fields", {})
        key = _row_key(fields)
        if not key:
            continue
        if cell_text(fields.get(COL_ENABLED)) == ENABLED_NO:
            skipped_disabled.append(key)
            continue
        values = {name: cell_text(fields.get(title)) for name, title, _desc in PROMPT_COLUMNS}
        current = prompt_store.fields_of(root, key)
        if all(current.get(name, "").strip() == values.get(name, "").strip()
               for name in FIELD_TO_COL):
            continue
        prompt_store.save_category(root, key, values,
                                   label=f"表同步 {label_of(key)}")
        updated.append(key)

    if updated:
        _log(log, "品类提示词已从表同步：" + "、".join(label_of(k) for k in updated))
    return {"updated": updated, "rows": len(rows),
            "skipped_disabled": skipped_disabled}


def sync_from_board(cfg, board, *, root: Path | None = None, log=None) -> dict:
    """tick 开跑前调用：失败只记日志，不阻塞出图（本地提示词兜底）。"""
    try:
        result = pull_from_board(cfg, board, root=root, log=log)
    except Exception as exc:  # noqa: BLE001 —— 表异常不能拖垮出图
        _log(log, f"品类提示词表同步失败，继续使用本地提示词：{exc}")
        return {"updated": [], "rows": 0, "skipped_disabled": [], "error": str(exc)}
    return result


# ------------------------------------------------------------------ 本地文件 → 表

def push_to_board(cfg, board, *, root: Path | None = None, log=None) -> dict:
    """把工作区当前品类提示词写回表（建缺行、覆盖有差异的列）；不会把「启用」改成「是」。"""
    board_cfg = getattr(cfg, "board", None)
    table_id = str(getattr(board_cfg, "prompt_table_id", "") or "")
    if not table_id:
        raise ValueError("未配置品类提示词表：先运行 python scripts/setup_board.py")
    root = Path(root or prompt_store.root_of(cfg))
    rows = board.list_records(table_id)
    by_key = {}
    for row in rows:
        key = _row_key(row.get("fields", {}))
        if key:
            by_key[key] = row

    creates: list[dict] = []
    updates: dict[str, dict] = {}
    now = _now_text()
    for item in prompt_store.categories(root):
        key = item["key"]
        values = _default_fields(root, key)
        row = by_key.get(key)
        if row is None:
            creates.append(_row_fields(key, values, now))
            continue
        fields = row.get("fields", {})
        changed: dict = {}
        if cell_text(fields.get(COL_CATEGORY)) != label_of(key):
            changed[COL_CATEGORY] = label_of(key)
        if cell_text(fields.get(COL_KEY)) != key:
            changed[COL_KEY] = key
        if cell_text(fields.get(COL_ALIASES)) != aliases_of(key):
            changed[COL_ALIASES] = aliases_of(key)
        for name, title, _desc in PROMPT_COLUMNS:
            if cell_text(fields.get(title)).strip() != values.get(name, ""):
                changed[title] = values.get(name, "")
        if changed:
            changed[COL_UPDATED] = now
            updates[row["record_id"]] = changed

    if updates:
        board.batch_update(table_id, updates)
    if creates:
        board.batch_create(table_id, creates)
    if updates or creates:
        _log(log, f"已写回品类提示词表：新增 {len(creates)}，更新 {len(updates)}")
    return {"created": len(creates), "updated": len(updates)}