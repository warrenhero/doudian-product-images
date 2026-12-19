"""首次初始化工作台：建 Base（或绑定已有 Base）→ 建一张「商品图工作台」表 / 补字段 → 写回 config.yaml。

  python scripts/setup_board.py                           # 在飞书里新建「抖店商品图工作台」
  python scripts/setup_board.py --base-token <token>      # 绑定已有 Base（会补缺失的表和字段）
  python scripts/setup_board.py --drop-legacy             # 顺手删掉旧版两张表（商品任务 / 图片明细）
  python scripts/setup_board.py --check                   # 只校验现有配置能不能用
  python scripts/setup_board.py --json

表形态参考案例 55（一行一款、图片字段回填）、340（状态列驱动）、273（按角色列推进）：
一张「商品图工作台」表，每款一行，列为 状态 / 商品信息 / 精修师 / 产品摄影师 / 视觉设计师
各自的成品图与审核列，具体字段见 pipeline/board_sync.py:workbench_fields()。

幂等：已初始化（config 里有 base_token + 工作台表）时只做校验并补缺字段后直接返回。
Base 与表用登录用户身份（--as user）创建，owner 是当前登录人。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import yaml  # noqa: E402

from pipeline import board as board_mod  # noqa: E402
from pipeline import board_sync, prompt_board, workspace  # noqa: E402
from pipeline.board import Board, BoardError  # noqa: E402
from pipeline.config import patch_config_file  # noqa: E402

DEFAULT_BASE_NAME = "抖店商品图工作台"
LEGACY_TABLE_NAMES = ("商品任务", "图片明细")


def _field_name(field: dict) -> str:
    return str(field.get("name") or field.get("field_name") or "").strip()


def _field_options(field: dict) -> set[str]:
    options = field.get("options") or field.get("property", {}).get("options") or []
    names: set[str] = set()
    for option in options:
        if isinstance(option, dict):
            name = option.get("name") or option.get("text")
            if name:
                names.add(str(name))
        elif isinstance(option, str):
            names.add(option)
    return names


def _ensure_fields(board: Board, table_id: str, desired: list[dict], log=print) -> dict:
    """补齐缺失字段；单选字段缺选项时只追加选项，不改已有字段。"""
    stats = {"fields_created": 0, "options_added": 0}
    existing = board.list_fields(table_id)
    by_name = {_field_name(field): field for field in existing if _field_name(field)}
    missing = [spec for spec in desired if spec["name"] not in by_name]
    if missing:
        board.create_fields(table_id, missing)
        stats["fields_created"] += len(missing)
    for spec in desired:
        if spec.get("type") != "select":
            continue
        current = by_name.get(spec["name"])
        if current is None:
            continue
        have = _field_options(current)
        want = [opt["name"] for opt in spec.get("options", [])]
        lacking = [name for name in want if name not in have]
        if lacking:
            board.add_select_options(table_id, spec["name"], lacking)
            stats["options_added"] += len(lacking)
    if stats["fields_created"] or stats["options_added"]:
        log(f"字段补齐：新建 {stats['fields_created']}，补选项 {stats['options_added']}")
    return stats


def _table_id_named(tables: list[dict], name: str) -> str:
    for table in tables:
        title = str(table.get("name") or table.get("table_name") or "").strip()
        if title == name:
            return str(table.get("table_id") or table.get("id") or "")
    return ""


def _ensure_table(board: Board, name: str, fields: list[dict], log=print) -> tuple[str, bool]:
    tables = board.list_tables()
    table_id = _table_id_named(tables, name)
    created = False
    if not table_id:
        data = board.create_table(name, fields)
        table_id = board_mod.extract_table_id(data)
        if not table_id:
            # 建表返回里没有明确 id 时重新列一次按名字找
            table_id = _table_id_named(board.list_tables(), name)
        if not table_id:
            raise BoardError(f"建表「{name}」成功但解析不到 table_id")
        created = True
        log(f"已建表：{name}（{table_id}）")
    _ensure_fields(board, table_id, fields, log=log)
    return table_id, created


def _drop_legacy_tables(board: Board, keep_table_id: str, log=print) -> list[str]:
    """删掉本工具旧版建的两张表（商品任务 / 图片明细），只按表名精确匹配且不碰新表。"""
    removed: list[str] = []
    for table in board.list_tables():
        title = str(table.get("name") or table.get("table_name") or "").strip()
        table_id = str(table.get("table_id") or table.get("id") or "")
        if title in LEGACY_TABLE_NAMES and table_id and table_id != keep_table_id:
            board.delete_table(table_id)
            removed.append(title)
            log(f"已删除旧表：{title}（{table_id}）")
    return removed


def _view_url(base_url: str, table_id: str) -> str:
    """把 Base 链接变成工作台表的直达链接（?table=<table_id>）。"""
    if not base_url:
        return ""
    root = base_url.split("?", 1)[0].rstrip("/")
    return f"{root}?table={table_id}"


COLUMN_WIDTHS = {
    board_sync.COL_PRODUCT: 150, board_sync.COL_STATUS: 110, board_sync.COL_INFO: 260,
    board_sync.COL_UPDATED: 170, board_sync.COL_FAILURE: 220, board_sync.COL_NOTE: 240,
    board_sync.COL_REVIEW_MAIN: 110, board_sync.COL_REASON_MAIN: 220,
    board_sync.COL_REVIEW_DETAIL: 110, board_sync.COL_REASON_DETAIL: 220,
    board_sync.COL_REVIEW_WASH: 110, board_sync.COL_REASON_WASH: 220,
}

PROMPT_COLUMN_WIDTHS = {
    prompt_board.COL_CATEGORY: 110, prompt_board.COL_KEY: 110,
    prompt_board.COL_ALIASES: 120, prompt_board.COL_ENABLED: 80,
    prompt_board.COL_UPDATED: 170,
    **{title: 420 for _name, title, _desc in prompt_board.PROMPT_COLUMNS},
}


def _polish_view(board: Board, table_id: str, names: list[str], widths: dict[str, int],
                 row_height: str, log=print) -> bool:
    """把默认表格视图排成指定列序与行高列宽。

    lark-cli 建表后字段读回顺序不保证与传入一致，新建时这一步决定客户看到的列序；
    已有表不覆盖用户改过的视图，只在建表后或显式 --polish 时调用。
    """
    views = board.list_views(table_id)
    grid = next((v for v in views if str(v.get("type") or "") == "grid"
                 or not v.get("type")), None)
    if grid is None:
        return False
    view_id = str(grid.get("id") or grid.get("view_id") or "")
    if not view_id:
        return False
    board.set_visible_fields(table_id, view_id, names)
    board.set_view_style(table_id, view_id, {
        "row_height": row_height,
        "field_widths": [{"field": name, "width": width}
                         for name, width in widths.items()],
    })
    log("视图已整理：列顺序按工作流排列，行高 " + row_height)
    return True


def _polish_workbench(board: Board, table_id: str, log=print) -> bool:
    return _polish_view(board, table_id,
                        [spec["name"] for spec in board_sync.workbench_fields()],
                        COLUMN_WIDTHS, "extra_tall", log=log)


def _polish_prompts(board: Board, table_id: str, log=print) -> bool:
    return _polish_view(board, table_id,
                        [spec["name"] for spec in prompt_board.prompt_fields()],
                        PROMPT_COLUMN_WIDTHS, "tall", log=log)


def initialize_board(config_path: Path, *, name: str = DEFAULT_BASE_NAME,
                     base_token: str = "", folder_token: str = "",
                     check_only: bool = False, drop_legacy: bool = False,
                     polish: bool = False,
                     run_fn=None, log=print) -> dict:
    """建表/绑定 + 写回 config.yaml；返回 {base_token, task_table_id, review_view_url, task_url, ...}。"""
    config_path = Path(config_path)
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
    raw = raw if isinstance(raw, dict) else {}
    board_raw = raw.get("board") if isinstance(raw.get("board"), dict) else {}
    identity = str(board_raw.get("identity") or "user")
    lark_cli = str(board_raw.get("lark_cli") or (raw.get("feishu") or {}).get("lark_cli") or "lark-cli")

    token = (base_token or str(board_raw.get("base_token") or "")).strip()
    table_id = str(board_raw.get("task_table_id") or "").strip()
    prompt_table_id = str(board_raw.get("prompt_table_id") or "").strip()

    if check_only or (token and table_id and prompt_table_id
                      and not base_token and not folder_token and not polish):
        if not token or not table_id:
            raise BoardError("尚未初始化：config.yaml 的 board 段缺少 base_token / task_table_id")
        probe = Board(token, table_id, "", lark_cli=lark_cli, identity=identity, run_fn=run_fn)
        probe.get_base()
        common = {"base_token": token, "task_table_id": table_id,
                  "prompt_table_id": prompt_table_id,
                  "review_view_url": str(board_raw.get("review_view_url") or ""),
                  "prompt_view_url": str(board_raw.get("prompt_view_url") or ""),
                  "task_url": "", "checked": True}
        if check_only:
            return common
        _ensure_fields(probe, table_id, board_sync.workbench_fields(), log=log)
        if prompt_table_id:
            _ensure_fields(probe, prompt_table_id, prompt_board.prompt_fields(), log=log)
            local_prompts = config_path.parent / "prompts"
            prompt_board.seed_table(probe, prompt_table_id,
                                    root=local_prompts if local_prompts.is_dir() else None,
                                    log=log)
        return common

    new_base = False
    if token:
        probe = Board(token, "", "", lark_cli=lark_cli, identity=identity, run_fn=run_fn)
        probe.get_base()
        log(f"绑定已有 Base：{token}")
    else:
        data = board_mod.create_base(
            name, board_sync.TABLE_NAME, board_sync.workbench_fields(),
            lark_cli=lark_cli, identity=identity, folder_token=folder_token, run_fn=run_fn)
        token = board_mod.extract_base_token(data)
        if not token:
            raise BoardError("建 Base 成功但解析不到 base_token，请把返回原样发给开发排查")
        log(f"已新建 Base：{name}（{token}）")
        new_base = True

    board = Board(token, "", "", lark_cli=lark_cli, identity=identity, run_fn=run_fn)
    table_id, created = _ensure_table(board, board_sync.TABLE_NAME, board_sync.workbench_fields(), log=log)
    if created or new_base or polish:
        try:
            _polish_workbench(board, table_id, log=log)
        except BoardError as exc:
            log(f"工作台视图整理跳过（不影响读写）：{exc}")

    prompt_table_id, prompt_created = _ensure_table(
        board, prompt_board.TABLE_NAME, prompt_board.prompt_fields(), log=log)
    local_prompts = config_path.parent / "prompts"
    prompt_board.seed_table(board, prompt_table_id,
                           root=local_prompts if local_prompts.is_dir() else None, log=log)
    if prompt_created or new_base or polish:
        try:
            _polish_prompts(board, prompt_table_id, log=log)
        except BoardError as exc:
            log(f"提示词表视图整理跳过（不影响读写）：{exc}")

    removed: list[str] = []
    if drop_legacy:
        removed = _drop_legacy_tables(board, table_id, log=log)

    board = Board(token, table_id, "", lark_cli=lark_cli, identity=identity, run_fn=run_fn)
    base_url = board_mod.find_url(board.get_base())
    review_url = _view_url(base_url, table_id) or str(board_raw.get("review_view_url") or "")
    prompt_url = _view_url(base_url, prompt_table_id) or str(board_raw.get("prompt_view_url") or "")

    def mutate(data: dict) -> None:
        section = data.get("board") if isinstance(data.get("board"), dict) else {}
        section.pop("image_table_id", None)   # 单表模式不再需要第二张表
        section.update({
            "enabled": True,
            "base_token": token,
            "task_table_id": table_id,
            "prompt_table_id": prompt_table_id,
            "review_view_url": review_url,
            "prompt_view_url": prompt_url,
            "upload_images": bool(section.get("upload_images", True)),
            "lark_cli": section.get("lark_cli") or lark_cli,
            "identity": section.get("identity") or identity,
            "max_tasks": int(section.get("max_tasks", 2)),
        })
        data["board"] = section

    if config_path.exists():
        patch_config_file(config_path, mutate)
    else:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(yaml.safe_dump({"board": {
            "enabled": True, "base_token": token, "task_table_id": table_id,
            "prompt_table_id": prompt_table_id,
            "review_view_url": review_url, "prompt_view_url": prompt_url,
            "upload_images": True, "lark_cli": lark_cli,
            "identity": identity, "max_tasks": 2}}, allow_unicode=True, sort_keys=False),
            encoding="utf-8")

    return {"base_token": token, "task_table_id": table_id,
            "prompt_table_id": prompt_table_id,
            "review_view_url": review_url, "prompt_view_url": prompt_url,
            "task_url": review_url,
            "removed_tables": removed, "checked": False}


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="初始化/校验商品图工作台（商品图工作台 + 品类提示词）")
    parser.add_argument("--root", help="工作区目录；默认 D:\\ange_doubao_workspace 或 ~/ange_doubao_workspace")
    parser.add_argument("--config", help="配置文件路径；默认工作区的 config.yaml")
    parser.add_argument("--name", default=DEFAULT_BASE_NAME, help=f"新建 Base 的名称（默认 {DEFAULT_BASE_NAME}）")
    parser.add_argument("--base-token", default="", help="绑定已有 Base 的 token（不传则新建）")
    parser.add_argument("--folder-token", default="", help="新建 Base 放到指定云空间文件夹（可选）")
    parser.add_argument("--drop-legacy", action="store_true",
                        help="删掉旧版「商品任务 / 图片明细」两张表（仅迁移时用）")
    parser.add_argument("--polish", action="store_true",
                        help="整理现有工作台的列顺序与行高列宽")
    parser.add_argument("--check", action="store_true", help="只校验现有配置，不建表不改配置")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    result = workspace.ensure_workspace(args.root, install_deps=True)
    if not result.deps_ok:
        for note in result.notes:
            print(f"- {note}")
        return 1
    config_path = (Path(args.config) if args.config
                   else Path(result.config_path or workspace.default_config_path()))

    try:
        info = initialize_board(config_path, name=args.name, base_token=args.base_token,
                                folder_token=args.folder_token, check_only=args.check,
                                drop_legacy=args.drop_legacy, polish=args.polish)
    except BoardError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"初始化失败：{exc}")
            print("如果是权限问题：确认已执行 lark-cli auth login，且当前账号能读写该 Base；"
                  "豆包工作里创建的 Base 需要把当前登录人加为可编辑。")
        return 1

    if args.json:
        print(json.dumps({"ok": True, "config": str(config_path), **info}, ensure_ascii=False))
    else:
        print(f"配置已写入：{config_path}")
        print(f"工作台表：{info.get('review_view_url') or info['task_table_id']}")
        if info.get("prompt_view_url") or info.get("prompt_table_id"):
            print(f"品类提示词表：{info.get('prompt_view_url') or info['prompt_table_id']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())