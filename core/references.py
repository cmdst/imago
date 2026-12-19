"""事件处理阶段的参考图接管规划（纯逻辑，不依赖 AstrBot 运行时）。

明确附带在消息中的 Image 组件属于事件级临时文件，必须在事件处理阶段完成
本地化并读入内存，不能推迟到后台任务（事件结束后）才读取。本模块把这段
“接管 + 去重 + 延迟清单”逻辑抽成纯 Python，便于在不完整 mock AstrBot 的
环境下做单元测试。

对本地不可读的明确 Image 组件按来源分类处理：
- HTTP(S)：不调用 converter，进入 strict deferred，由后台
  ``fetch_reference`` 执行逐跳 SSRF 校验与大小限制，避免绕过 imago_fusion 自身的
  远程下载策略；
- ``data:``/``base64://``：事件阶段立即用 ``fetch_reference(None, ...)``
  解码接管（不需要 session），保留魔数识别与大小校验；
- 本地路径 / ``file:`` URI：直接读入内存；
- 裸文件名 / 无可用 source / 无法归类形态：事件阶段用
  ``convert_to_file_path()`` 接管。

仍无法解析时抛异常（严格失败），不静默丢图。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse
from collections.abc import Callable
from typing import Any

from .errors import ProviderTimeout
from .models import ImageInput
from .network import fetch_reference
from .security import redact

try:  # aiohttp 在纯逻辑测试环境可能缺失
    from aiohttp import ClientError as _AiohttpClientError
except ImportError:  # pragma: no cover - 源码环境
    class _AiohttpClientError(Exception):  # type: ignore[too-many-ancestors]
        pass

logger = logging.getLogger("astrbot")

_HTTP_URL = re.compile(r"https?://[^\s<>\]\[()\"']+")
_IMAGE_PLACEHOLDERS = ("[图片]", "[Image]", "[image]")
_SUFFIX_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def quoted_reply_missing_images(
    *, strict: bool, image_sources, quoted_text: str = ""
) -> bool:
    """严格引用回复是否应判定为“引用消息图片无法获取”。

    严格模式只在**完全取不到引用内容**时才算失败：取到正文（且正文不是图片
    占位符）说明引用消息确实存在、只是不含图，此时按纯文生图继续，不应把整轮
    绘图请求打断（用户回复一条文字消息后要求画图是常见用法）。
    """
    if not strict or image_sources:
        return False
    text = str(quoted_text or "").strip()
    if text and not any(marker in text for marker in _IMAGE_PLACEHOLDERS):
        return False
    return True


class ReferencePlanner:
    """在事件处理阶段同步接管明确 Image 组件，生成本地参考图与延迟解析清单。

    plan() 返回 (local_references, deferred)：
    - local_references: 已读入内存的 ImageInput 列表（按内容哈希去重）；
    - deferred: 需要解析的延迟项（引用消息通常由调用方在事件阶段前台解析）：
        {"kind": "reply", "component": ..., "strict": bool}  引用消息远端回退
        {"kind": "source", "source": url, "strict": True}    明确 Image 组件的远程 HTTP(S) 参考图
        {"kind": "source", "source": url, "strict": False}   消息正文里的公网 URL

    reply 项的 strict 判定：引用正文出现图片标记，或“只有引用 id、没有可检查
    正文”的纯引用时为 True（无法排除含图，必须严格失败，避免静默丢图）；只有
    存在明确不含图的引用正文时才为 False（宽松，解析不到也不阻断）。

    明确的 Image 组件本地不可读时按来源分类：
    - HTTP(S) 进入 strict deferred（后台执行 SSRF 与大小校验，不用 converter）；
    - data:/base64:// 事件阶段立即用 fetch_reference 解码接管；
    - 本地路径/file: URI 直接读入；
    - 裸文件名/无可用 source/无法归类形态用 convert_to_file_path() 接管；
    仍无法解析时抛异常（严格失败），不会静默丢图。
    """

    def __init__(self, *, max_upload_bytes: Callable[[], int], extract_quoted_message_images=None):
        self._max_upload_bytes = max_upload_bytes
        self._extract_quoted = extract_quoted_message_images

    @staticmethod
    def _sources_of(component: Any) -> list[str]:
        sources: list[str] = []
        for field in ("path", "url", "file"):
            value = getattr(component, field, None)
            if isinstance(value, str) and value.strip():
                sources.append(value.strip())
        return sources

    @staticmethod
    def _path_of(component: Any) -> Path | None:
        for field in ("path", "url", "file"):
            value = getattr(component, field, None)
            if not isinstance(value, str) or not value.strip():
                continue
            source = value.strip()
            if source.startswith("file:"):
                parsed = urlparse(source)
                source = unquote(parsed.path or "")
                if re.match(r"^/[A-Za-z]:/", source):
                    source = source[1:]
            if source.startswith(("http://", "https://", "data:", "base64://")):
                continue
            try:
                path = Path(source).expanduser().resolve()
                if path.is_file() and not path.is_symlink():
                    return path
            except OSError as exc:
                logger.debug("[ImagoFusion] 解析本地图片来源失败 type=%s", type(exc).__name__)
                continue
        return None

    def _read_path(self, path: Path) -> ImageInput | None:
        try:
            path = Path(path).expanduser().resolve()
        except OSError as exc:
            logger.debug("[ImagoFusion] 解析参考图路径失败 type=%s", type(exc).__name__)
            return None
        if not path.is_file() or path.is_symlink():
            return None
        data = path.read_bytes()
        if not data or len(data) > self._max_upload_bytes():
            raise ValueError("图片格式或大小不符合要求")
        mime = _SUFFIX_MIME.get(path.suffix.lower())
        if not mime:
            raise ValueError("图片格式或大小不符合要求")
        return ImageInput(data=data, mime_type=mime, filename=path.name)

    def _read_component(self, component: Any) -> ImageInput | None:
        path = self._path_of(component)
        if path is None:
            return None
        return self._read_path(path)

    @staticmethod
    async def _convert_component_to_path(component: Any) -> Path | None:
        converter = getattr(component, "convert_to_file_path", None)
        if not callable(converter):
            return None
        try:
            value = await converter()
        except Exception as exc:
            logger.debug("[ImagoFusion] 组件参考图转换失败 type=%s", type(exc).__name__)
            return None
        if not value:
            return None
        try:
            return Path(str(value)).expanduser().resolve()
        except OSError as exc:
            logger.debug("[ImagoFusion] 解析组件参考图路径失败 type=%s", type(exc).__name__)
            return None

    async def plan(self, components) -> tuple[list[ImageInput], list[dict]]:
        local_references: list[ImageInput] = []
        deferred: list[dict] = []
        seen: set[bytes] = set()

        def add_local(image: ImageInput) -> None:
            digest = hashlib.sha256(image.data).digest()
            if digest not in seen:
                seen.add(digest)
                local_references.append(image)

        def contains_image(chain) -> bool:
            for item in chain or []:
                name = type(item).__name__.lower()
                if "image" in name:
                    return True
                if name == "reply" and contains_image(getattr(item, "chain", None) or []):
                    return True
            return False

        def reply_indicates_image(component) -> bool:
            """判定 Reply 是否应按 strict 等待引用消息图片。

            返回 True 的情形：
            - 引用正文（message_str / chain 文本）出现 [图片]/[Image]/[image] 标记；
            - 只有引用 id、且没有任何可检查正文（无 chain 或 chain/message_str
              均为空）的“纯引用”——无法排除含图，必须按 strict 处理，避免后台
              静默丢图。
            返回 False 仅在存在可检查的引用正文且其中没有图片标记时（明确不含图）。
            """
            has_reply_id = any(
                str(getattr(component, field, "") or "").strip()
                for field in ("id", "message_id", "messageId")
            )
            message_str = str(getattr(component, "message_str", "") or "")
            chain_texts = [
                str(getattr(item, "text", "") or getattr(item, "content", "") or "")
                for item in getattr(component, "chain", None) or []
            ]
            markers = ("[图片]", "[Image]", "[image]")
            if any(marker in message_str for marker in markers):
                return True
            if any(marker in text for text in chain_texts for marker in markers):
                return True
            if has_reply_id and not message_str and not any(chain_texts):
                # 纯引用：有 id 但没有可检查正文（含 chain 仅空文本项），无法排除
                # 含图，按严格处理。
                return True
            return False

        async def walk(chain) -> None:
            for component in chain or []:
                name = type(component).__name__.lower()
                if name == "reply":
                    reply_chain = getattr(component, "chain", None) or []
                    has_embedded_image = contains_image(reply_chain)
                    await walk(reply_chain)
                    if not has_embedded_image and self._extract_quoted is not None:
                        deferred.append({
                            "kind": "reply",
                            "component": component,
                            "strict": reply_indicates_image(component),
                        })
                    continue
                if "image" in name:
                    image = self._read_component(component)
                    if image is not None:
                        add_local(image)
                        continue
                    sources = self._sources_of(component)
                    http_source = next(
                        (value for value in sources if value.startswith(("http://", "https://"))),
                        None,
                    )
                    if http_source is not None:
                        # 远程 URL 不在此处下载：交给后台 _resolve_deferred_references
                        # -> fetch_reference，保留 imago_fusion 自身的 SSRF 校验和大小限制。
                        deferred.append({"kind": "source", "source": http_source, "strict": True})
                        continue
                    inline_source = next(
                        (value for value in sources if value.startswith(("data:", "base64://"))),
                        None,
                    )
                    if inline_source is not None:
                        image = await fetch_reference(
                            None,
                            inline_source,
                            max_bytes=self._max_upload_bytes(),
                            block_private=False,
                        )
                        add_local(image)
                        continue
                    # 裸文件名 / 无可用 source / 无法归类形态：事件阶段用 converter 接管。
                    converted = await self._convert_component_to_path(component)
                    if converted is not None:
                        image = self._read_path(converted)
                        if image is not None:
                            add_local(image)
                            continue
                    raise ValueError("参考图无法获取")
                text = getattr(component, "text", None) or getattr(component, "content", None)
                if isinstance(text, str):
                    for url in _HTTP_URL.findall(text):
                        deferred.append({
                            "kind": "source",
                            "source": url.rstrip(".,;!?。，；！？"),
                            "strict": False,
                        })

        await walk(components)
        return local_references, deferred


# ---------------------------------------------------------------------------
# v1.3.0 拒绝判定（纯函数）
# ---------------------------------------------------------------------------
# 设计要点（contract rev3）：
# - 证据优先级：结构化字段（``ProviderError.code`` / ``.finish_reason`` /
#   ``.block_reason``，``NoOutputError`` 同）→ 错误文本正则 → ``unknown``；
# - HTTP 状态码本身**不是**判定依据：只有 400/413/415/422 才允许走文本正则；
#   401/403/404/429/5xx/None 在无结构化证据时永不触发；
# - HTTP 200 的内容拒绝必须由适配器抛结构化 ``NoOutputError``（status=None）；
# - 只把可归因到图片输入的拒绝转文字；整次内容政策拒绝只能做安全净化。
CAPTION_MAX_IMAGES = 4
REJECTION_STATUSES = frozenset({400, 413, 415, 422})
# rev3.1：这些状态永远不触发图片降级（鉴权/限流/不存在/服务端故障）。
EXCLUDED_STATUSES = frozenset({401, 403, 404, 429})
# 内部泛型 code 只表示"插件内部错误类型"，不构成上游业务证据（BF-04）。
_GENERIC_CODES = frozenset({
    # Proxies often repeat HTTP status or error *type* as the business code.
    "400", "413", "415", "422", "invalid_request_error", "invalid_argument",
    "invalid_request", "bad_request", "badrequest", "invalidparameter", "invalid_parameter",
    "provider_error",
    "unsupported_response",
    "no_output",
    "provider_timeout",
    "internal_error",
    "configuration_missing",
    "reference_invalid",
    "quota_denied",
    "send_failed",
    "duplicate_request",
    "duplicate_image",
    "persona_invalid",
})

_STRUCTURED_SAFETY = frozenset({
    "content_policy", "contentpolicy", "content_policy_violation", "safety",
    "safety_violation", "moderation", "moderation_blocked", "nsfw", "sensitive",
    "prohibited", "prohibited_content", "blocked", "blocklist", "content_filter",
    "data_inspection_failed", "datainspectionfailed", "image_safety",
    "spii", "recitation", "unsafe", "refusal", "content_filter_error",
    "inputdatainspectionfailed", "outputdatainspectionfailed", "image_prohibited_content",
})
_STRUCTURED_UNSUPPORTED = frozenset({
    "unsupported_image", "image_not_supported", "images_not_supported",
    "text_only", "textonly", "does_not_support_image", "no_image_support",
    "image_unsupported", "image_input_unsupported", "vision_not_supported",
})
_STRUCTURED_TEXT_REJECTED = frozenset({
    "text_rejected", "prompt_rejected", "prompt_blocked", "prompt_too_long",
    "input_too_long", "invalid_prompt",
})
_STRUCTURED_INVALID = frozenset({
    "invalid_image", "image_invalid", "image_too_large", "image_size_invalid",
    "invalid_image_size", "bad_image", "image_decode_failed",
    "image_format_unsupported", "invalid_image_format", "invalid_image_url", "invalid_image_data",
    "image_parse_error", "image_too_small", "invalid_base64_image", "image_file_too_large",
    "invalidimagetype", "invalidimage", "image_input_error", "invalid_reference_image",
    "invalid_attachment", "image_parse_failed", "image_url_invalid", "image_too_big",
})
# finish_reason / block_reason 的字段语义：只有这些取值才是有意义的业务证据。
_SAFETY_REASONS = frozenset({
    "safety", "image_safety", "prohibited_content", "blocklist", "spii", "content_filter",
    "refusal", "blocked", "image_prohibited_content", "recitation", "content_policy_violation",
})
_TEXT_REASON_VALUES = frozenset({"blocklist", "prompt_blocked", "text_rejected"})
_TEXT_ONLY = re.compile(
    r"(does\s+not|doesn't|not)\s+support\s+(?:image|vision)|text[- ]only|"
    r"not\s+a\s+(?:vision|vlm)|images?\s+(?:are|is)\s+not\s+supported",
    re.I,
)
# Do not pair the 'invalid' of code=invalid_request_error with the 'image'
# of a separate message=Image generation failed (or the reverse with type=...).
_UNSUPPORTED = re.compile(
    r"(?:invalid|unsupported|not\s+supported|not\s+allowed|cannot|can't|"
    r"unable\s+to\s+process|rejected)[^\n=]{0,40}images?|"
    r"images?[^\n=]{0,40}(?:invalid|unsupported|not\s+supported|not\s+allowed|"
    r"too\s+large|exceed|was rejected|is rejected|failed to decode)|"
    r"(?:failed to|unable to|cannot) (?:decode|load|process|download) (?:the )?(?:input )?image",
    re.I,
)
# 参数级 400（quality/思考/分辨率/尺寸）不是图片被拒，必须排除（BF-04）。
_PARAM_REJECTION = re.compile(
    r"(?:quality|image[_-]?size|resolution|aspect[_-]?ratio|thinking|"
    r"thinking[_-]?level|complexity|reasoning[_-]?effort|prompt[_-]?extend|"
    r"watermark)[^\n]{0,40}"
    r"(?:not\s+supported|unsupported|invalid|not\s+allowed|unknown|"
    r"unrecognized|unexpected|must\s+be)",
    re.I,
)
_PARAM_REJECTION_REVERSED = re.compile(
    r"(?:not\s+supported|unsupported|invalid|unknown|unrecognized|unexpected)"
    r"[^\n]{0,40}(?:quality|image[_-]?size|resolution|aspect[_-]?ratio|"
    r"thinking|complexity|reasoning[_-]?effort)",
    re.I,
)
_IMAGE_SIZE = re.compile(
    r"image[^\n]{0,60}(?:size|dimension|resolution)[^\n]{0,40}"
    r"(?:exceed|limit|invalid|too)",
    re.I,
)
_ZH_IMAGE = re.compile(
    r"(?:图片|图像|参考图|附图)[^\n]{0,20}(?:不支持|无效|过大|超限|无法处理|被拒|拒绝|驳回|格式错误|解码失败)|"
    r"(?:不支持|无法解析|无法处理|拒绝接收)[^\n]{0,12}(?:图片|图像|参考图|附图)"
)
_SAFETY_TEXT = re.compile(
    r"content[\s_-]?(?:polic|filter|moderation)|safety|moderation|nsfw|"
    r"prohibited|blocklist|sensitive|violat(?:e|es|ion)|"
    r"不安全|敏感|违规|内容审核|安全策略|安全过滤|涉黄|色情",
    re.I,
)
_TEXT_REJECTED = re.compile(
    r"prompt[^\n]{0,20}(?:too\s+long|exceed)|input[^\n]{0,20}too\s+long|"
    r"max(?:imum)?\s+(?:tokens|length)|上下文.{0,10}(?:过长|超限)|"
    r"prompt[^\n]{0,24}(?:was\s+)?blocked|"
    r"提示词[^\n]{0,16}(?:被拒|不合规)",
    re.I,
)
_NON_IMAGE_EXCLUSIONS = re.compile(
    r"api[\s_-]?key|unauthoriz|forbidden|permission|quota|rate[\s_-]?limit|"
    r"insufficient|balance|billing|model\s+not\s+found|no\s+such\s+model",
    re.I,
)


@dataclass(frozen=True)
class RejectionVerdict:
    """一次失败尝试的拒绝判定结果。

    ``kind`` 取值：``image_unsupported`` / ``image_invalid`` / ``safety`` /
    ``text_rejected`` / ``unknown``。``convertible`` 表示"这次失败可归因到附件本身、
    且允许改写成纯文字"：**v1.4.3 的降级判据 = ``convertible`` 且 ``evidence`` 非空**
    （``services.scheduler`` 的 ``_conversion_verdict``）。``safety``（明确的整次内容
    政策拒绝）恒为 ``False``，因此永远不借文字绕开。
    """

    kind: str = "unknown"
    convertible: bool = False
    evidence: str = ""
    detail: str = ""
    parameter: str = ""  # 仅调度层补充的已知参数名；绝不存上游原文。


# 只识别改写场景无法修复的选项。不从上游摘要复制自由文本、值或任意键名。
_REQUEST_OPTIONS = frozenset({
    "size", "aspect_ratio", "image_size", "resolution", "quality", "model", "n",
    "complexity", "thinking", "thinking_level", "reasoning_effort", "output_format",
    "output_compression", "response_format", "background", "input_fidelity", "moderation",
    "watermark", "prompt_extend", "style",
})
# 固定枚举才可以进任务详情；不回显任意 code、message、键值或请求体。
_PUBLIC_BAD_REQUEST_CODES = frozenset({
    "invalid_request_error", "invalid_argument", "invalid_parameter", "invalid_value",
    "unknown_parameter", "unsupported_parameter", "unsupported_value", "missing_required_parameter",
    "invalid_size", "invalid_image_size", "invalid_image", "unsupported_image", "prompt_too_long",
    "content_policy_violation", "model_not_found",
})


def bad_request_label(exc: BaseException) -> str:
    code = str(getattr(exc, "code", "")).strip().lower()
    return f"HTTP 400 · {code}" if code in _PUBLIC_BAD_REQUEST_CODES else "HTTP 400"


_OPTION_NAME = r"\b(?:" + "|".join(sorted(_REQUEST_OPTIONS)) + r")\b"
_BAD_OPTION = re.compile(
    r"(?:\b(?:invalid|unsupported|unknown|unrecognized|unexpected|missing)\b"
    r"(?:\s+(?:request|parameter|argument|field|value|for|of|the|named|supplied|to)){0,5}"
    r"[\s:=`'\"]{1,8}|(?:不支持|无效|未知)(?:的)?(?:参数)?[\s:：`'\"]*)"
    rf"(?P<after>{_OPTION_NAME})|"
    rf"(?P<before>{_OPTION_NAME})[`'\"]?\s*(?:parameter\s+)?(?:is\s+)?"
    r"(?:invalid|unsupported|not (?:allowed|supported|valid)|must be|should be|无效|不支持|不合法|必须为)",
    re.I | re.ASCII,
)


def parameter_verdict(exc: BaseException, verdict: RejectionVerdict) -> RejectionVerdict:
    """细分参数类 400，不改变原附件判定器；安全/提示词拒绝不靠关键词改判。"""
    if (getattr(exc, "status", None) != 400 or getattr(exc, "source", "") == "transport"
            or verdict.kind in {"safety", "text_rejected"}):
        return verdict
    param = str(getattr(exc, "param", "") or "").strip().lower()
    if not param and (verdict.kind == "unknown" or verdict.evidence in {"text", "source:body"}):
        code = str(getattr(exc, "code", "")).strip().lower()
        prefix, _, field = code.partition("_")
        if prefix in {"invalid", "unsupported", "unknown", "missing"} and field in _REQUEST_OPTIONS:
            param = field
        elif match := _BAD_OPTION.search(verdict.detail):
            # “Invalid size for image generation” 也会命中旧的 invalid...image 规则。
            # 不能把 “input image size is invalid” 等附件问题改判为出图选项错误。
            if verdict.convertible and re.search(
                r"(?:input|reference|uploaded|source) images?|image (?:size|resolution)|参考图|输入图",
                verdict.detail, re.I,
            ):
                return verdict
            param = (match["before"] or match["after"]).lower()
    if param in _REQUEST_OPTIONS:
        return RejectionVerdict(evidence="param", parameter=param)
    return verdict


def generic_rejection_code(code: str) -> bool:
    """A generic wrapper must not hide a more specific nested business code."""
    return not code or code.lower() in _GENERIC_CODES


def _business_fields(exc: BaseException) -> tuple[str, str, str, str]:
    """取出**上游业务**字段：code / finish_reason / block_reason / source。

    内部泛型 ``code``（``provider_error``/``no_output`` 等类属性）不算证据；
    只有适配器显式写入实例的 code 才视为上游给出的业务码（BF-04）。
    """
    code = str(exc.__dict__.get("code", "") or "").strip()
    if generic_rejection_code(code):
        code = ""
    finish = str(getattr(exc, "finish_reason", "") or "").strip()
    block = str(getattr(exc, "block_reason", "") or "").strip()
    source = str(getattr(exc, "source", "") or "").strip()
    return code, finish, block, source


def _field_kind(code: str, finish: str, block: str) -> str:
    """按字段语义给出判定；返回空串表示"有证据但无法归类"。"""
    code_l = code.lower().replace("-", "_")
    finish_l = finish.lower().replace("-", "_")
    block_l = block.lower().replace("-", "_")
    if code_l in _STRUCTURED_TEXT_REJECTED or block_l in _TEXT_REASON_VALUES:
        return "text_rejected"
    if code_l in _STRUCTURED_SAFETY or finish_l in _SAFETY_REASONS or block_l in _SAFETY_REASONS:
        return "safety"
    if code_l in _STRUCTURED_UNSUPPORTED:
        return "image_unsupported"
    if code_l in _STRUCTURED_INVALID:
        return "image_invalid"
    return ""


def classify_rejection(
    exc: BaseException,
    *,
    api_type: str = "",
    model: str = "",
) -> RejectionVerdict:
    """把一次失败尝试判定为可降级 / 安全 / 文本 / 未知。

    判定顺序（rev3.1 §6.3）：先排除传输/鉴权/限流/404/5xx 与无证据的 None，
    再读结构化字段（按字段语义），最后才在状态码白名单内走窄文本正则。
    """
    raw = redact(str(exc) or "")
    detail = raw[:200]
    status = getattr(exc, "status", None)
    code, finish, block, source = _business_fields(exc)
    evidence_parts = []
    if code:
        evidence_parts.append(f"code:{redact(code)[:60]}")
    if finish:
        evidence_parts.append(f"finish:{redact(finish)[:60]}")
    if block:
        evidence_parts.append(f"block:{redact(block)[:60]}")
    if source:
        evidence_parts.append(f"source:{redact(source)[:20]}")
    evidence = ",".join(evidence_parts)

    # 1) 排除层：传输/鉴权/限流/不存在/服务端故障永不算图片拒绝。
    if isinstance(exc, (asyncio.TimeoutError, ProviderTimeout)):
        return RejectionVerdict("unknown", False, evidence or "transport", detail)
    if isinstance(exc, _AiohttpClientError):
        return RejectionVerdict("unknown", False, evidence or "transport", detail)
    if source == "transport":
        # native 适配器无法保留原异常类型时用等价排除证据（contract §6.3 排除层）。
        return RejectionVerdict("unknown", False, evidence or "transport", detail)
    if status in EXCLUDED_STATUSES or (isinstance(status, int) and status >= 500):
        return RejectionVerdict("unknown", False, evidence or f"status:{status}", detail)

    # 2) 结构化判定：每个字段是否构成有效证据（OTHER 单独无效）。
    other_only = (block.lower() == "other") and not code and not (
        finish and finish.lower() not in {"other", "stop", "length"}
    )
    reliable = bool(
        code
        or (finish and finish.lower() not in {"other", "stop", "length"})
        or (block and block.lower() not in {"other"})
    )
    if reliable:
        kind = _field_kind(code, finish, block)
        if kind:
            return RejectionVerdict(kind, kind in {"image_unsupported", "image_invalid"}, evidence or "structured", detail)
        # 结构化证据可靠但无法归类：不猜、也不回落到文本正则。
        return RejectionVerdict("unknown", False, evidence or "structured", detail)
    if other_only:
        # contract 2c：OTHER 单独不构成任何类别；只有与 prompt 被拒文本证据
        # 同时命中才归 text_rejected，且不得被普通 safety 文本猜走。
        if _TEXT_REJECTED.search(raw):
            return RejectionVerdict("text_rejected", False, evidence or "text", detail)
        return RejectionVerdict("unknown", False, evidence or "block:OTHER", detail)

    # 3) 文本层：仅在状态码白名单内、且无任何结构化证据时启用（窄路径）。
    if status not in REJECTION_STATUSES:
        return RejectionVerdict("unknown", False, evidence or f"status:{status}", detail)
    if _PARAM_REJECTION.search(raw) or _PARAM_REJECTION_REVERSED.search(raw):
        return RejectionVerdict("unknown", False, evidence or "param", detail)
    if _NON_IMAGE_EXCLUSIONS.search(raw):
        return RejectionVerdict("unknown", False, evidence or "text", detail)
    if _TEXT_REJECTED.search(raw):
        return RejectionVerdict("text_rejected", False, evidence or "text", detail)
    if _SAFETY_TEXT.search(raw):
        return RejectionVerdict("safety", False, evidence or "text", detail)
    if _TEXT_ONLY.search(raw) or _ZH_IMAGE.search(raw):
        return RejectionVerdict("image_unsupported", True, evidence or "text", detail)
    if _IMAGE_SIZE.search(raw):
        return RejectionVerdict("image_invalid", True, evidence or "text", detail)
    if _UNSUPPORTED.search(raw):
        return RejectionVerdict("image_invalid", True, evidence or "text", detail)
    return RejectionVerdict("unknown", False, evidence or "text", detail)
