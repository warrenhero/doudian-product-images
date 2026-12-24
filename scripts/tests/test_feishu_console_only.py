import check_env
from pipeline.config import FeishuConfig
from pipeline.feishu import build_review_card, send_card, send_text


def test_feishu_identity_defaults_to_bot():
    cfg = FeishuConfig(chat_id="", review_timeout_hours=12, expire_hours=24,
                       lark_cli="lark-cli")
    assert cfg.identity == "bot"


def test_review_card_is_notification_only_with_links():
    card = build_review_card("p", 1, {"orig": 1, "refined": 2, "douyin": 3}, "summary",
                             review_url="https://x/r/t", console_url="https://x/")
    tags = [element["tag"] for element in card["elements"]]
    assert "action" not in tags
    text = card["elements"][0]["text"]["content"]
    assert "[逐图审核：选择每张图的最终版本](https://x/r/t)" in text
    assert "[统一控制台：排队、进度与失败原因](https://x/)" in text
    assert "审核只走控制台逐图审核页；卡片仅作通知。" in text


def test_review_card_warns_incomplete_products_and_archive_state():
    archived = build_review_card("p", 1, {"orig": 1, "refined": 2, "douyin": 3,
                                          "failed": 2}, "summary", archived=True)
    text = archived["elements"][0]["text"]["content"]
    assert "成品不完整：本次有 2 张图未通过或未生成" in text
    assert "已自动归档到 03_成图" in text

    awaiting = build_review_card("p", 1, {"orig": 1, "refined": 0, "douyin": 0,
                                          "failed": 2}, "summary", archived=False)
    text = awaiting["elements"][0]["text"]["content"]
    assert "成品不完整：本次有 2 张图未通过或未生成" in text
    assert "未自动归档" in text
    assert "已完成，请审核。" not in text


def test_send_text_omits_as_when_identity_empty():
    calls = []

    def run(cmd):
        calls.append(cmd)
        return 0, '{"message_id": "m"}'

    send_text("oc", "hi", run, identity="")

    assert "--as" not in calls[0]


def test_send_text_includes_as_when_identity_set():
    calls = []

    def run(cmd):
        calls.append(cmd)
        return 0, '{"message_id": "m"}'

    send_text("oc", "hi", run, identity="bot")

    assert calls[0][calls[0].index("--as") + 1] == "bot"


def test_send_text_retries_without_as_when_identity_rejected():
    """受限/旧版 lark-cli 拒绝 --as bot 时，去掉 --as 用默认身份重发。"""
    calls = []
    rejected = (
        '{\n  "ok": false,\n  "identity": "user",\n  "error": {\n'
        '    "type": "validation",\n    "subtype": "invalid_argument",\n'
        '    "message": "--as bot is not permitted in this build (UAT-only)"\n  }\n}\n'
    )

    def run(cmd):
        calls.append(cmd)
        if "--as" in cmd:
            return 1, rejected
        return 0, '{"message_id": "m"}'

    assert send_text("oc", "hi", run, identity="bot") == "m"
    assert "--as" in calls[0]
    assert "--as" not in calls[1]


def test_send_card_retries_without_as_on_unknown_flag():
    """旧版 lark-cli 不认识 --as 时，同样去掉该参数重发卡片。"""
    calls = []
    rejected = '{\n  "ok": false,\n  "error": {\n    "type": "validation",\n' \
               '    "message": "unknown flag: --as"\n  }\n}\n'

    def run(cmd):
        calls.append(cmd)
        if "--as" in cmd:
            return 1, rejected
        return 0, '{"message_id": "om_2"}'

    card = build_review_card("p", 1, {"orig": 1, "refined": 1, "douyin": 1}, "")
    assert send_card("oc", card, run, identity="bot") == "om_2"
    assert "--as" in calls[0]
    assert "--as" not in calls[1]


def test_check_feishu_accepts_cli_without_auth_status(monkeypatch):
    monkeypatch.setattr(check_env.shutil, "which",
                        lambda name: "C:/fake/lark-cli" if name == "lark-cli" else None)
    monkeypatch.setattr(check_env, "_run",
                        lambda cmd, timeout=60: (1, 'Error: unknown command "status"'))

    item = check_env._check_feishu()

    assert item["ok"] is True
    assert "未验证" in item["detail"]
