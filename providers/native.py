"""Native (AstrBot provider) image adapter.

Routes image generation through a provider already configured inside AstrBot
(the ``astrbot_provider_id`` node field) instead of talking HTTP directly. This
is the migration target of the big-banana bridge: the reverse-proxy / web-model
node is registered in AstrBot, and this adapter only moves image references
around.

Design rules (see ``DESIGN.md`` §2):

- ``session`` and ``api_key`` are ignored: authentication and transport belong
  to the AstrBot provider, whose ``provider_source`` holds the real key.
- The adapter never decodes, downloads or sniffs images. It emits *references*
  (``http(s)://``, ``data:image/...`` or ``base64://``) and lets
  ``imago_fusion.core.network.fetch_reference``/``materialize_result`` do the
  decoding, size check, magic-number check and private-network guard. Downloading
  here would duplicate those guards and silently drift from them.
- Only the four documented reference prefixes are accepted. Bare local paths and
  ``file://`` are rejected: see DESIGN §4 A7, where the original plugin allowed
  a provider-supplied message chain to read arbitrary host files.
"""

from __future__ import annotations

import asyncio
import base64
import re
from collections.abc import AsyncIterator
from typing import Any

from ..core import runtime
from ..core.errors import NoOutputError, ProviderError
from ..core.models import GenerationRequest, ImageResult, ProviderConfig
from ..core.references import (
    REJECTION_STATUSES,
    classify_rejection,
    generic_rejection_code,
)
from .base import ProviderAdapter

# Same Markdown image semantics as the original bridge (big-banana
# ``core/providers/utils.py``): non-greedy alt text, ``<...>`` wrapper stripped.
MARKDOWN_IMAGE = re.compile(r"!\[.*?\]\((.*?)\)")

# Reference prefixes accepted from a provider response. Anything else (bare
# relative/absolute local paths, ``file://``, unknown schemes) is skipped.
_ACCEPTED_PREFIXES = ("http://", "https://", "data:image/", "base64://")

# Cap for the diagnostic text kept from a response without images.
_DETAIL_LIMIT = 200


def _accepted_reference(raw: Any) -> str:
    """Return the reference when it is one of the four allowed forms, else ``""``.

    Args:
        raw: Candidate reference taken from an ``Image`` component or a Markdown
            image link.

    Returns:
        The stripped reference, or an empty string when it must be rejected.
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.startswith("//"):
        # Protocol-relative URL: providers do emit these. http is the pragmatic
        # choice because a reverse proxy in front of the upstream is normally
        # plain http; an https-only redirect would fail loudly instead of
        # silently fetching plaintext.
        return f"http:{text}"
    return text if text.startswith(_ACCEPTED_PREFIXES) else ""


class NativeAdapter(ProviderAdapter):
    """Generate images through an AstrBot-native provider (reverse proxy / web model).

    The node only needs ``astrbot_provider_id``; ``base_url`` and ``api_keys`` are
    irrelevant because AstrBot performs the request with the key stored in its own
    ``provider_sources`` entry.
    """

    def __init__(self, config: ProviderConfig, *, context: Any = None) -> None:
        super().__init__(config, context=context)
        # References already emitted for this task; a streaming provider repeats
        # the complete result in its final frame, and a retried non-stream call
        # can return the same picture again.
        self._referenced: set[str] = set()
        self._last_reason: dict[str, str] = {}
        # 可选只读观察器：调用点在宿主 API 边界，而不是整轮 generate 外层。
        self.prompt_snapshot = None
        # BF-01：原生节点单次 generate 内部的子请求计数（≤4），与调度器的
        # adapter 调用计数分开统计；成功与失败都计数，供降级链路写入 runtime。
        self.subcalls = 0

    async def generate(
        self, session: Any, request: GenerationRequest, api_key: str
    ) -> list[ImageResult]:
        """Call the configured AstrBot provider and return image references.

        Count semantics: a single chat call usually returns one image, so the
        provider is called in a loop until ``count`` distinct references are
        collected, capped at four calls. A missing provider id aborts the loop
        immediately (a wrong id cannot become correct on a retry) so the
        scheduler can fall back to the next node. Individual call failures are
        logged and reported; a partially successful node returns the images it
        did collect instead of failing the whole task.

        Args:
            session: Ignored. Kept for the :class:`ProviderAdapter` interface.
            request: Generation request; ``references`` become ``data:`` URLs and
                ``count`` bounds the number of provider calls.
            api_key: Ignored. The AstrBot provider carries its own credentials.

        Returns:
            One or more ``ImageResult`` objects carrying references (never bytes).

        Raises:
            ProviderError: The node is misconfigured, the provider is missing, or
                every provider call failed.
            NoOutputError: The provider answered but exposed no usable image
                reference (the scheduler settles such tasks as NO_OUTPUT).
        """
        provider_id = self.config.astrbot_provider_id.strip()
        if not provider_id:
            raise ProviderError(
                "原生节点未选择 AstrBot Provider（astrbot_provider_id 为空）"
            )
        # v1.4.3：原生节点不发送任何节点级/调用级参数（节点级已整体退役），也不发送
        # 思考控制，但仍留 DEBUG 痕迹，不静默丢；具体子请求计数（≤4）与调度器的
        # 适配器调用计数分开统计。
        for key in (request.extra_params or {}):
            self._debug(
                "参数 忽略 api_type=astrbot_native key=%s reason=unsupported", key,
            )
        if str(self.config.thinking or "").strip():
            self._debug(
                "思考控制 忽略 api_type=astrbot_native value=%s reason=unsupported",
                self.config.thinking,
            )
        context = self.context if self.context is not None else runtime.context()
        if context is None:
            raise ProviderError("原生节点缺少 AstrBot context，无法调用 Provider")
        image_urls = [
            f"data:{item.mime_type};base64,{base64.b64encode(item.data or b'').decode()}"
            for item in request.references
        ]
        # A single chat call usually returns a single image, so the request is
        # retried up to ``count`` times to honour the requested image count.
        attempts = max(1, min(int(request.count or 1), 4))
        texts: list[str] = []
        last_error: Exception | None = None
        results: list[ImageResult] = []
        for index in range(attempts):
            self.subcalls += 1
            try:
                if self.config.stream:
                    found, text = await self._call_stream(
                        context, provider_id, request.prompt, image_urls
                    )
                else:
                    found, text = await self._call_once(
                        context, provider_id, request.prompt, image_urls
                    )
            except ProviderError as exc:
                last_error = exc
                self._log_attempt_error(provider_id, index + 1, attempts, exc)
                if "不存在" in str(exc) or classify_rejection(exc).kind != "unknown":
                    # Never spend the batch re-sending a rejected request, or let
                    # a later transport error conceal the actionable rejection.
                    break
                continue
            if not found and self._last_reason:
                refusal = NoOutputError(source="native", **self._last_reason)
                if classify_rejection(refusal).kind != "unknown":
                    last_error = refusal
                    break
            if text:
                texts.append(text)
            for item in found:
                if item.url not in self._referenced:
                    self._referenced.add(item.url)
                    results.append(item)
            if len(results) >= attempts:
                break
        if results:
            return results
        if last_error is not None:
            raise last_error
        reason = {key: value for key, value in self._last_reason.items() if value}
        if reason:
            reason["source"] = "native"
        raise NoOutputError(
            f"原生 Provider {provider_id} 未返回图片数据{self._text_detail(texts)}",
            **reason,
        )

    async def _call_once(
        self, context: Any, provider_id: str, prompt: str, image_urls: list[str]
    ) -> tuple[list[ImageResult], str]:
        """Single non-stream call through ``context.llm_generate``.

        ``request_max_retries=1`` keeps AstrBot from retrying a request the node
        timeout is about to abort (DESIGN §2.2). ``max_retries`` is disabled on
        the provider client so the SDK loop cannot spend the node budget on a
        second attempt.

        Args:
            context: AstrBot plugin context used to dispatch the call.
            provider_id: AstrBot chat provider id, e.g. ``cpa_Gemini/web-gemini-image``.
            prompt: Prompt text sent to the provider.
            image_urls: Reference images already encoded as ``data:`` URLs.

        Returns:
            A tuple of ``(image references, response text)``.

        Raises:
            ProviderError: The provider is missing or the call failed.
        """
        try:
            provider = await context.provider_manager.get_provider_by_id(provider_id)
        except Exception:
            # Provider lookup is best-effort: the dispatch below reports the
            # real failure when the id is wrong or the manager is unavailable.
            provider = None
        _disable_provider_retries(provider)
        try:
            # llm_generate 先解析 Provider 再发请求；已知未解析成功不记伪出站。
            if provider is not None and self.prompt_snapshot is not None:
                self.prompt_snapshot(prompt, provider)
            resp = await context.llm_generate(
                chat_provider_id=provider_id,
                prompt=prompt,
                image_urls=image_urls or None,
                request_max_retries=1,
            )
        except Exception as exc:
            if _is_provider_missing(exc):
                raise ProviderError(f"原生 Provider {provider_id} 不存在") from exc
            raise ProviderError(
                f"原生 Provider 请求失败 ({type(exc).__name__})",
                **self._exception_kwargs(exc),
            ) from exc
        return self._extract(resp)

    async def _call_stream(
        self, context: Any, provider_id: str, prompt: str, image_urls: list[str]
    ) -> tuple[list[ImageResult], str]:
        """Streaming call through ``provider.text_chat_stream``.

        AstrBot streams partial frames and repeats the complete result as the last
        frame, so frames are extracted one by one and de-duplicated instead of
        trusting the last frame only (DESIGN §2.3).

        Args:
            provider_id: AstrBot chat provider id.
            prompt: Prompt text sent to the provider.
            image_urls: Reference images already encoded as ``data:`` URLs.

        Returns:
            A tuple of ``(image references, concatenated response text)``.

        Raises:
            ProviderError: The provider is missing or the stream failed.
        """
        try:
            provider = await context.provider_manager.get_provider_by_id(provider_id)
        except Exception as exc:
            raise ProviderError(
                f"原生 Provider 请求失败 ({type(exc).__name__})"
            ) from exc
        if provider is None:
            raise ProviderError(f"原生 Provider {provider_id} 不存在")
        _disable_provider_retries(provider)
        try:
            if self.prompt_snapshot is not None:
                self.prompt_snapshot(prompt, provider)
            frames: AsyncIterator[Any] = provider.text_chat_stream(
                prompt=prompt,
                image_urls=image_urls or None,
                request_max_retries=1,
            )
            images: list[ImageResult] = []
            texts: list[str] = []
            async for frame in frames:
                found, text = self._extract(frame)
                images.extend(found)
                if text:
                    texts.append(text)
        except Exception as exc:
            raise ProviderError(
                f"原生 Provider 流式请求失败 ({type(exc).__name__})",
                **self._exception_kwargs(exc),
            ) from exc
        return images, "".join(texts)

    @staticmethod
    def _reason_fields(source: Any) -> dict[str, str]:
        """v1.3.0 rev3.1：把 AstrBot 返回的拒绝原因收集成结构化字段。

        ``LLMResponse`` 各版本字段不同，这里同时读取对象属性与 ``raw_completion``
        字典；调用方只在拿到非空值时挂到异常上，绝不凭文本猜。
        """
        fields = {"code": "", "finish_reason": "", "block_reason": ""}
        if source is None:
            return fields
        raw = getattr(source, "raw_completion", None)
        # 4.30.x exposes SDK objects as well as dictionaries. Read only reason
        # fields; never serialize a completion (which may contain image data).
        if raw is not None and not isinstance(raw, dict):
            choices = getattr(raw, "choices", None) or getattr(raw, "candidates", None)
            feedback = getattr(raw, "prompt_feedback", None)
            raw = {
                "block_reason": getattr(feedback, "block_reason", None),
                "choices": [choice if isinstance(choice, dict) else {
                    "finish_reason": getattr(choice, "finish_reason", None),
                    "message": {"refusal": getattr(getattr(choice, "message", None), "refusal", None)},
                } for choice in choices] if isinstance(choices, (list, tuple)) else [],
            }
        candidates: list[Any] = [source]
        if isinstance(raw, dict):
            candidates.append(raw)
            error = raw.get("error")
            if isinstance(error, dict):
                candidates.append(error)
        for item in candidates:
            if isinstance(item, dict):
                getter = item.get
            else:
                getter = lambda key, _item=item: getattr(_item, key, None)
            for key in fields:
                if fields[key]:
                    continue
                value = getter(key)
                if value not in (None, ""):
                    fields[key] = str(value)
            if not fields["code"]:
                # AstrBot 各版本把业务码放在 error_code / reason / status 之一；
                # 只取第一个非空值作为 code，不把整段文本当证据（BF-05）。
                for key in ("error_code", "reason"):
                    value = getter(key)
                    if value not in (None, ""):
                        fields["code"] = str(value)
                        break
        for payload in (raw, getattr(source, "body", None)):
            if isinstance(payload, dict):
                for key, value in ProviderAdapter._body_fields(payload).items():
                    if value and (not fields[key] or (key == "code" and generic_rejection_code(fields[key]))
                                  or (key == "finish_reason" and fields[key].lower() in {"stop", "other"})):
                        fields[key] = value
        return fields

    @staticmethod
    def _status_of(source: Any) -> int | None:
        """取可信 HTTP 状态：只认 int（拒绝 bool/字符串/业务文本），未知保持 None。"""
        candidates: list[Any] = [source]
        response = getattr(source, "response", None)
        if response is not None:
            candidates.append(response)
        for item in candidates:
            for attr in ("status", "status_code"):
                value = getattr(item, attr, None)
                if (
                    isinstance(value, int)
                    and not isinstance(value, bool)
                    and 100 <= value <= 599
                ):
                    return value
        return None

    @staticmethod
    def _is_transport_error(exc: BaseException) -> bool:
        """超时/连接类失败：保留等价排除证据，绝不包装成可降级业务拒绝。"""
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            return True
        name = type(exc).__name__
        module = type(exc).__module__ or ""
        return module.startswith("aiohttp") and any(
            token in name for token in ("Client", "Server", "Connection", "Connector")
        )

    @classmethod
    def _exception_kwargs(cls, exc: BaseException) -> dict[str, Any]:
        """从上游异常上提取结构化拒绝字段（无则全空，由分类器判 unknown）。

        R2-03：保留上游可信 ``status``（含 SDK ``response.status``/``status_code``，
        经类型校验），并让超时/连接异常以 ``source=transport`` 保留排除证据；
        未知状态保持 None，绝不从业务字符串伪造 HTTP 状态。
        """
        # Only an explicit causal chain is evidence. Ignore incidental __context__,
        # stop at the outermost trusted status and bound malformed chains.
        for _ in range(5):
            if cls._is_transport_error(exc):
                return {"source": "transport"}
            status = cls._status_of(exc)
            fields = cls._reason_fields(exc)
            payload: dict[str, Any] = {key: value for key, value in fields.items() if value}
            if status is not None:
                payload["status"] = status
                if status in REJECTION_STATUSES:
                    body = getattr(exc, "body", None)
                    detail = ProviderAdapter._error_detail(body) or getattr(exc, "message", "")
                    if not detail and isinstance(body, str):
                        detail = body
                    # Classify locally. Only a closed verdict, not SDK text, leaves this method.
                    verdict = classify_rejection(ProviderError(str(detail or exc)[:512], **payload))
                    if verdict.kind != "unknown" and not verdict.evidence.startswith(("code:", "finish:", "block:")):
                        payload["code"] = verdict.kind
            # Both supported OpenAI sources replace content_filter with this
            # exact exception before returning an LLMResponse. Do not infer HTTP 400.
            if not payload and exc.args == ("API 返回的 completion 由于内容安全过滤被拒绝(非 AstrBot)。",):
                payload["finish_reason"] = "content_filter"
            if payload:
                return {**payload, "source": "native"}
            if exc.__cause__ is None:
                break
            exc = exc.__cause__
        return {}

    def _extract(self, response: Any) -> tuple[list[ImageResult], str]:
        """Extract image references from one ``LLMResponse``.

        Two extraction levels, in the order documented by DESIGN §2.4:

        1. ``result_chain`` ``Image`` components (``url`` first, then ``file``);
        2. Markdown image links inside ``completion_text``.

        Everything becomes a reference string handed to the plugin's network
        layer, which performs decoding, size, magic-number and private-network
        checks.

        Args:
            response: ``astrbot.core.provider.entities.LLMResponse`` (or a test double).

        Returns:
            A tuple of ``(image references, response text)``. The text is only
            returned when the response carried no image reference at all, so a
            fully failed node can show the model's own reason.
        """
        reason = self._reason_fields(response)
        # An empty or STOP trailer must not erase a structured stream refusal.
        if (not self._last_reason or classify_rejection(NoOutputError(**self._last_reason)).kind == "unknown"):
            self._last_reason = reason
        images: list[ImageResult] = []
        chain = getattr(response, "result_chain", None)
        components = getattr(chain, "chain", None) if chain is not None else None
        for component in list(components or []):
            # Imported lazily: the module is only importable inside AstrBot, and
            # pure-logic tests import this adapter without a running AstrBot.
            from astrbot.api.message_components import Image as MessageImage

            if not isinstance(component, MessageImage):
                continue
            reference = _accepted_reference(
                getattr(component, "url", "") or getattr(component, "file", "")
            )
            if reference:
                images.append(ImageResult(url=reference))
            else:
                # Never echo the rejected reference: it may embed credentials.
                runtime.debug_log(
                    "原生 Provider 结果消息链图片引用已跳过（仅允许 http/https/data/base64）"
                )
        text = str(getattr(response, "completion_text", "") or "")
        if images or not text:
            return images, ""
        for match in MARKDOWN_IMAGE.finditer(text):
            source = match.group(1).strip()
            if source.startswith("<") and source.endswith(">"):
                # Markdown allows wrapping the target in angle brackets.
                source = source[1:-1].strip()
            if source.startswith("data:image/"):
                images.append(ImageResult(url=source))
                continue
            reference = _accepted_reference(source)
            if reference:
                images.append(ImageResult(url=reference))
            else:
                runtime.debug_log(
                    "原生 Provider 结果 Markdown 图片引用已跳过（仅允许 http/https/data/base64）"
                )
        if images:
            return images, ""
        return images, text

    def _log_attempt_error(
        self, provider_id: str, index: int, attempts: int, exc: Exception
    ) -> None:
        """Report one failed provider attempt for diagnostics.

        Args:
            provider_id: AstrBot provider id being attempted.
            index: 1-based attempt number.
            attempts: Total planned attempts.
            exc: Failure raised by the attempt.
        """
        runtime.debug_log(
            "原生 Provider 尝试失败 provider=%s attempt=%d/%d type=%s detail=%s",
            provider_id,
            index,
            attempts,
            type(exc).__name__,
            str(exc),
        )
        runtime.report_provider_error(self.config, exc)

    @staticmethod
    def _text_detail(texts: list[str]) -> str:
        """Build a short, redacted diagnostic suffix from response texts.

        Args:
            texts: Response texts collected from failed attempts.

        Returns:
            A ``: detail`` suffix, or an empty string when there is nothing to show.
        """
        if not texts:
            return ""
        from ..core.security import redact_debug

        detail = redact_debug(" ".join(texts)).strip()[:_DETAIL_LIMIT]
        return f": {detail}" if detail else ""


def _disable_provider_retries(provider: Any) -> None:
    """Disable the OpenAI SDK retry loop for one AstrBot-native call.

    ``request_max_retries=1`` only bounds the ``tenacity`` wrapper around the
    call; the ``AsyncOpenAI`` client built by AstrBot keeps its own default
    ``max_retries=2`` and retries timeouts and connection errors on its own
    (``openai/_base_client.py``). Image generation through a reverse proxy
    already runs minutes long, so a hidden second attempt can outlive the node
    timeout: the scheduler kills the second request while it is running and the
    task settles with no output and no fallback.

    Args:
        provider: Provider instance returned by AstrBot's provider manager. It
            may be a test double, so every attribute lookup is defensive.
    """
    client = getattr(provider, "client", None)
    max_retries = getattr(client, "max_retries", None)
    if not isinstance(max_retries, int) or max_retries <= 0:
        return
    client.max_retries = 0
    logger = getattr(provider, "logger", None)
    if logger is not None and hasattr(logger, "debug"):
        # The SDK reads ``max_retries`` on every request, so one assignment
        # covers the whole adapter call.
        logger.debug(
            "原生 Provider SDK 重试已关闭（原 max_retries=%d），单次请求由节点预算兜底",
            max_retries,
        )


def _is_provider_missing(exc: Exception) -> bool:
    """Detect an AstrBot "provider not found" failure.

    ``astrbot.core.exceptions.ProviderNotFoundError`` is not importable outside
    AstrBot, so the class name is matched instead; the exception chain is walked
    because AstrBot may wrap it.

    Args:
        exc: Exception raised by the provider call.

    Returns:
        True when the failure means "no such provider id".
    """
    current: BaseException | None = exc
    while current is not None:
        if type(current).__name__ == "ProviderNotFoundError":
            return True
        current = current.__cause__ or current.__context__
    return False
