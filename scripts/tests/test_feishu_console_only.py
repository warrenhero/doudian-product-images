from pathlib import Path

import check_env
from pipeline.config import FeishuConfig
from pipeline.feishu import build_review_card, send_text, upload_image


def test_feishu_identity_defaults_to_bot():
    cfg = FeishuConfig(chat_id="", review_timeout_hours=12, expire_hours=24,
                       lark_cli="lark-cli")
    assert cfg.identity == "bot"


def test_review_card_without_callbacks_has_no_actions():
    card = build_review_card("p", 1, {"orig": 1, "refined": 2, "douyin": 3}, "summary",
                             "t1", review_round=1, review_url="https://x/r/t",
                             console_url="https://x/", callbacks=False)
    tags = [element["tag"] for element in card["elements"]]
    assert "action" not in tags
    text = card["elements"][0]["text"]["content"]
    assert "控制台" in text


def test_review_card_with_callbacks_keeps_actions():
    card = build_review_card("p", 1, {"orig": 1, "refined": 2, "douyin": 3}, "summary",
                             "t1", review_round=1, callbacks=True)
    assert any(element["tag"] == "action" for element in card["elements"])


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


def test_upload_image_omits_as_by_default(tmp_path: Path):
    image = tmp_path / "a.jpg"
    image.write_bytes(b"jpg")
    calls = []

    def run(cmd):
        calls.append(cmd)
        return 0, '{"image_key": "img_1"}'

    upload_image(image, run, identity="")

    assert "--as" not in calls[0]


def test_check_feishu_accepts_cli_without_auth_status(monkeypatch):
    monkeypatch.setattr(check_env.shutil, "which",
                        lambda name: "C:/fake/lark-cli" if name == "lark-cli" else None)
    monkeypatch.setattr(check_env, "_run",
                        lambda cmd, timeout=60: (1, 'Error: unknown command "status"'))

    item = check_env._check_feishu()

    assert item["ok"] is True
    assert "未验证" in item["detail"]
