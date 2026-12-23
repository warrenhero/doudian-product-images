"""内置抠图/分割流程已移除：主图透明背景改由提示词直出。"""

import importlib.util


def test_softkey_and_segment_modules_are_removed():
    assert importlib.util.find_spec("pipeline.softkey") is None
    assert importlib.util.find_spec("pipeline.segment") is None
