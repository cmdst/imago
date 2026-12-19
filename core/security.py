from __future__ import annotations

import json
import re
from pathlib import Path

# 解析值的跨度而不是用贪心文本 regex：JSON 可能套层、含空格/转义，URL 则必须
# 在 &/# 处停下，避免把同一个 URL 中的非凭据查询参数抹掉。
_CREDENTIAL_KEY = (
    r"(?:x[_-](?:goog[_-])?)?api[_-]?keys?|(?:(?:access|auth|refresh|id)[_-]?)?token"
    r"|(?:client[_-]?)?secret(?:[_-]?key)?|(?:proxy[_-])?authorization|password|key"
)
SENSITIVE = re.compile(
    rf"(?P<quoted>(?P<quote>[\"'])(?:{_CREDENTIAL_KEY})(?P=quote)\s*[:=]\s*)"
    rf"|(?P<query>[?&](?:{_CREDENTIAL_KEY})=)"
    rf"|(?<![\w-])(?P<label>{_CREDENTIAL_KEY})[ \t]*[:=][ \t]*"
    r"|(?<![\w-])(?P<bearer>Bearer[ \t]+)(?=[A-Za-z0-9._~+/=-])",
    re.IGNORECASE,
)
_IMAGE_DATA = re.compile(r"(?:data:image/[^\s;\"']+;base64,|base64://)[A-Za-z0-9+/=]+", re.I)
_QUOTED_VALUE = re.compile(r'''"(?:[^"\\\r\n]|\\[^\r\n])*"?|\'(?:[^\'\\\r\n]|\\[^\r\n])*\'?''')
_QUERY_VALUE = re.compile(r"[^\s&#,;}\]\"'<>]+")
_TEXT_VALUE = re.compile(r"(?:Bearer[ \t]+)?[^\s&,;}\]\"'<>]+", re.I)
_BEARER_VALUE = re.compile(r"[A-Za-z0-9._~+/=-]+")
_JSON = json.JSONDecoder()
_REDACTED = "<redacted>"
EXTRA_KEY = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{0,31}$")
# 除凭据/网络键外，还必须拦截会覆盖请求保留字段的键：n/model/size/prompt/count
# 可绕过 count 1-4 上限或覆盖节点配置，messages 可整体替换请求体；v1.3.0 再加图片/
# 参考图/蒙版类键（它们由任务模型与适配器管理，调用级参数不得注入）。
BLOCKED_EXTRA = {
    "url", "base_url", "authorization", "api_key", "token", "secret", "password",
    "timeout", "file", "path", "n", "model", "size", "prompt", "count", "messages",
    "image", "images", "image_url", "image_urls", "mask", "references",
    "input_image", "input_images",
}


def unique_object(pairs: list[tuple]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _sensitive_value(text: str, start: int, *, query: bool) -> tuple[int, str]:
    if query:
        match = _QUERY_VALUE.match(text, start)
        return (match.end() if match else start), _REDACTED
    initial = text[start:start + 1]
    if initial in ('"', "'", "[", "{"):
        # raw_decode 定位整个 JSON 值，不对周围成员二次序列化（保留格式/转义/成员顺序）。
        try:
            _, end = _JSON.raw_decode(text, start)
        except (ValueError, RecursionError):
            if initial in ('"', "'"):
                match = _QUOTED_VALUE.match(text, start)
                return (match.end() if match else start), f"{initial}{_REDACTED}{initial}"
            # 日志可能截断于凭据容器中间；无法安全定位其边界时遮住剩余文本。
            return len(text), f'"{_REDACTED}"'
        return end, f'"{_REDACTED}"'
    match = _TEXT_VALUE.match(text, start)
    return (match.end() if match else start), _REDACTED


def redact(value: object) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    parts: list[str] = []
    end = 0
    while match := SENSITIVE.search(text, end):
        start = match.end()
        if text.startswith(_REDACTED, start):
            # 多层错误链可能反复调用，不能再次消费掩码或破坏 &/# 分隔符。
            next_end, placeholder = start + len(_REDACTED), _REDACTED
        elif match.group("bearer") is not None:
            token = _BEARER_VALUE.match(text, start)
            next_end, placeholder = (token.end() if token else start), _REDACTED
        else:
            next_end, placeholder = _sensitive_value(text, start, query=match.group("query") is not None)
        parts.append(text[end:match.start()])
        prefix = match.group()
        if label := match.group("label"):
            prefix = label + "="  # 兼容现有 `apikey: abc` -> `apikey=<redacted>`。
            # 文本赋值保留 Fusion 旧风格；引号字段维持原分隔符及合法 JSON。
            placeholder = _REDACTED
        elif match.group("quoted") is not None and placeholder == _REDACTED:
            quote = match.group("quote")
            placeholder = f"{quote}{placeholder}{quote}"
        parts.extend((prefix, placeholder))
        end = next_end
    parts.append(text[end:])
    return _IMAGE_DATA.sub("<image-data>", "".join(parts))


def redact_debug(value: object) -> str:
    """用于 DEBUG 追踪的内容脱敏；完整保留提示词结构，不保留凭据、图片、URL 和长数字标识。"""
    text = redact(value)
    text = re.sub(r"https?://[^\s<>\]\[()\"']+", "<url>", text, flags=re.I)
    text = re.sub(r"(?<![\w.])\d{6,}(?![\w.])", "<id>", text)
    text = re.sub(r"(?:[A-Za-z]:[\\/]|/)(?:[^\s<>\"']+[\\/])+[^\s<>\"']*", "<path>", text)
    return text


_LABEL_URL = re.compile(r"https?://[^\s<>\]\[()\"']+", flags=re.I)
_LABEL_PATH = re.compile(r"(?:[A-Za-z]:[\\/]|/)(?:[^\s<>\"']+[\\/])+[^\s<>\"']*")
_LABEL_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


def safe_label(value: object, limit: int = 64) -> str:
    """把配置/调度标签投影成**有界、可记录**的单行文本（节点 id、模型名、api_type）。

    与 :func:`redact_debug` 的区别只在"长数字"一条规则：``redact_debug`` 会把
    ``...-20250901`` 这类版本号/模型别名替换成 ``<id>``，而成功记账必须能回答
    "这次到底是哪个模型出的图"，所以这里保留数字。其余口径一致并额外做两件事：

    1. 凭据与 ``data:image`` base64 掩码（复用 :func:`redact`），URL/本地路径替换；
    2. 控制字符压成空格、折叠连续空白、按 ``limit`` 截断——保证一条日志不会被
       换行或终端控制符切开，也不会因为超长标签污染整行。

    Args:
        value: 任意标签值；``None`` 视作空串（不写 ``None``/``null`` 到日志）。
        limit: 截断长度，默认 64（与既有 ``str(value)[:64]`` 的口径一致）。

    Returns:
        已脱敏、已截断的单行文本（可能为空串，调用方自行决定占位符）。
    """
    text = redact("" if value is None else str(value)).strip()
    text = _LABEL_URL.sub("<url>", text)
    text = _LABEL_PATH.sub("<path>", text)
    text = _LABEL_CONTROL.sub(" ", text)
    text = " ".join(text.split())
    return text[: max(0, int(limit))]


def safe_component(value: str) -> str:
    value = value.strip()
    if not value or value in {".", ".."}:
        raise ValueError("标识符为空或不安全")
    return value.encode("utf-8").hex()


def ensure_child(root: Path, candidate: Path) -> Path:
    root = root.resolve()
    resolved = candidate.resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError("路径越界")
    return resolved


def parse_extra_params(text: str) -> dict[str, str]:
    import shlex
    tokens = shlex.split(text or "")
    if len(tokens) % 2:
        raise ValueError("附加参数必须使用 --key value")
    result: dict[str, str] = {}
    for index in range(0, len(tokens), 2):
        key_token, value = tokens[index:index + 2]
        if not key_token.startswith("--"):
            raise ValueError("附加参数必须使用 --key value")
        key = key_token[2:]
        if not EXTRA_KEY.fullmatch(key) or key.lower() in BLOCKED_EXTRA:
            raise ValueError(f"不允许的附加参数: {key}")
        result[key] = value
    return result
