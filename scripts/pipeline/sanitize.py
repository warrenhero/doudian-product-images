"""日志与提示文本脱敏：访问口令、审核 token 不得写入日志文件。"""

from __future__ import annotations

import re

_QUERY_TOKEN = re.compile(r"(?i)([?&]token=)[^&\s\"']*")
_PATH_TOKEN = re.compile(r"(?P<prefix>/(?:api/r|r|media)/)[^/\s?\"']+")


def redact(text: str) -> str:
    """把查询参数与审核/媒体路径里的 token 替换为 ***。"""
    if not text:
        return text
    value = _QUERY_TOKEN.sub(r"\1***", str(text))
    return _PATH_TOKEN.sub(r"\g<prefix>***", value)


def redact_url(url: str) -> str:
    """带口令的访问链接对外展示前脱敏。"""
    return redact(url or "")
