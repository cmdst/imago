from __future__ import annotations

import re
from decimal import Decimal
from urllib.parse import urljoin

from .base import ProviderAdapter
from ..core.errors import InvalidImageSize
from ..core.models import GenerationRequest, ImageInput, ProviderConfig
from ..core.params import format_param


def openai_image_size(request: GenerationRequest, config: ProviderConfig) -> str:
    """按本次模型选择唯一的 size；不改原请求，后备节点仍按自身协议解释。"""
    value = (str(request.size or "").strip() or str(request.aspect_ratio or "").strip()
             or str(config.default_size or "").strip()).lower()
    if value in ("", "auto"):
        return value
    if len(value) > 64:
        raise InvalidImageSize()
    pixels = re.fullmatch(r"([1-9][0-9]{0,5})\s*[x*×]\s*([1-9][0-9]{0,5})", value)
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


class OpenAIImageAdapter(ProviderAdapter):
    """OpenAI ``images`` 协议（generations JSON / edits multipart）。

    节点级参数在 v1.4.3 退役：请求体只合并**调用级** ``extra_params``（LLM 工具
    显式给出的 ``--key value``），并过滤保留键；``thinking`` 独立映射到
    ``complexity``（OpenAI 的"规划算力"，与渲染质量无关），若调用级参数里也写了
    同名/近义键，以 ``thinking`` 为准并 WARN。
    """

    # 两个调用级入口只生成一个 size；不让通用参数重新注入冲突的画幅。
    _dedicated = frozenset({"size", "aspect_ratio", "aspectRatio", "aspect-ratio"})
    _thinking_conflicts = ("complexity", "reasoning_effort", "thinking_level")

    def _body_params(self, request: GenerationRequest) -> dict[str, object]:
        """整理调用级参数并叠加思考控制，返回要写进请求体的键值表。"""
        params = self.request_params(request, reserved=self._dedicated)
        decision = self.thinking_decision()
        if decision.applied:
            for key in self._thinking_conflicts:
                if key in params:
                    params.pop(key)
                    self._warn(
                        "thinking 覆盖调用级参数中的 %s（节点 %s）",
                        key, self.config.id,
                    )
            params[decision.carrier] = decision.value
        return params

    async def generate(self, session, request: GenerationRequest, api_key: str) -> list:
        headers = {"Authorization": f"Bearer {api_key}"}
        model = self.config.model
        size = openai_image_size(request, self.config)
        params = self._body_params(request)
        if not request.references:
            url = urljoin(self.config.base_url.rstrip("/") + "/", "images/generations")
            payload: dict[str, object] = {
                "model": model,
                "prompt": request.prompt,
                "n": request.count,
                **params,
            }
            if size:  # 留空/未指定：不发送该字段，交给上游
                payload["size"] = size
            async with session.post(
                url,
                headers={**headers, "Content-Type": "application/json"},
                json=payload,
            ) as response:
                return self.parse_common(await self.response_json(response), status=200)
        return await self._edit_multipart(
            session, request, api_key, urljoin(self.config.base_url.rstrip("/") + "/", "images/edits"),
            extra_fields=params, size=size,
        )

    async def _edit_multipart(
        self,
        session,
        request: GenerationRequest,
        api_key: str,
        url: str,
        *,
        extra_fields: dict[str, object] | None = None,
        size: str = "",
        image_field: str = "image[]",
    ) -> list:
        """以 multipart 提交参考图编辑（OpenAI 默认 ``image[]``；xAI 兼容中转用 ``image``）。"""
        form = __import__("aiohttp").FormData()
        form.add_field("model", self.config.model)
        form.add_field("prompt", request.prompt)
        form.add_field("n", str(request.count))
        if size:
            form.add_field("size", size)
        for key, value in (extra_fields or {}).items():
            form.add_field(key, format_param(value))
        for index, image in enumerate(request.references):
            form.add_field(
                image_field,
                image.data,
                filename=image.filename or f"reference-{index}",
                content_type=image.mime_type,
            )
        headers = {"Authorization": f"Bearer {api_key}"}
        async with session.post(url, headers=headers, data=form) as response:
            return self.parse_common(await self.response_json(response), status=200)

    def reference_url(self, image: ImageInput) -> str:
        """参考图的 JSON 形态：base64 data URL（OpenAI 与 xAI 都接受）。"""
        return self.data_url(image)
