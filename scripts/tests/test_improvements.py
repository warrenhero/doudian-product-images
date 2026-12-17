"""本轮改进的回归测试：口令脱敏、配置备份轮转、状态目录、统一日志、选择结果落表、静态资源。"""

from __future__ import annotations

import logging
from pathlib import Path
from types import MethodType, SimpleNamespace

import yaml

from pipeline import config as config_mod
from pipeline import logging_setup
from pipeline.orchestrator import Orchestrator
from pipeline.sanitize import redact, redact_url
from pipeline.state_paths import DB_FILE, state_file, state_root
from pipeline.store import Store


def test_redact_hides_tokens_in_query_and_path():
    text = "GET /r/abc123?token=secret-xyz&x=1 /api/r/tok2 /media/tok3/main/1.png?w=600"
    hidden = redact(text)

    assert "secret-xyz" not in hidden
    assert "abc123" not in hidden and "tok2" not in hidden and "tok3" not in hidden
    assert "token=***" in hidden and "&x=1" in hidden
    assert redact_url("http://host:8765/?token=abc") == "http://host:8765/?token=***"


def test_patch_config_keeps_recent_backups_only(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"a": 1}), encoding="utf-8")

    for i in range(config_mod.CONFIG_BACKUP_KEEP + 4):
        config_mod.patch_config_file(path, lambda data, i=i: data.update({"a": i}))

    backups = list(tmp_path.glob("config.yaml.bak-*"))
    assert len(backups) == config_mod.CONFIG_BACKUP_KEEP
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["a"] == config_mod.CONFIG_BACKUP_KEEP + 3


def test_state_root_prefers_absolute_config_and_falls_back(tmp_path):
    staging = tmp_path / "staging"
    state = tmp_path / "state"

    assert state_root(SimpleNamespace(staging_root=staging)) == staging
    assert state_root(SimpleNamespace(staging_root=staging, state_root=Path(".state"))) == staging
    assert state_root(SimpleNamespace(staging_root=staging, state_root=state)) == state
    assert state_file(SimpleNamespace(staging_root=staging, state_root=state), DB_FILE) == state / DB_FILE


def test_selections_table_roundtrip_and_latest(tmp_path):
    store = Store(tmp_path / "state.db")
    try:
        store.init()
        assert store.get_selection("selected", "t1", 1) is None
        store.put_selection("selected", "t1", 1, {"category": "上衣"}, 1.0)
        store.put_selection("review_selection", "t1", 1, {"main": "a"}, 1.0, review_round=1)
        store.put_selection("review_selection", "t1", 1, {"main": "b"}, 2.0, review_round=2)
        store.put_selection("review_selection", "t1", 1, {"main": "c"}, 3.0, review_round=2)

        assert store.get_selection("selected", "t1", 1) == {"category": "上衣"}
        assert store.get_selection("review_selection", "t1", 1, review_round=1) == {"main": "a"}
        assert store.get_selection("review_selection", "t1", 1, review_round=2) == {"main": "c"}
        assert store.get_selection("review_selection", "t1", 1) == {"main": "c"}
        assert store.get_selection("selected", "t1", 2) is None
    finally:
        store.close()


def test_event_mirrors_selection_and_reader_falls_back(tmp_path):
    store = Store(tmp_path / "state.db")
    store.init()
    orch = SimpleNamespace(store=store)
    try:
        Orchestrator._event(orch, "t1", "review_selection", 10.0,
                            {"version": 1, "round": 2, "selections": {"main": "v2"}})
        Orchestrator._event(orch, "t1", "selected", 11.0,
                            {"version": 1, "selection": {"category": "上衣"}})
        assert store.get_selection("review_selection", "t1", 1, review_round=2) == {"main": "v2"}
        assert store.get_selection("selected", "t1", 1) == {"category": "上衣"}

        orch._events = MethodType(lambda self, tid, kind: [
            {"version": 1, "round": 3, "selections": {"main": "legacy"}}] if kind == "review_selection" else [], orch)
        assert Orchestrator._load_review_selection(orch, "t1", 1, 2) == {"main": "v2"}
        assert Orchestrator._load_review_selection(orch, "t1", 1, 3) == {"main": "legacy"}
        assert Orchestrator._load_review_selection(orch, "t1", 1) == {"main": "v2"}
    finally:
        store.close()


def test_logging_setup_writes_to_rotating_file(tmp_path):
    cfg = SimpleNamespace(staging_root=tmp_path / "staging", state_root=tmp_path / "state")
    logger = logging_setup.setup_logging(cfg)
    try:
        logger.info("hello-token?token=secret")
        for handler in logging.getLogger().handlers:
            handler.flush()
        content = (tmp_path / "state" / "console.log").read_text(encoding="utf-8")
        assert "hello-token?token=***" in content
        assert "secret" not in content
    finally:
        root = logging.getLogger()
        for handler in list(root.handlers):
            if getattr(handler, "baseFilename", "").startswith(str(tmp_path)):
                root.removeHandler(handler)
                handler.close()


def test_static_assets_extracted_and_referenced():
    base = Path(__file__).resolve().parents[1] / "pipeline"
    for name in ("console.css", "console.js", "review.css", "review.js"):
        assert (base / "static" / name).is_file(), name
    console_html = (base / "console_ui.html").read_text(encoding="utf-8")
    review_html = (base / "review_ui.html").read_text(encoding="utf-8")
    assert '/static/console.css' in console_html and '/static/console.js' in console_html
    assert '/static/review.css' in review_html and '/static/review.js' in review_html
    assert "<style>" not in console_html and "<style>" not in review_html
