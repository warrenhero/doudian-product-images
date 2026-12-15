"""对外展示的版本号。

内部仍用整数版本与 `v<version>` 暂存目录；测试阶段对外统一为 0.x.0，
正式发布后再切换主版本号。
"""


def version_label(version: int) -> str:
    """内部版本 1/2/3 → 0.1.0 / 0.2.0 / 0.3.0。"""
    return f"0.{version}.0"
