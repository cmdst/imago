from __future__ import annotations

import base64
import binascii
import math
import re
from urllib.parse import quote, parse_qsl, urlencode, urlsplit, urlunsplit

from .base import ProviderAdapter
from ..core.errors import NoOutputError, UnsupportedResponse
from ..core.models import GenerationRequest, ImageResult

# ``default_size`` 的两种合法写法：像素尺寸（``1024x1024`` / ``1024*1024``）与
# 比例串（``3:4``）。其余值（``auto`` / 空串 / 乱码）一律不产生 aspectRatio。
_PIXELS = re.compile(r"^(\d+)\s*[x*]\s*(\d+)$", re.IGNORECASE)
_RATIO = re.compile(r"^\d+(?:\.\d+)?:\d+(?:\.\d+)?$")


def _aspect_ratio(size: str) -> str:
    """把节点 ``size`` 归一成 Gemini 的 ``aspectRatio``；无法识别返回空串。

    v1.2.2 的 Gemini 请求体里**完全没有**尺寸（``generationConfig`` 只有
    ``responseModalities``），节点上填的 ``default_size`` 对 Gemini 静默无效
    （用户以为是 3:4，出来是 1:1）。这里把尺寸约分成比例写进
    ``generationConfig.imageConfig.aspectRatio``（吸收上游 imago v1.3.0 的 F2，
    轨迹见其 diff；不引入 ``custom_params``）。

    Args:
        size: 请求里的 ``size`` 或节点的 ``default_size``。

    Returns:
        比例串（``1:1`` / ``3:4`` / ``16:9``）；空串、``auto``、无法识别的写法返回
        ``""``（调用方据此**不写** ``imageConfig``，保持请求体与 v1.2.2 一致）。
    """
    text = str(size or "").strip()
    if not text:
        return ""
    if _RATIO.match(text):
        return text
    match = _PIXELS.match(text)
    if not match:
        return ""
    width, height = int(match.group(1)), int(match.group(2))
    if width <= 0 or height <= 0:
        return ""
    divisor = math.gcd(width, height)
    return f"{width // divisor}:{height // divisor}"


def _file_uri_with_key(uri: str, api_key: str, api_host: str) -> str:
    """Files API 下载 URI 需要携带 API key；**只在同一服务商的地址上**补。

    中转常把结果图放到自己的对象存储（另一个域名）。把 key 拼到第三方 URL 上
    等于把密钥交给对方日志，因此只对与节点 ``base_url`` **同域**的 URI 补 key，
    其余原样返回（吸收上游 imago v1.3.0 的 F1 修复；同域判据由本参数承载）。

    Args:
        uri: Provider 返回的 fileUri，通常是 Files API 的下载地址。
        api_key: 调用本节点所用的 API key。
        api_host: 节点 ``base_url`` 的 netloc（``urlsplit(base_url).netloc``）。
            **不给默认值**：漏传即「静默不补 key」，静默补错域更糟，所以强制显式。

    既有融合版处理（见 DESIGN §4 B1，三处边界错误都在这里兜住）：

    - 旧判据是子串 ``"key=" in uri``，``?monkey=1`` 这类参数会被误判成“已带 key”
      而不补 key，下载直接 401 —— 现在按**参数名**判 ``key`` / ``apiKey``；
    - 旧实现用 ``"?" in uri`` 决定分隔符并直接拼接，URL 带 fragment 时 key 会落进
      fragment（``...?alt=media#frag&key=...``），永远不作为查询参数发出 —— 现在
      由 ``urlunsplit`` 把 fragment 放回最后；
    - ``?key``（无 ``=``）与别名 ``apiKey`` 未被识别，会拼出重复的 key 参数 ——
      现在 ``parse_qsl(keep_blank_values=True)`` 能认出无值参数。

    Returns:
        带 ``key`` 查询参数的 URI；非 HTTP(S) 引用、跨域、``api_key`` 为空或已带
        key 时**原样返回**。
    """
    text = str(uri or "")
    # 只处理 HTTP(S) 引用：``base64://`` 等其他形态不能被追加查询参数。
    if not text or not api_key or not text.startswith(("http://", "https://")):
        return text
    parts = urlsplit(text)
    # 同域判据（netloc 大小写不敏感）：跨域一律不补，避免把 key 交给第三方存储。
    host = str(api_host or "").strip().lower()
    if not host or parts.netloc.lower() != host:
        return text
    query = parse_qsl(parts.query, keep_blank_values=True)
    if any(name.lower() in {"key", "apikey"} for name, _ in query):
        return text
    query.append(("key", api_key))
    return urlunsplit((
        parts.scheme,
        parts.netloc,
        parts.path,
        urlencode(query, quote_via=quote),
        parts.fragment,
    ))


class GeminiAdapter(ProviderAdapter):
    """Gemini ``generateContent`` 图像生成。

    ``size`` 折算 ``imageConfig.aspectRatio``；调用级 ``image_size`` 写
    ``imageConfig.imageSize``（分辨率档，不是质量）；``thinking`` 仅在
    ``core.params.GEMINI_THINKING_CAPS`` 显式声明的模型上发送 ``thinkingLevel``。
    节点级参数已于 v1.4.3 退役，请求体只合并调用级 ``extra_params``。
    """

    _dedicated = frozenset({"size", "image_size"})

    async def generate(self, session, request: GenerationRequest, api_key: str) -> list[ImageResult]:
        parts = [{"text": request.prompt}]
        parts.extend(
            {"inlineData": {"mimeType": image.mime_type, "data": base64.b64encode(image.data).decode()}}
            for image in request.references
        )
        params = self.request_params(request, reserved=self._dedicated)
        # image_size 有专属容器（imageConfig.imageSize）：节点级参数退役后，它只剩
        # 调用级入口；因为属于专用槽（``_dedicated``），必须直接从 ``extra_params``
        # 读取，不能指望它留在通用参数里。
        image_size = str((request.extra_params or {}).get("image_size", "") or "").strip().upper()
        # BF-08：Gemini 没有 quality 容器，但冻结契约要求"显式质量例外传递"——
        # 不映射成 image_size/thinking，原样放进 generationConfig（厂商可拒绝），
        # 并提示该模型未声明支持，绝不宣称已支持。
        for key in params:
            if key == "quality":
                self._warn(
                    "参数 透传 api_type=gemini_official key=quality reason=unknown_for_type"
                    "（该模型未声明支持 quality，供应商可能拒绝）",
                )
        generation_config: dict = {"responseModalities": ["TEXT", "IMAGE"]}
        # 尺寸真正生效（F2）：取值口径 = 调用级 → 节点默认（节点级参数已退役）；
        # 识别不出比例时不写 imageConfig，保持 v1.2.2 的请求体不变。
        ratio = _aspect_ratio(request.size or self.config.default_size)
        image_config: dict = {}
        if ratio:
            image_config["aspectRatio"] = ratio
        if image_size and image_size in {"512", "1K", "2K", "4K"}:
            image_config["imageSize"] = image_size
        for key, value in params.items():
            generation_config.setdefault(key, value)
        if image_config:
            generation_config["imageConfig"] = image_config
        decision = self.thinking_decision()
        if decision.applied and decision.carrier == "thinking_level":
            generation_config["thinkingConfig"] = {"thinkingLevel": decision.value}
        body = {"contents": [{"role": "user", "parts": parts}], "generationConfig": generation_config}
        base = self.config.base_url.rstrip("/")
        # 结果图的 fileUri 只在与节点同域时补 key（跨域＝中转/第三方存储，不泄密钥）。
        api_host = urlsplit(self.config.base_url).netloc
        url = f"{base}/models/{quote(self.config.model, safe='')}:generateContent?key={quote(api_key, safe='')}"
        async with session.post(url, json=body) as response:
            payload = await self.response_json(response)
        if not isinstance(payload, dict):
            raise UnsupportedResponse("Gemini 上游响应格式无效")
        results = []
        candidates = payload.get("candidates", [])
        if not isinstance(candidates, list):
            raise UnsupportedResponse("Gemini candidates 格式无效")
        finish_reason = ""
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            if not finish_reason:
                finish_reason = str(candidate.get("finishReason") or "")
            content = candidate.get("content", {})
            parts = content.get("parts", []) if isinstance(content, dict) else []
            for part in parts if isinstance(parts, list) else []:
                if not isinstance(part, dict):
                    continue
                inline = part.get("inlineData") or part.get("inline_data")
                if isinstance(inline, dict) and inline.get("data"):
                    try:
                        data = base64.b64decode(inline["data"], validate=True)
                    except (ValueError, binascii.Error, TypeError):
                        continue
                    results.append(ImageResult(
                        data=data,
                        mime_type=inline.get("mimeType", inline.get("mime_type", "image/png")),
                    ))
                else:
                    file_data = part.get("fileData", {})
                    if isinstance(file_data, dict) and file_data.get("fileUri"):
                        # Files API 下载需带 key；同域补上，避免结果落盘下载 401。
                        results.append(ImageResult(
                            url=_file_uri_with_key(str(file_data["fileUri"]), api_key, api_host),
                        ))
        if not results:
            block_reason = ""
            feedback = payload.get("promptFeedback")
            if isinstance(feedback, dict):
                block_reason = str(feedback.get("blockReason") or "")
            if block_reason:
                raise NoOutputError(
                    "Gemini 因内容安全策略拒绝了本次请求",
                    code=block_reason.lower(),
                    block_reason=block_reason,
                    finish_reason=finish_reason,
                    status=200,
                    source="body",
                )
            if finish_reason:
                # 带 finishReason 但无 promptFeedback 的分支同样是上游业务拒绝，
                # 必须保留已知状态与来源（R2-04）。
                raise NoOutputError(
                    "Gemini 响应中没有图片",
                    finish_reason=finish_reason,
                    status=200,
                    source="body",
                )
            raise NoOutputError("Gemini 响应中没有图片")
        return results
