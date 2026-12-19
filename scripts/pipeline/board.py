"""飞书多维表格（Base）客户端：`lark-cli base` 的薄封装。

只封装本项目用到的几件事：列记录、批量建/改记录、传附件、建库建表建字段。
所有命令都走参数列表（不拼 shell 字符串），外部执行通过 run_fn 注入，便于单测。
返回约定：lark-cli 输出信封 {"ok": true, "data": {...}}；失败（退出码非 0 或 ok=false）
一律抛 BoardError，附带服务端 error.message。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Callable

from pipeline.proc import no_window, resolve_cli

RunFn = Callable[[list[str], int], tuple[int, str, str]]

PAGE_LIMIT = 200          # +record-list --format json 单页上限
BATCH_LIMIT = 200         # +record-batch-create / +record-batch-update 单批上限
READ_TIMEOUT = 90
WRITE_TIMEOUT = 120
UPLOAD_TIMEOUT = 600      # 成品图单张可到几十 MB


class BoardError(RuntimeError):
    """lark-cli base 调用失败（含解析失败、权限不足、字段不存在等）。"""


def _default_run(cmd: list[str], timeout: int) -> tuple[int, str, str]:
    """真实执行 lark-cli；超时映射为 (124, "", "timeout")，启动失败映射为 (127, "", 原因)。"""
    resolved = [resolve_cli(cmd[0]), *cmd[1:]]
    try:
        proc = subprocess.run(
            resolved, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, creationflags=no_window(),
        )
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except OSError as exc:
        return 127, "", str(exc)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _load_json(text: str) -> dict:
    """解析 lark-cli 输出；容忍 JSON 前的进度噪声行。"""
    raw = (text or "").strip()
    if not raw:
        raise BoardError("lark-cli 没有输出")
    try:
        data = json.loads(raw)
    except ValueError:
        decoder = json.JSONDecoder()
        data = None
        start = raw.find("{")
        while start != -1:
            try:
                candidate, _end = decoder.raw_decode(raw, start)
            except json.JSONDecodeError:
                start = raw.find("{", start + 1)
                continue
            if isinstance(candidate, dict) and ("ok" in candidate or "data" in candidate):
                data = candidate
                break
            start = raw.find("{", start + 1)
        if data is None:
            raise BoardError(f"lark-cli 输出无法解析：{raw[:200]}")
    if not isinstance(data, dict):
        raise BoardError(f"lark-cli 输出不是对象：{raw[:200]}")
    return data


def _error_message(payload: dict, fallback: str) -> str:
    err = payload.get("error")
    if isinstance(err, dict):
        for key in ("message", "msg"):
            if err.get(key):
                return str(err[key])
    if isinstance(err, str) and err:
        return err
    return fallback


def unwrap(payload: dict) -> dict:
    """取成功信封里的 data 对象；ok=false 或缺 data 时抛 BoardError。"""
    if payload.get("ok") is False:
        raise BoardError(_error_message(payload, "lark-cli 返回 ok=false"))
    data = payload.get("data")
    return data if isinstance(data, dict) else payload


def find_key(node, key: str):
    """在嵌套 JSON 里递归找第一个名为 key 的非空值（兼容外层包装）。"""
    if isinstance(node, dict):
        if key in node and node[key] not in (None, "", [], {}):
            return node[key]
        children = node.values()
    elif isinstance(node, list):
        children = node
    else:
        return None
    for child in children:
        found = find_key(child, key)
        if found not in (None, "", [], {}):
            return found
    return None


def find_url(node) -> str:
    """在返回里找第一个含 /base/ 的链接。"""
    if isinstance(node, dict):
        for value in node.values():
            found = find_url(value)
            if found:
                return found
    elif isinstance(node, list):
        for value in node:
            found = find_url(value)
            if found:
                return found
    elif isinstance(node, str) and "/base/" in node and node.startswith(("http://", "https://")):
        return node
    return ""


def extract_base_token(payload: dict) -> str:
    """从 +base-create / +base-get 的返回里取 base token（base_token，兼容旧名 app_token）。"""
    for key in ("base_token", "app_token"):
        found = find_key(payload, key)
        if isinstance(found, str) and found:
            return found
    url = find_url(payload)
    if url:
        tail = url.split("/base/", 1)[1]
        token = tail.split("?", 1)[0].split("/", 1)[0]
        if token:
            return token
    return ""


def extract_table_id(payload: dict) -> str:
    """从建表/列表返回里取 table id。"""
    found = find_key(payload, "table_id")
    if isinstance(found, str) and found.startswith("tbl"):
        return found
    found = find_key(payload, "id")
    if isinstance(found, str) and found.startswith("tbl"):
        return found
    # 兜底：任意以 tbl 开头的字符串
    stack = [payload]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, str) and item.startswith("tbl") and len(item) <= 64 and " " not in item:
            return item
    return ""


class Board:
    """项目用到的两张表（商品任务 / 图片明细）的读写门面。"""

    def __init__(self, base_token: str, task_table_id: str, image_table_id: str = "", *,
                 lark_cli: str = "lark-cli", identity: str = "user",
                 run_fn: RunFn | None = None):
        self.base_token = base_token
        self.task_table_id = task_table_id          # 单表工作台：商品图工作台
        self.image_table_id = image_table_id        # 兼容旧配置；单表模式不再使用
        self.lark_cli = lark_cli
        self.identity = identity
        self._run_fn = run_fn or _default_run

    @classmethod
    def from_config(cls, cfg, *, run_fn: RunFn | None = None) -> "Board":
        board = cfg.board
        return cls(board.base_token, board.task_table_id, getattr(board, "image_table_id", ""),
                   lark_cli=board.lark_cli, identity=board.identity, run_fn=run_fn)

    # ------------------------------------------------------------------ 底层调用

    def _call(self, args: list[str], *, timeout: int = READ_TIMEOUT) -> dict:
        """执行 `lark-cli base <args...> --as <identity>`，返回 data 对象。"""
        cmd = [self.lark_cli, "base", *args]
        if self.identity:
            cmd += ["--as", self.identity]
        code, out, err = self._run_fn(cmd, timeout)
        if code != 0:
            payload = {}
            for text in (out, err):
                try:
                    payload = _load_json(text)
                    break
                except BoardError:
                    continue
            detail = _error_message(payload, "") if payload else ""
            if not detail:
                lines = [line.strip() for line in (err or out or "").splitlines() if line.strip()]
                detail = lines[-1] if lines else f"exit {code}"
            raise BoardError(f"lark-cli base {args[0]} 失败（{code}）：{detail}")
        return unwrap(_load_json(out or err))

    # ------------------------------------------------------------------ 库 / 表 / 字段

    def get_base(self) -> dict:
        """读取本体（同时用于连通性与权限探测）。"""
        return self._call(["+base-get", "--base-token", self.base_token])

    def list_tables(self) -> list[dict]:
        data = self._call(["+table-list", "--base-token", self.base_token])
        tables = data.get("tables") or data.get("items") or data.get("data") or []
        return [t for t in tables if isinstance(t, dict)]

    def create_table(self, name: str, fields: list[dict]) -> dict:
        data = self._call([
            "+table-create", "--base-token", self.base_token,
            "--name", name, "--fields", json.dumps(fields, ensure_ascii=False),
        ], timeout=WRITE_TIMEOUT)
        return data

    def list_fields(self, table_id: str) -> list[dict]:
        data = self._call(["+field-list", "--base-token", self.base_token,
                           "--table-id", table_id])
        fields = data.get("fields") or data.get("items") or []
        return [f for f in fields if isinstance(f, dict)]

    def create_fields(self, table_id: str, fields: list[dict]) -> dict:
        return self._call([
            "+field-create", "--base-token", self.base_token,
            "--table-id", table_id, "--json", json.dumps(fields, ensure_ascii=False),
        ], timeout=WRITE_TIMEOUT)

    def add_select_options(self, table_id: str, field: str, names: list[str]) -> dict:
        """给已有单选/多选字段补选项（只追加，不删不改已有选项）。"""
        operations = [{"operation": "add", "name": name} for name in names if name]
        if not operations:
            return {}
        return self._call([
            "+manage-select-options", "--base-token", self.base_token,
            "--table-id", table_id, "--field-id", field,
            "--json", json.dumps({"operations": operations}, ensure_ascii=False),
        ], timeout=WRITE_TIMEOUT)

    # ------------------------------------------------------------------ 记录读写

    def list_records(self, table_id: str) -> list[dict]:
        """列出整张表：返回 [{"record_id": ..., "fields": {字段名: 值}}]。

        JSON 模式下记录是行矩阵（data.data），列顺序见 data.fields，记录 ID 在
        data.record_id_list 同序对应；按 offset 翻页直到 has_more=false。
        """
        rows: list[dict] = []
        offset = 0
        while True:
            data = self._call([
                "+record-list", "--base-token", self.base_token, "--table-id", table_id,
                "--format", "json", "--limit", str(PAGE_LIMIT), "--offset", str(offset),
            ])
            names = data.get("fields") or []
            matrix = data.get("data") or []
            ids = data.get("record_id_list") or []
            for index, row in enumerate(matrix):
                cells = row if isinstance(row, list) else []
                fields = {str(name): (cells[i] if i < len(cells) else None)
                          for i, name in enumerate(names)}
                rid = ids[index] if index < len(ids) else ""
                rows.append({"record_id": rid, "fields": fields})
            offset += len(matrix)
            if not data.get("has_more") or not matrix:
                return rows

    def create_record(self, table_id: str, fields: dict) -> str:
        """新建一条记录，返回 record_id。"""
        data = self._call([
            "+record-upsert", "--base-token", self.base_token, "--table-id", table_id,
            "--json", json.dumps(fields, ensure_ascii=False),
        ], timeout=WRITE_TIMEOUT)
        rid = find_key(data, "record_id")
        if not isinstance(rid, str) or not rid:
            record = data.get("record") if isinstance(data.get("record"), dict) else {}
            rid = record.get("record_id") or record.get("id") or ""
        if not rid:
            raise BoardError(f"新建记录成功但返回里没有 record_id：{json.dumps(data, ensure_ascii=False)[:200]}")
        return str(rid)

    def update_record(self, table_id: str, record_id: str, fields: dict) -> None:
        self._call([
            "+record-upsert", "--base-token", self.base_token, "--table-id", table_id,
            "--record-id", record_id, "--json", json.dumps(fields, ensure_ascii=False),
        ], timeout=WRITE_TIMEOUT)

    def batch_create(self, table_id: str, records: list[dict]) -> list[str]:
        """批量新建（每批 ≤200），返回与 records 同序的 record_id 列表。"""
        ids: list[str] = []
        for start in range(0, len(records), BATCH_LIMIT):
            chunk = records[start:start + BATCH_LIMIT]
            data = self._call([
                "+record-batch-create", "--base-token", self.base_token, "--table-id", table_id,
                "--json", json.dumps({"create_records": chunk}, ensure_ascii=False),
            ], timeout=WRITE_TIMEOUT)
            chunk_ids = data.get("record_id_list") or []
            ids.extend(str(item) for item in chunk_ids[:len(chunk)])
        return ids

    def batch_update(self, table_id: str, updates: dict[str, dict]) -> None:
        """批量更新（每批 ≤200）：{record_id: 字段映射}。"""
        items = list(updates.items())
        for start in range(0, len(items), BATCH_LIMIT):
            chunk = dict(items[start:start + BATCH_LIMIT])
            self._call([
                "+record-batch-update", "--base-token", self.base_token, "--table-id", table_id,
                "--json", json.dumps({"update_records": chunk}, ensure_ascii=False),
            ], timeout=WRITE_TIMEOUT)

    def upload_attachment(self, table_id: str, record_id: str, field: str, path: Path) -> None:
        """把本地文件追加到记录的附件单元格（附件只能走专用命令，不能当普通 CellValue 写）。

        lark-cli 只允许读取工作目录 / 系统临时目录等白名单内的文件，工作区在 D:\\ 或
        ~/ange_doubao_workspace 时直接传原路径会被拒（unsafe file path），所以先复制一份
        到系统临时目录再上传，完成后删除副本。
        """
        path = Path(path)
        if not path.is_file():
            raise BoardError(f"附件不存在：{path}")
        staged = _stage_upload_file(path)
        try:
            self._call([
                "+record-upload-attachment", "--base-token", self.base_token,
                "--table-id", table_id, "--record-id", record_id,
                "--field-id", field, "--file", str(staged),
            ], timeout=UPLOAD_TIMEOUT)
        finally:
            try:
                staged.unlink()
            except OSError:
                pass

    def remove_attachment(self, table_id: str, record_id: str, field: str,
                          file_tokens: list[str]) -> None:
        """从附件单元格移除指定 file_token（重做后换图 / 清空旧图）。"""
        tokens = [token for token in file_tokens if token]
        if not tokens:
            return
        args = ["+record-remove-attachment", "--base-token", self.base_token,
                "--table-id", table_id, "--record-id", record_id,
                "--field-id", field]
        for token in tokens:
            args += ["--file-token", token]
        args.append("--yes")
        self._call(args, timeout=WRITE_TIMEOUT)

    def delete_table(self, table_id: str) -> None:
        """删除一张表（高风险；只用于迁移时清理本工具自己建的旧表）。"""
        self._call([
            "+table-delete", "--base-token", self.base_token,
            "--table-id", table_id, "--yes",
        ], timeout=WRITE_TIMEOUT)

    # ------------------------------------------------------------------ 视图展示

    def list_views(self, table_id: str) -> list[dict]:
        data = self._call(["+view-list", "--base-token", self.base_token,
                           "--table-id", table_id])
        views = data.get("views") or data.get("items") or []
        return [v for v in views if isinstance(v, dict)]

    def set_visible_fields(self, table_id: str, view_id: str, names: list[str]) -> dict:
        """设置视图可见字段及列顺序（visible_fields 同时控制显隐和顺序）。"""
        return self._call([
            "+view-set-visible-fields", "--base-token", self.base_token,
            "--table-id", table_id, "--view-id", view_id,
            "--json", json.dumps({"visible_fields": names}, ensure_ascii=False),
        ], timeout=WRITE_TIMEOUT)

    def set_view_style(self, table_id: str, view_id: str, style: dict) -> dict:
        """设置视图行高与列宽。"""
        return self._call([
            "+view-set-style", "--base-token", self.base_token,
            "--table-id", table_id, "--view-id", view_id,
            "--json", json.dumps(style, ensure_ascii=False),
        ], timeout=WRITE_TIMEOUT)


def _stage_upload_file(path: Path) -> Path:
    """复制到系统临时目录（lark-cli 文件路径白名单包含 ~/AppData/Local/Temp）。"""
    folder = Path(tempfile.gettempdir()) / "doudian_board_upload"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{uuid.uuid4().hex[:8]}_{path.name}"
    shutil.copyfile(path, target)
    return target


def create_base(name: str, table_name: str, fields: list[dict], *,
                lark_cli: str = "lark-cli", identity: str = "user",
                folder_token: str = "", run_fn: RunFn | None = None) -> dict:
    """新建 Base 并带第一张自定义表；返回 data 对象（含 base / table / fields）。"""
    reader = run_fn or _default_run
    cmd = [lark_cli, "base", "+base-create", "--name", name,
           "--table-name", table_name,
           "--fields", json.dumps(fields, ensure_ascii=False)]
    if folder_token:
        cmd += ["--folder-token", folder_token]
    if identity:
        cmd += ["--as", identity]
    code, out, err = reader(cmd, WRITE_TIMEOUT)
    if code != 0:
        payload = {}
        for text in (out, err):
            try:
                payload = _load_json(text)
                break
            except BoardError:
                continue
        detail = _error_message(payload, "") if payload else ""
        if not detail:
            lines = [line.strip() for line in (err or out or "").splitlines() if line.strip()]
            detail = lines[-1] if lines else f"exit {code}"
        raise BoardError(f"lark-cli base +base-create 失败（{code}）：{detail}")
    return unwrap(_load_json(out or err))


def attachment_tokens(value) -> list[str]:
    """从附件单元格值里取 file_token 列表（读回形如 [{"file_token": "...", "name": ...}]）。"""
    tokens: list[str] = []
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict) and item.get("file_token"):
                tokens.append(str(item["file_token"]))
            elif isinstance(item, str) and item:
                tokens.append(item)
    elif isinstance(value, dict) and value.get("file_token"):
        tokens.append(str(value["file_token"]))
    return tokens


def configured(cfg) -> bool:
    """config.board 是否已具备运行所需的坐标（单表模式只需 Base + 一张工作台表）。"""
    board = getattr(cfg, "board", None)
    if board is None:
        return False
    return bool(getattr(board, "enabled", False)
                and getattr(board, "base_token", "")
                and getattr(board, "task_table_id", ""))