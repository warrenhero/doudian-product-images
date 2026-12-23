"""旧版验收重试（RETRYING）已随单链路生图移除。

单张图片在 single_pass 内最多生成 4 次，不通过的图记入 failures.json 且不阻断
其他图片；这里的旧用例直接调用已删除的 _failed_round，故一并移除。
"""
