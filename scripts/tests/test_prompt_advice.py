"""提示词修改建议：提示词组装、建议解析、占用重试/额度/异常与接口转发。"""

import json
from types import SimpleNamespace

import pytest

from pipeline import prompt_advice, prompts
from pipeline.console_server import ConsoleServer
from pipeline.config import DoubaoConfig
from pipeline.review_dashboard import reason_stats
from pipeline.store import Store


def _cfg(**overrides):
    values = dict(cli="doubao.cmd", timeout_seconds=60, occupied_retries=1,
                  occupied_retry_delay=5, kill_gui=False, kill_image="",
                  work_max_edge=2000, daily_task_limit=10)
    values.update(overrides)
    return DoubaoConfig(**values)


class FakeLimit:
    def __init__(self, allow=True):
        self.allow = allow
        self.calls = 0

    def take(self):
        self.calls += 1
        return self.allow


def test_build_prompt_replaces_placeholders():
    template = "品类={{category}}\n字段={{fields}}\n原因={{reasons}}\n预览={{preview}}"

    text = prompt_advice.build_prompt(
        template, "top", {"texture": "针织"}, [{"reason": "颜色偏黄", "count": 2}], "完整提示词")

    assert "品类=top" in text
    assert '"texture": "针织"' in text
    assert "- 颜色偏黄（2 次）" in text
    assert "预览=完整提示词" in text


def test_parse_suggestion_accepts_fenced_json_and_filters_fields():
    raw = """```json
{"summary": "强化织纹", "fields": {"texture": "保留平纹", "extra": "不要改纹理", "nope": "x", "parts": ""}}
```"""

    summary, fields = prompt_advice.parse_suggestion(raw)

    assert summary == "强化织纹"
    assert fields == {"texture": "保留平纹", "extra": "不要改纹理"}


def test_parse_suggestion_rejects_invalid_or_too_long():
    with pytest.raises(ValueError):
        prompt_advice.parse_suggestion("不是 JSON")
    with pytest.raises(ValueError):
        prompt_advice.parse_suggestion(json.dumps(
            {"summary": "s", "fields": {"extra": "x" * 2001}}, ensure_ascii=False))


def test_run_suggestion_success_takes_limit_and_clears_work(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "old.txt").write_text("stale", encoding="utf-8")
    limit = FakeLimit()
    captured = {}

    def fake_exec(cmd, cwd, timeout, prompt):
        captured["prompt"] = prompt
        captured["cwd"] = cwd
        return 0, json.dumps(
            {"summary": "补充织纹要求", "fields": {"texture": "保留平纹"}},
            ensure_ascii=False)

    out = prompt_advice.run_suggestion(
        _cfg(), "模板 {{category}} {{reasons}}", "top", {"texture": ""},
        [{"reason": "面料变斜纹", "count": 1}], "预览", work,
        limit=limit, exec_fn=fake_exec, sleep_fn=lambda _s: None)

    assert out == {"summary": "补充织纹要求", "fields": {"texture": "保留平纹"},
                   "suggested": True}
    assert limit.calls == 1
    assert not (work / "old.txt").exists()
    assert "面料变斜纹" in captured["prompt"]
    assert captured["cwd"] == work


def test_run_suggestion_retries_when_occupied(tmp_path):
    outputs = [("internal_error 无法启动主任务"), json.dumps(
        {"summary": "ok", "fields": {"extra": "补充"}}, ensure_ascii=False)]
    sleeps = []

    def fake_exec(cmd, cwd, timeout, prompt):
        return 0, outputs.pop(0)

    out = prompt_advice.run_suggestion(
        _cfg(occupied_retries=1, occupied_retry_delay=3), "t", "top", {}, [],
        "", tmp_path / "work", exec_fn=fake_exec, sleep_fn=sleeps.append)

    assert out["suggested"] is True
    assert sleeps == [3.0]


def test_run_suggestion_raises_on_limit_quota_code_and_occupied(tmp_path):
    limit = FakeLimit(allow=False)
    with pytest.raises(RuntimeError, match="上限"):
        prompt_advice.run_suggestion(
            _cfg(), "t", "top", {}, [], "", tmp_path / "w1",
            limit=limit, exec_fn=lambda *a, **k: (0, "{}"))

    def exec_output(text, code=0):
        return lambda *a, **k: (code, text)

    with pytest.raises(RuntimeError, match="额度已用尽"):
        prompt_advice.run_suggestion(
            _cfg(occupied_retries=0), "t", "top", {}, [], "", tmp_path / "w2",
            exec_fn=exec_output("free_quota_exhausted"))
    with pytest.raises(RuntimeError, match="code=2"):
        prompt_advice.run_suggestion(
            _cfg(occupied_retries=0), "t", "top", {}, [], "", tmp_path / "w3",
            exec_fn=exec_output("boom", code=2))
    with pytest.raises(RuntimeError, match="占用"):
        prompt_advice.run_suggestion(
            _cfg(occupied_retries=0), "t", "top", {}, [], "", tmp_path / "w4",
            exec_fn=exec_output("internal_error 无法启动主任务"))
    with pytest.raises(ValueError, match="无法解析"):
        prompt_advice.run_suggestion(
            _cfg(occupied_retries=0), "t", "top", {}, [], "", tmp_path / "w5",
            exec_fn=exec_output("随便写"))

    assert (tmp_path / "w1").is_dir()


def test_reason_stats_includes_verify_failed_events(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    store.init()
    store.append_event("t1", "verify_failed", json.dumps({
        "category": "top", "issues": [{"file": "a.jpg", "reason": "视觉自检：袖子变两只"}]}), 1.0)
    store.append_event("t1", "verify_failed", json.dumps({
        "category": "top", "issues": [{"file": "a.jpg", "reason": "视觉自检：袖子变两只"}]}), 2.0)

    assert reason_stats(store, "top") == [
        {"reason": "视觉自检：袖子变两只", "count": 2}]


def _make_server(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    root = tmp_path / "prompts"
    prompts.ensure_prompts(root)
    cfg = SimpleNamespace(
        watch_root=tmp_path / "watch", input_dir="01_原始资料",
        staging_root=staging, prompts_root=root,
        console=SimpleNamespace(host="127.0.0.1", token="", token_required=False),
        review=SimpleNamespace(enabled=True, token_hours=72, base_url="", host="127.0.0.1"),
        doubao=_cfg(),
    )
    return ConsoleServer(cfg, tmp_path / "db.sqlite", deps=None), root


def test_console_suggest_forwards_reasons_and_returns_fields(tmp_path, monkeypatch):
    server, _root = _make_server(tmp_path)
    store = server._store()
    try:
        store.append_event("t1", "reject_items", json.dumps({
            "category": "top", "issues": [{"file": "a", "reason": "颜色偏黄"}]}), 1.0)
    finally:
        store.close()
    captured = {}

    def fake_run(cfg, template, category, fields, reasons, preview, work, *, limit=None):
        captured.update(category=category, reasons=reasons, work=work, limit=limit)
        return {"summary": "微调", "fields": {"extra": "避免偏黄"}, "suggested": True}

    monkeypatch.setattr(prompt_advice, "run_suggestion", fake_run)

    out = server.suggest_prompts({"category": "top"})

    assert out["ok"] is True
    assert out["suggested"] is True
    assert out["fields"] == {"extra": "避免偏黄"}
    assert out["category"] == "top"
    assert captured["reasons"] == [{"reason": "颜色偏黄", "count": 1}]
    assert captured["limit"] is not None
    assert str(captured["work"]).endswith("top")
