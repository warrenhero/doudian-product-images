"""建群去重：同一次安装/登录里只建一个群。

多个入口（安装、bootstrap、控制台启动、重新登录）都可能触发建群，
原来只检查 config 里 chat_id 是否为空，没有互斥，几秒的空窗就会各建一个。
"""
import json
import os
import time
from types import SimpleNamespace

from pipeline.feishu_group import ensure_group

NAME = "商品图审核-WY"


def _cfg(tmp_path, chat_id=""):
    return SimpleNamespace(
        staging_root=tmp_path,
        feishu=SimpleNamespace(chat_id=chat_id, lark_cli="lark-cli", identity="bot"),
    )


def _config(tmp_path, chat_id=""):
    path = tmp_path / "config.yaml"
    path.write_text(f"feishu:\n  chat_id: '{chat_id}'\n", encoding="utf-8")
    return path


def _status(cmd):
    # lark_cli 会被 resolve_cli 换成绝对路径，按子命令判断
    return "auth" in cmd and "status" in cmd


def test_existing_chat_id_skips_everything(tmp_path):
    path = _config(tmp_path, "oc_keep")

    def run(cmd):
        raise AssertionError(f"已有 chat_id 不应再调用：{cmd}")

    result = ensure_group(_cfg(tmp_path, "oc_keep"), path, run_fn=run)

    assert result.chat_id == "oc_keep"
    assert result.created is False
    assert result.note == ""


def test_reuses_existing_same_name_group(tmp_path):
    """并发时另一个入口已经建好了同名群，这里应直接复用，不再建第二个。"""
    path = _config(tmp_path)
    created = []

    def run(cmd):
        if _status(cmd):
            return 0, '{"data":{"openId":"ou_1","userName":"王勇"}}'
        if "+chat-search" in cmd:
            return 0, json.dumps({"ok": True, "data": {"chats": [
                {"chat_id": "oc_existing", "name": NAME}]}})
        if "+chat-create" in cmd:
            created.append(cmd)
            return 0, '{"data":{"chat_id":"oc_new"}}'
        raise AssertionError(f"未预期的调用：{cmd}")

    result = ensure_group(_cfg(tmp_path), path, run_fn=run, hostname="WY")

    assert result.chat_id == "oc_existing"
    assert result.created is False
    assert created == []
    assert "oc_existing" in path.read_text(encoding="utf-8")


def test_creates_group_when_no_same_name(tmp_path):
    path = _config(tmp_path)
    created = []

    def run(cmd):
        if _status(cmd):
            return 0, '{"openId":"ou_1","userName":"王勇"}'
        if "+chat-search" in cmd:
            return 0, '{"data":{"chats":[]}}'
        if "+chat-create" in cmd:
            created.append(cmd)
            return 0, '{"data":{"chat_id":"oc_new"}}'
        raise AssertionError(f"未预期的调用：{cmd}")

    result = ensure_group(_cfg(tmp_path), path, run_fn=run, hostname="WY")

    assert result.chat_id == "oc_new"
    assert result.created is True
    assert len(created) == 1
    assert "oc_new" in path.read_text(encoding="utf-8")


def test_skips_when_another_process_holds_lock(tmp_path):
    """锁被占用时直接跳过，不建群也不改配置。"""
    path = _config(tmp_path)
    (tmp_path / "ensure_group.lock").write_text("", encoding="utf-8")
    calls = []

    def run(cmd):
        calls.append(cmd)
        return 0, "{}"

    result = ensure_group(_cfg(tmp_path), path, run_fn=run, hostname="WY",
                          lock_timeout=0.2)

    assert result.chat_id == ""
    assert result.created is False
    assert "正在" in result.note
    assert calls == []


def test_stale_lock_is_ignored(tmp_path):
    """进程崩溃留下的旧锁不应该永久挡住建群。"""
    path = _config(tmp_path)
    lock = tmp_path / "ensure_group.lock"
    lock.write_text("", encoding="utf-8")
    old = time.time() - 3600
    os.utime(lock, (old, old))

    def run(cmd):
        if _status(cmd):
            return 0, '{"openId":"ou_1","userName":"王勇"}'
        if "+chat-search" in cmd:
            return 0, '{"data":{"chats":[]}}'
        if "+chat-create" in cmd:
            return 0, '{"data":{"chat_id":"oc_new"}}'
        raise AssertionError(f"未预期的调用：{cmd}")

    result = ensure_group(_cfg(tmp_path), path, run_fn=run, hostname="WY",
                          lock_timeout=0.5)

    assert result.chat_id == "oc_new"
    assert not lock.exists()
