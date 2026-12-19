"""品类提示词表手工同步：表 ↔ 工作区 prompts/categories/*.md。

  python scripts/prompt_board.py              # 表 → 本地（tick 每轮已自动做，手动可即时生效）
  python scripts/prompt_board.py --push       # 本地 → 表（把工作区当前提示词写回表）
  python scripts/prompt_board.py --seed       # 建/补齐「品类提示词」表（同 setup_board 的提示词部分）
  python scripts/prompt_board.py --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from pipeline import board as board_mod  # noqa: E402
from pipeline import prompt_board, workspace  # noqa: E402
from pipeline.board import BoardError  # noqa: E402
from pipeline.config import load_config, resolve_paths  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="品类提示词表 ↔ 工作区提示词同步")
    parser.add_argument("--root", help="工作区目录；默认 D:\\ange_doubao_workspace 或 ~/ange_doubao_workspace")
    parser.add_argument("--config", help="配置文件路径；默认工作区的 config.yaml")
    parser.add_argument("--push", action="store_true", help="本地提示词写回表")
    parser.add_argument("--seed", action="store_true", help="建表/补缺行（不覆盖已有行）")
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
        if args.seed:
            import setup_board
            info = setup_board.initialize_board(
                config_path, base_token=cfg_base_token(config_path), log=lambda *_: None)
            payload = {"ok": True, "action": "seed", "config": str(config_path), **info}
        else:
            cfg = resolve_paths(load_config(config_path), ROOT)
            if not board_mod.configured(cfg):
                raise BoardError("工作台未初始化：先运行 python scripts/setup_board.py")
            board = board_mod.Board.from_config(cfg)
            if args.push:
                payload = {"ok": True, "action": "push",
                           **prompt_board.push_to_board(cfg, board, log=lambda *_: None)}
            else:
                payload = {"ok": True, "action": "pull",
                           **prompt_board.pull_from_board(cfg, board, log=lambda *_: None)}
    except (BoardError, ValueError) as exc:
        payload = {"ok": False, "error": str(exc)}

    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
    elif payload.get("ok"):
        action = payload.get("action")
        if action == "pull":
            names = [prompt_board.label_of(k) for k in payload.get("updated") or []]
            print("提示词已同步到本地：" + ("、".join(names) if names else "（无变化）"))
        elif action == "push":
            print(f"已写回表：新增 {payload.get('created', 0)}，更新 {payload.get('updated', 0)}")
        else:
            print(f"品类提示词表：{payload.get('prompt_view_url') or payload.get('prompt_table_id')}")
    else:
        print("同步失败：" + str(payload.get("error", "")))
    return 0 if payload.get("ok") else 1


def cfg_base_token(config_path: Path) -> str:
    """seed 时沿用 config 里已有的 base_token，避免重复建 Base。"""
    import yaml
    try:
        raw = yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}
        return str((raw.get("board") or {}).get("base_token") or "")
    except OSError:
        return ""


if __name__ == "__main__":
    sys.exit(main())