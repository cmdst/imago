"""群聊绘图失败的公开话术，不接收原始异常或画面提示词。"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

from .security import redact_debug

FALLBACK = "这次没能画出来，等会儿再试试好吗？"
SIGNAL = "这次暂时画不出来，还没有图片能发给对方。"
RULE = "请按当前人设说一句简短、自然、体贴的话，可以给一个日常的小理由圆场。"
PROTOCOL = (
    "不要声称已经画好或保证稍后自动发送；不要提及任何技术原因、系统、节点、模型、配置、状态码或额度。"
    "只输出对用户说的话。"
)
INSTRUCTIONS = RULE + PROTOCOL

# 人设可自定义，模型也可能不遵循提示；可疑回复直接丢弃，而不是显示替换符。
_TECHNICAL = re.compile(
    r"系统|技术|节点|模型|接口|配置|额度|限流|超时|鉴权|凭据|密钥|服务器|上游|网络|错误|报错|状态码|账单"
    r"|\b(?:api|http|https|provider\w*|server\w*|sdk|token|error\w*|timeout|endpoint\w*|quota|rate.limit)\b"
    r"|(?<!\d)[45]\d{2}(?!\d)|(?:sk|rk|pk)-[A-Za-z0-9_-]{8,}",
    re.IGNORECASE,
)


def safe_completion(value: object, identifiers: Iterable[str]) -> str:
    if not isinstance(value, str) or not value or len(value) > 500:
        return ""
    readable = "".join(ch for ch in value if ch.isprintable() or ch.isspace())
    normalized = unicodedata.normalize("NFKC", readable)
    folded = normalized.casefold()
    if redact_debug(normalized) != normalized or _TECHNICAL.search(normalized):
        return ""
    if any(item and unicodedata.normalize("NFKC", item).casefold() in folded for item in identifiers):
        return ""
    return " ".join(readable.split())[:120]