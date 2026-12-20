"""协议元信息、思考控制与调用级参数的唯一事实源。

v1.4.3 起**节点级 ``custom_params`` 整体退役**：Schema 删除该键、迁移器把可无损
搬走的值搬进 ``default_size`` 或写前阻断、适配器不再读取节点参数、两套界面都不再
提供原始文本或结构化控件。本模块只保留仍然生效的三件事：

- ``API_TYPE_ORDER``：七种协议的**稳定 ID 与顺序**。``core.config.API_TYPES``、
  ``providers/__init__.ADAPTERS``、``core.provider_defaults`` 与两套界面共用这一份；
  中文名是「显示标签」，永不写回配置、永不翻译存量值。
- **思考控制**（``thinking`` 节点一级键）：取值、（面板用）展示文案、逐协议承载字段
  的映射与告警。它是独立通道，不经过任何通用参数字典。
- **调用级参数**（LLM 工具的 ``extra_params``）：仍然受支持，只过滤保留键与空值，
  未知键原样透传（是否发送由各适配器按协议决定）。

另有两个纯函数把尺寸归一成比例串（Gemini / xAI），供适配器复用。

本模块是**纯逻辑**：不读配置、不发请求、不 import ``providers``，因此可以被
``core.config``、``core.provider_defaults`` 与 Web 层同时导入而不产生环。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from .errors import InvalidImageSize

# 七种接口类型：六个旧类型顺序不变，``xai_image`` 追加在末尾（契约 C1）。
# 这是**稳定英文协议值**：配置里的 ``api_type`` 原样读写，界面只替换显示名。
API_TYPE_ORDER = (
    "openai_image",
    "openai_chat",
    "gemini_official",
    "dashscope_multimodal",
    "custom_endpoint",
    "astrbot_native",
    "xai_image",
)

# 调用级参数永远不能覆盖的键：它们由适配器/任务模型按协议自己装配。
# 注意 ``size`` **不在**表内——它是合法的调用级参数，各适配器用 ``reserved`` 显式
# 排除自己的专用槽（例如 Gemini 把 ``size`` 翻译成 ``aspectRatio``）。
RESERVED_REQUEST_KEYS = frozenset({
    "url", "base_url", "authorization", "api_key", "apikey", "token", "secret",
    "password", "timeout", "file", "path", "n", "model", "prompt", "count",
    "messages", "thinking",
    "image", "images", "image_url", "image_urls", "mask", "references",
    "input_image", "input_images",
})

THINKING_VALUES = ("", "off", "low", "medium", "high", "max")
THINKING_LABELS = {
    "": "跟随默认（不发送）",
    "off": "关闭",
    "low": "低",
    "medium": "中",
    "high": "高",
    "max": "最高（协议支持时映射到 xhigh）",
}

#: 协议 → 思考控制的**承载字段名**（只用于界面说明与 ``resolve_thinking`` 的返回值）。
#: 空串表示该协议不发送思考字段。
THINKING_CARRIERS: dict[str, str] = {
    "openai_image": "complexity",
    "openai_chat": "reasoning_effort",
    "gemini_official": "thinking_level",
}

_OPENAI_IMAGE_THINKING = {"off": "low", "low": "low", "medium": "medium", "high": "high", "max": "high"}
_OPENAI_CHAT_THINKING = {"off": "none", "low": "low", "medium": "medium", "high": "high", "max": "xhigh"}

# Gemini 图像模型的思考能力表：只对**显式声明**的模型发送 ``thinkingLevel``。
# 未声明的模型一律不发送（``GEMINI_THINKING_DEFAULT_DENY``），避免把未文档化字段
# 塞给未知模型；``off`` 在这类模型上不可用，写进配置只会得到一条 WARNING。
GEMINI_THINKING_CAPS: dict[str, dict[str, Any]] = {
    "gemini-3.1-flash-lite-image": {
        "levels": ("MINIMAL", "HIGH"),
        "map": {"low": "MINIMAL", "medium": "HIGH", "high": "HIGH", "max": "HIGH"},
        "disable_allowed": False,
    },
}
GEMINI_THINKING_DEFAULT_DENY = True


@dataclass(frozen=True, slots=True)
class ThinkingDecision:
    """一次思考控制的解析结果。

    Attributes:
        carrier: 要写进请求的字段名（``complexity`` / ``reasoning_effort`` /
            ``thinking_level``）；空串表示本次不发送。
        value: 要发送的值（如 ``high`` / ``MINIMAL`` / ``xhigh``）。
        warnings: 需要写 WARNING 的稳定 code（``gemini_thinking_cannot_disable`` 等）。
        debug: 需要写 DEBUG 的整行文案（已含脱敏后的字段）。
    """

    carrier: str = ""
    value: str = ""
    warnings: tuple[str, ...] = ()
    debug: tuple[str, ...] = ()

    @property
    def applied(self) -> bool:
        """是否有字段要写进请求。"""
        return bool(self.carrier)


def thinking_carrier(api_type: str) -> str:
    """返回某协议承载思考控制的字段名；不支持返回空串（界面据此给提示）。"""
    return THINKING_CARRIERS.get(api_type, "")


def request_params(
    extra: Mapping[str, Any] | None,
    *,
    reserved: Iterable[str] = (),
    drop_empty: bool = True,
) -> dict[str, Any]:
    """把**调用级** ``extra_params`` 整理成可以并入请求体的字典。

    节点级参数已退役，这里不再合并任何来自配置的值；它只做三件事：复制调用级
    参数、去掉保留键（``RESERVED_REQUEST_KEYS`` 与适配器自己的专用槽）、按需丢弃
    空值（"留空不发"）。

    Args:
        extra: 调用级参数（来自 LLM 工具的 ``--key value``，值均为字符串）。
        reserved: 适配器自己的专用槽（``size``/``quality`` 等），不允许再进通用参数。
        drop_empty: 为 True 时丢弃 ``""``/``None``。

    Returns:
        整理后的参数字典（未知键原样保留，值不在这里做类型转换）。
    """
    merged: dict[str, Any] = dict(extra or {})
    for key in RESERVED_REQUEST_KEYS:
        merged.pop(key, None)
    for key in reserved:
        merged.pop(key, None)
    if not drop_empty:
        return merged
    return {key: value for key, value in merged.items() if value not in ("", None)}


def resolve_thinking(api_type: str, model: str, value: str) -> ThinkingDecision:
    """把节点的 ``thinking`` 值映射成协议字段（F5、能力表 §4.1）。

    - 空值：什么都不发；
    - 协议不支持（xAI/百炼/原生/自定义）：不发送，只给 DEBUG；
    - Gemini：只有 ``GEMINI_THINKING_CAPS`` 显式声明的模型才发送 ``thinkingLevel``，
      ``off`` 一律不发并 WARN（图像模型思考不可关闭）；
    - OpenAI：``max`` 在 Chat 侧映射 ``xhigh``、Images 侧映射 ``high``。

    Returns:
        :class:`ThinkingDecision`；``carrier`` 为空表示不发送。
    """
    text = str(value or "").strip().lower()
    if not text:
        return ThinkingDecision()
    if text not in THINKING_VALUES[1:]:
        return ThinkingDecision(debug=(
            f"思考控制 忽略 api_type={api_type} value={text} reason=invalid_value",
        ))
    if api_type == "openai_image":
        if model.strip().lower() in ("dall-e-2", "dall-e-3"):
            return ThinkingDecision(debug=("思考控制 忽略 api_type=openai_image reason=unsupported_model",))
        return ThinkingDecision("complexity", _OPENAI_IMAGE_THINKING[text])
    if api_type == "openai_chat":
        return ThinkingDecision("reasoning_effort", _OPENAI_CHAT_THINKING[text])
    if api_type == "gemini_official":
        if text == "off":
            return ThinkingDecision(
                warnings=("gemini_thinking_cannot_disable",),
                debug=(f"思考控制 忽略 api_type={api_type} value=off reason=cannot_disable",),
            )
        caps = GEMINI_THINKING_CAPS.get(str(model or "").strip())
        if caps is None:
            return ThinkingDecision(debug=(
                f"思考控制 忽略 api_type={api_type} model={model} value={text} "
                "reason=model_capability_undeclared",
            ))
        level = str(caps["map"][text])
        debug: tuple[str, ...] = ()
        if level != text.upper():
            debug = (f"思考控制 粗映射 value={text} sent={level}",)
        return ThinkingDecision("thinking_level", level, (), debug)
    return ThinkingDecision(debug=(
        f"思考控制 忽略 api_type={api_type} value={text} reason=unsupported",
    ))


PIXEL_SIZE = re.compile(r"([1-9][0-9]{0,5})\s*[x*×]\s*([1-9][0-9]{0,5})", re.IGNORECASE)


def openai_image_size(request, config) -> str:
    """唯一的 OpenAI 画幅换算：适配器、预览和恢复均以本轮模型为准。"""
    value = (str(request.size or "").strip() or str(request.aspect_ratio or "").strip()
             or str(config.default_size or "").strip()).lower()
    if value in ("", "auto"):
        return value
    if len(value) > 64:
        raise InvalidImageSize()
    pixels = PIXEL_SIZE.fullmatch(value)
    if pixels:
        return f"{pixels[1]}x{pixels[2]}"
    ratio = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*[:：]\s*([0-9]+(?:\.[0-9]+)?)", value)
    if not ratio:
        raise InvalidImageSize()
    width, height = map(Decimal, ratio.groups())
    if not width or not height:
        raise InvalidImageSize()
    model = config.model.strip().lower()
    if width == height or model == "dall-e-2":
        return "1024x1024"
    long_edge = 1792 if model == "dall-e-3" else 1536
    return f"{long_edge}x1024" if width > height else f"1024x{long_edge}"


def gemini_aspect_ratio(size: str) -> str:
    """把尺寸归一成 Gemini 的 ``aspectRatio``；无法识别返回空串。

    规则与 ``providers.gemini`` 既有实现一致（吸收上游 v1.3.0 F2）：比例串原样，
    像素尺寸按最大公约数约分，``auto``/空/乱码不产生值。
    """
    text = str(size or "").strip()
    if not text:
        return ""
    if re.fullmatch(r"\d+(?:\.\d+)?:\d+(?:\.\d+)?", text):
        return text
    match = re.fullmatch(r"(\d{1,6})\s*[x*×]\s*(\d{1,6})", text, re.IGNORECASE)
    if match is None:
        return ""
    width, height = int(match.group(1)), int(match.group(2))
    if width <= 0 or height <= 0:
        return ""
    divisor = _gcd(width, height)
    return f"{width // divisor}:{height // divisor}"


def _gcd(left: int, right: int) -> int:
    """整数最大公约数（避免为纯逻辑模块引入 math 之外的东西）。"""
    while right:
        left, right = right, left % right
    return left


def xai_aspect_ratio(size: str) -> str:
    """把尺寸归一成 xAI 的 ``aspect_ratio``；无法识别返回空串。

    与 Gemini 的区别：``auto`` 是 xAI 的合法值，原样直传。
    """
    text = str(size or "").strip()
    if not text:
        return ""
    if text.lower() == "auto":
        return "auto"
    return gemini_aspect_ratio(text)


def format_param(value: Any) -> str:
    """把参数值序列化为请求字段（bool→``true``/``false``，其余 ``str``）。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)
