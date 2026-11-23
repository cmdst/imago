"""v1.4.3 节点协议默认值与交接目录。

这里只描述「协议 → 显示名 / 默认地址 / 必填项」的静态契约，不读取配置、
不发请求，也不替用户补写地址。运行时仍以 ``core.config.load_config`` 为准：
节点显式填写的 ``base_url`` / ``api_keys`` 永远优先，迁移器也绝不因为这里
有默认值就往旧配置里添加地址。

``astrbot_native`` 是唯一不需要 URL/Key 的协议，但必须有 AstrBot Provider id。
"""

from __future__ import annotations

from dataclasses import dataclass

from .params import API_TYPE_ORDER


@dataclass(frozen=True, slots=True)
class ProviderTypeDefaults:
    """一种接口协议的静态交接信息。"""

    api_type: str
    label: str
    default_base_url: str
    requires_base_url: bool
    requires_api_keys: bool
    requires_provider_id: bool = False


PROVIDER_TYPE_DEFAULTS: tuple[ProviderTypeDefaults, ...] = (
    ProviderTypeDefaults(
        "openai_image",
        "OpenAI 图像接口",
        "https://api.openai.com/v1",
        requires_base_url=True,
        requires_api_keys=True,
    ),
    ProviderTypeDefaults(
        "openai_chat",
        "OpenAI 对话接口",
        "https://api.openai.com/v1",
        requires_base_url=True,
        requires_api_keys=True,
    ),
    ProviderTypeDefaults(
        "gemini_official",
        "Gemini 官方接口",
        "https://generativelanguage.googleapis.com/v1beta",
        requires_base_url=True,
        requires_api_keys=True,
    ),
    ProviderTypeDefaults(
        "dashscope_multimodal",
        "百炼多模态接口",
        "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
        requires_base_url=True,
        requires_api_keys=True,
    ),
    ProviderTypeDefaults(
        "custom_endpoint",
        "自定义 JSON 接口",
        "",
        requires_base_url=True,
        requires_api_keys=True,
    ),
    ProviderTypeDefaults(
        "astrbot_native",
        "AstrBot 原生服务",
        "",
        requires_base_url=False,
        requires_api_keys=False,
        requires_provider_id=True,
    ),
    ProviderTypeDefaults(
        "xai_image",
        "xAI 图像接口",
        "https://api.x.ai/v1",
        requires_base_url=True,
        requires_api_keys=True,
    ),
)

PROVIDER_DEFAULTS_BY_TYPE: dict[str, ProviderTypeDefaults] = {
    item.api_type: item for item in PROVIDER_TYPE_DEFAULTS
}


def provider_type_defaults(api_type: str) -> ProviderTypeDefaults | None:
    """按协议取默认值；未知协议返回 ``None``（由配置校验拒绝）。"""
    return PROVIDER_DEFAULTS_BY_TYPE.get(api_type)


def provider_type_order() -> tuple[str, ...]:
    """七种协议的稳定顺序，直接复用 ``core.params.API_TYPE_ORDER``。"""
    return API_TYPE_ORDER


def provider_labels() -> dict[str, str]:
    """协议 → 面板显示名；Schema 与 WebUI 共用这份文案。"""
    return {item.api_type: item.label for item in PROVIDER_TYPE_DEFAULTS}
