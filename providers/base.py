from __future__ import annotations

import base64
from abc import ABC, abstractmethod
from collections.abc import Iterable
from typing import Any

from ..core.errors import NoOutputError, UnsupportedResponse
from ..core.models import GenerationRequest, ImageInput, ImageResult, ProviderConfig
from ..core.network import detect_image_mime
from ..core.params import (
    ThinkingDecision,
    request_params,
    resolve_thinking,
)
from ..core.references import generic_rejection_code


class ProviderAdapter(ABC):
    """Base class for image provider adapters.

    Attributes:
        config: Frozen node configuration the adapter must honour.
        context: AstrBot plugin context, or None. Only
            :class:`~imago_fusion.providers.native.NativeAdapter` uses it (to call
            an AstrBot provider); HTTP adapters ignore it.
    """

    # 适配器自己管理、永远不允许被调用级 ``extra_params`` 覆盖的键。具体子类用
    # ``_dedicated`` 再补 ``size``/``quality`` 等专用槽（见各自模块）。
    _base_reserved = frozenset({
        "model", "prompt", "n", "count", "references",
        "image", "images", "mask", "input_image", "input_images",
    })

    def __init__(self, config: ProviderConfig, *, context: Any = None) -> None:
        self.config = config
        self.context = context

    @abstractmethod
    async def generate(self, session: Any, request: GenerationRequest, api_key: str) -> list[ImageResult]: ...

    # -------------------------------------------------------------- 调用级参数
    def request_params(
        self,
        request: GenerationRequest,
        *,
        reserved: Iterable[str] = (),
        drop_empty: bool = True,
    ) -> dict[str, Any]:
        """整理本次调用级 ``extra_params``（节点级参数已在 v1.4.3 整体退役）。

        Args:
            request: 本次生成请求。
            reserved: 本协议自己的专用槽（``size``/``quality`` 等）：既走专用字段，
                就不能再从通用参数字典里出现第二次。
            drop_empty: 是否丢弃 ``""``/``None``（"留空不发"）。
        """
        return request_params(
            request.extra_params,
            reserved=self._base_reserved | frozenset(reserved),
            drop_empty=drop_empty,
        )

    def effective_size(self, request: GenerationRequest) -> str:
        """尺寸优先级：调用级 ``request.size`` → 节点 ``default_size``。"""
        return (request.size or self.config.default_size).strip()

    # ------------------------------------------------------------------ 思考控制
    def thinking_decision(self, request: GenerationRequest | None = None) -> ThinkingDecision:
        """优先使用本次计划的语义档位；保留键 thinking 绝不进入通用请求体。"""
        extra = request.extra_params if request else {}
        decision = resolve_thinking(
            self.config.api_type, self.config.model, (extra or {}).get("thinking", self.config.thinking),
        )
        for line in decision.debug:
            self._debug(line)
        if "gemini_thinking_cannot_disable" in decision.warnings:
            self._warn(
                "思考控制 忽略 api_type=%s value=off reason=cannot_disable"
                "（该图像模型的思考不可关闭）",
                self.config.api_type,
            )
        return decision

    @staticmethod
    def data_url(image: ImageInput) -> str:
        """把参考图编成 ``data:<mime>;base64,<...>``（JSON 协议用）。"""
        encoded = base64.b64encode(image.data).decode("ascii")
        return f"data:{image.mime_type};base64,{encoded}"

    # ------------------------------------------------------------------ 日志
    def _warn(self, message: str, *args: Any) -> None:
        """写 WARNING（懒导入 logger：纯逻辑测试环境也能导入本模块）。

        日志是旁路：宿主 logger 取不到（缺 AstrBot、宿主 API 变更、同进程里
        别的测试把 ``astrbot*`` 从 ``sys.modules`` 删掉后再导入失败）都只应
        让这条日志消失，**不能**把一次已经发出/即将发出的请求带崩。
        """
        try:
            from astrbot.api import logger
        except Exception:  # noqa: BLE001 - 任何导入期异常都不得影响请求
            return
        logger.warning("[ImagoFusion] " + message, *args)

    def _debug(self, message: str, *args: Any) -> None:
        """写 DEBUG（经插件运行时钩子，尊重面板里的日志级别）。"""
        from ..core import runtime

        runtime.debug_log(message, *args)

    # 上游常见"泛型"错误类别：它们只说明错误分层，不构成图片被拒的业务证据。
    _GENERIC_BODY_CODES = frozenset({
        "invalid_request_error", "api_error", "error", "internal_error",
        "rate_limit_error", "authentication_error", "permission_error",
    })

    @staticmethod
    def _body_fields(payload: Any) -> dict[str, str]:
        """从响应体提取上游业务字段（code / finish_reason / block_reason）。

        兼容 ``{"error": {...}}`` 与顶层字段两种形态；``type`` 只在没有 ``code``
        且不是泛型类别时才当作 code（BF-05：保留真实业务码，不吞成 provider_error）。
        """
        if not isinstance(payload, dict):
            return {}
        merged = dict(payload)
        error = payload.get("error")
        if isinstance(error, dict):
            merged.update(error)
        code = str(merged.get("code", "") or "").strip()
        if generic_rejection_code(code):
            for field in ("error_code", "type"):
                candidate = str(merged.get(field) or "").strip()
                if not generic_rejection_code(candidate) and candidate.lower() not in ProviderAdapter._GENERIC_BODY_CODES:
                    code = candidate
                    break
        feedback = merged.get("promptFeedback") or merged.get("prompt_feedback")
        if isinstance(feedback, dict):
            merged.update(feedback)
        # Some SDKs wrap the original choices/candidates one level deeper.
        output = merged.get("output")
        rows = (output.get("choices") if isinstance(output, dict) else None) or merged.get("choices") or merged.get("candidates")
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                message = row.get("message")
                if isinstance(message, dict) and message.get("refusal"):
                    merged["block_reason"] = "refusal"
                reason = row.get("finish_reason") or row.get("finishReason")
                if reason and str(reason).lower() not in ("stop", "length", "other"):
                    merged["finish_reason"] = reason
        return {
            "code": code,
            "finish_reason": str(merged.get("finish_reason") or merged.get("finishReason") or "").strip(),
            "block_reason": str(merged.get("block_reason") or merged.get("blockReason") or "").strip(),
        }

    @staticmethod
    def parse_common(payload: Any, *, status: int | None = None) -> list[ImageResult]:
        results: list[ImageResult] = []
        candidates = payload.get("data", []) if isinstance(payload, dict) else []
        if isinstance(candidates, dict):
            candidates = [candidates]
        for item in candidates:
            if not isinstance(item, dict):
                continue
            url = item.get("url") or item.get("image_url")
            encoded = item.get("b64_json") or item.get("base64")
            if isinstance(url, str) and url:
                results.append(ImageResult(url=url))
            elif isinstance(encoded, str) and encoded:
                try:
                    data = base64.b64decode(encoded, validate=True)
                except ValueError:
                    continue
                # base64 结果没有 MIME 声明：按文件魔数判定，否则 JPEG/WEBP 字节会被
                # 当成 image/png 落成 .png（materialize_result 按 mime_type 决定扩展名），
                # 部分平台按扩展名处理时会拒绝或显示异常。识别失败才回落 image/png。
                results.append(
                    ImageResult(
                        data=data,
                        mime_type=detect_image_mime(data) or "image/png",
                    )
                )
        if not results:
            fields = ProviderAdapter._body_fields(payload)
            if fields.get("code") or fields.get("finish_reason") or fields.get("block_reason"):
                # HTTP 200 但响应体带业务拒绝字段：抛结构化 NoOutputError，
                # 让分类器按字段语义判 safety/text_rejected/unknown（BF-05）。
                raise NoOutputError(
                    "响应中没有可识别的图片",
                    code=fields.get("code", ""),
                    finish_reason=fields.get("finish_reason", ""),
                    block_reason=fields.get("block_reason", ""),
                    status=status,
                    source="body",
                )
            raise NoOutputError("响应中没有可识别的图片")
        return results

    @staticmethod
    def _error_detail(payload: Any) -> str:
        """从错误响应体提取可诊断摘要。

        兼容三种常见形态：顶层字段（百炼 code/message）、OpenAI/Gemini 的嵌套
        ``error`` 对象（message/type/code）、``error`` 为纯字符串的中转站。
        全部经 redact_debug 脱敏并截断，避免把完整响应体打进日志。
        """
        from ..core.security import redact_debug

        if not isinstance(payload, dict):
            return ""
        error = payload.get("error")
        if isinstance(error, dict):
            merged = dict(payload)
            merged.update(error)
            payload = merged
        elif isinstance(error, str) and error.strip():
            return f"message={redact_debug(error)}"
        parts = []
        for key, label in (
            ("code", "code"),
            ("message", "message"),
            ("msg", "message"),
            ("detail", "message"),
            ("type", "type"),
            ("err", "message"),
        ):
            value = payload.get(key)
            if value is not None and str(value).strip():
                parts.append(f"{label}={redact_debug(str(value))[:160]}")
        return " ".join(parts)

    @staticmethod
    async def response_json(response: Any) -> Any:
        if response.status >= 400:
            from ..core.errors import ProviderError
            from ..core.security import redact_debug
            detail = ""
            try:
                payload = await response.json(content_type=None)
                detail = ProviderAdapter._error_detail(payload)
            except TimeoutError as exc:
                raise ProviderError(f"HTTP {response.status}", status=response.status) from exc
            except Exception:
                payload = None
            if not detail:
                # 非 JSON 或未知结构：截断原始文本兜底，保证日志仍可诊断。
                try:
                    raw = await response.text()
                except TimeoutError as exc:
                    raise ProviderError(f"HTTP {response.status}", status=response.status) from exc
                except Exception:
                    raw = ""
                if raw and str(raw).strip():
                    detail = "body=" + redact_debug(str(raw).strip())[:160]
            fields = ProviderAdapter._body_fields(payload)
            # 只在 HTTP 失败路径读 param；不改变共享的 HTTP 200 / Native 业务字段契约。
            obj = payload if isinstance(payload, dict) else {}
            error = obj.get("error")
            param = (error.get("param") if isinstance(error, dict) else None) or obj.get("param")
            raise ProviderError(
                f"HTTP {response.status}{' ' + detail if detail else ''}",
                status=response.status,
                param=param if isinstance(param, str) and len(param) <= 64 else "",
                code=fields.get("code", ""),
                finish_reason=fields.get("finish_reason", ""),
                block_reason=fields.get("block_reason", ""),
                source="body" if any(fields.values()) else "",
            )
        try:
            payload = await response.json(content_type=None)
        except TimeoutError:
            raise
        except Exception as exc:
            raise UnsupportedResponse("上游返回的不是有效 JSON") from exc
        if isinstance(payload, dict) and payload.get("error") and not any(
            payload.get(name) for name in ("data", "output", "choices", "candidates", "images")
        ):
            # HTTP 200 error envelopes are completed requests, not transport errors.
            raise NoOutputError("上游返回业务拒绝", status=200, source="body",
                                **ProviderAdapter._body_fields(payload))
        return payload
