"""飞书待处理卡片：格式、按钮探测与发送失败时的状态处理。"""

from pipeline.feishu import build_blocked_card


def test_blocked_card_includes_count_and_console_link():
    card = build_blocked_card(
        "wt1", 1, ["a.jpg：颜色偏暗", "b.jpg：背景不纯"], "t1",
        review_round=2, console_url="https://x/", callbacks=False)

    assert card["header"]["title"]["content"] == "商品图待处理 · wt1 · 0.1.0"
    content = card["elements"][0]["text"]["content"]
    assert "共 2 张" in content
    assert "· a.jpg：颜色偏暗" in content and "· b.jpg：背景不纯" in content
    assert "[统一控制台：继续重跑 / 人工接手 / 暂不处理](https://x/)" in content
    assert all(element["tag"] != "action" for element in card["elements"])


def test_blocked_card_actions_only_when_callbacks_enabled():
    card = build_blocked_card("wt1", 1, ["a.jpg：颜色偏暗"], "t1",
                              review_round=2, console_url="https://x/",
                              callbacks=True)
    actions = next(element for element in card["elements"]
                   if element["tag"] == "action")["actions"]

    assert [action["text"]["content"] for action in actions] == [
        "继续重跑", "人工接手", "暂不处理"]
    assert [action["value"]["action"] for action in actions] == [
        "retry", "manual", "skip"]

