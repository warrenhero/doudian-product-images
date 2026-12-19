"""提示词修改建议：把打回/自检失败原因交给豆包，产出最小字段修改建议（只建议，不自动保存）。"""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import Callable

from pipeline import prompts as prompt_store
from pipeline.doubao import _default_exec, command, is_occupied, is_quota_exhausted

ExecFn = Callable[..., tuple[int, str]]
FIELD_KEYS = tuple(key for key, _label in prompt_store.FIELDS)


def build_prompt(template: str, category: str, fields: dict, reasons: list[dict],
                 preview: str) -> str:
    """替换 suggest.md 的 {{category}}/{{fields}}/{{reasons}}/{{preview}}。"""
    field_text = json.dumps({key: str(fields.get(key) or "") for key in FIELD_KEYS},
                            ensure_ascii=False, indent=2)
    reason_text = "\n".join(
        f"- {item.get('reason', '')}（{item.get('count', 0)} 次）"
        for item in reasons if item.get("reason")) or "（无）"
    return (template
            .replace("{{category}}", category or "")
            .replace("{{fields}}", field_text)
            .replace("{{reasons}}", reason_text)
            .replace("{{preview}}", preview or ""))


def _iter_json_objects(text: str):
    decoder = json.JSONDecoder()
    index = text.find("{")
    while index != -1:
        try:
            obj, end = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            index = text.find("{", index + 1)
            continue
        yield obj
        index = text.find("{", end)


def parse_suggestion(raw: str, allowed_fields=FIELD_KEYS) -> tuple[str, dict[str, str]]:
    """解析模型输出为（摘要，建议字段）；找不到合法 JSON 时抛 ValueError。"""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text[:4].lower() == "json":
            text = text[4:]
    candidates = []
    try:
        candidates.append(json.loads(text))
    except json.JSONDecodeError:
        pass
    candidates.extend(_iter_json_objects(text))
    for data in candidates:
        if not isinstance(data, dict) or not ("fields" in data or "summary" in data):
            continue
        summary = str(data.get("summary") or "").strip()
        raw_fields = data.get("fields")
        if not isinstance(raw_fields, dict):
            raw_fields = {}
        clean: dict[str, str] = {}
        for key in allowed_fields:
            if key not in raw_fields:
                continue
            value = str(raw_fields.get(key) or "").strip()
            if not value:
                continue
            if len(value) > 2000:
                raise ValueError(f"建议的 {key} 字段超过 2000 字，请重新生成")
            clean[key] = value
        return summary or "未给出摘要", clean
    raise ValueError("豆包返回的建议无法解析为 JSON")


def run_suggestion(cfg, template: str, category: str, fields: dict, reasons: list[dict],
                   preview: str, work_dir: Path, *, limit=None,
                   exec_fn: ExecFn | None = None,
                   sleep_fn: Callable[[float], None] = time.sleep) -> dict:
    """调用豆包生成提示词修改建议；只返回建议，保存由人工确认后在控制台完成。"""
    work = Path(work_dir)
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    prompt = build_prompt(template, category, fields, reasons, preview)
    cmd = command(work, cfg)
    exec_ = exec_fn or _default_exec
    attempts = 1 + max(0, int(getattr(cfg, "occupied_retries", 0) or 0))
    output = ""
    code = 0
    for attempt in range(attempts):
        if limit is not None and not limit.take():
            raise RuntimeError("今天的豆包调用次数已达上限")
        code, output = exec_(cmd, work, cfg.timeout_seconds, prompt)
        if not is_occupied(output):
            break
        if attempt + 1 < attempts:
            sleep_fn(float(getattr(cfg, "occupied_retry_delay", 10) or 10))
    if is_occupied(output):
        raise RuntimeError("豆包被占用，请稍后再试")
    if code != 0:
        raise RuntimeError(f"豆包调用失败（code={code}）")
    if is_quota_exhausted(output):
        raise RuntimeError("豆包额度已用尽")
    summary, suggested = parse_suggestion(output)
    return {"summary": summary, "fields": suggested, "suggested": bool(suggested)}
