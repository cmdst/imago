"""保留 Fusion 来源判定的 AstrBot 跨版本人格解析。"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Mapping, Set
from dataclasses import dataclass, field
from typing import Any

from .diagnostics import (
    PERSONA_SOURCE_CONVERSATION,
    PERSONA_SOURCE_IMPLICIT,
    PERSONA_SOURCE_RUNNER,
    PERSONA_SOURCE_UMO,
    PERSONA_SOURCE_UNKNOWN,
)

# AstrBot 的应用 logger；纯逻辑场景不需要为获取 logger 导入宿主。
logger = logging.getLogger("astrbot")
SESSION_OVERRIDE_KEY = "agent.config.persona.persona_id"
_OTHER_RUNNER_OVERRIDE_KEY = "agent.config.persona_id"
_DISABLED_PERSONA_ID = "[%None]"
_SYSTEM_DEFAULT_PERSONA_ID = "default"


@dataclass(frozen=True, slots=True)
class PersonaResolution:
    persona_id: str
    persona: Any = field(repr=False)
    source: str


def persona_prompt(persona: Any) -> str:
    """兼容 v3 字典和旧 Persona 对象，不替调用者修改 prompt 空白。"""
    if isinstance(persona, Mapping):
        return str(persona.get("prompt") or persona.get("system_prompt") or "")
    return str(getattr(persona, "prompt", "") or getattr(persona, "system_prompt", "") or "")


def runner_persona_id(config: Any) -> str:
    """读 UMO 配置内的新旧 runner 形状；缺配置时不臆造来源。"""
    if not isinstance(config, Mapping):
        return ""
    agent = config.get("agent")
    if isinstance(agent, Mapping):
        runtime, runner = agent.get("runtime"), agent.get("config")
        local = runtime == "astrbot"
    else:
        agent = config.get("agent_runner")
        if not isinstance(agent, Mapping):
            return ""
        runner = agent.get("config")
        if not isinstance(runner, Mapping):
            runner = agent  # 早期 Fusion 支持的平铺配置。
        local = agent.get("runner_type") == "local"
    if local and isinstance(runner, Mapping):
        runner = runner.get("persona")
    return str(runner.get("persona_id") or "").strip() if isinstance(runner, Mapping) else ""


def persona_source(
    *, forced_persona_id=None, conversation_persona_id=None, runner_persona_id=None,
    persona_id="", webchat_default=False,
) -> str:
    """复用 Fusion 封闭来源域；高优先级信号与胜出 ID 不符时不猜。"""
    if webchat_default is True:
        return PERSONA_SOURCE_IMPLICIT
    winner = str(persona_id or "")
    for candidate, source in (
        (forced_persona_id, PERSONA_SOURCE_UMO),
        (conversation_persona_id, PERSONA_SOURCE_CONVERSATION),
        (runner_persona_id, PERSONA_SOURCE_RUNNER),
    ):
        candidate = str(candidate or "").strip()
        if candidate:
            return source if not winner or winner == candidate else PERSONA_SOURCE_UNKNOWN
    if not winner or winner == _SYSTEM_DEFAULT_PERSONA_ID:
        return PERSONA_SOURCE_IMPLICIT
    return PERSONA_SOURCE_UNKNOWN


def _legacy_signature(resolver: Any) -> tuple[bool, bool]:
    """返回 (旧签名, 收 provider_settings)；支持既有仅声明 **kwargs 的替身。"""
    try:
        params = inspect.signature(resolver).parameters
    except (TypeError, ValueError) as exc:
        logger.debug("[ImagoFusion] 获取 Persona 解析签名失败，使用旧版参数 type=%s", type(exc).__name__)
        return True, True
    kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    # 明确声明了两个新版参数但没声明 conversation 的宽容包装仍走新版。
    legacy = "conversation_persona_id" in params or (kwargs and not {"umo", "platform_name"} <= params.keys())
    return legacy, "provider_settings" in params or kwargs


async def _session_overrides(manager: Any, umo: str) -> Mapping | Set | None:
    """按 4.30.3 读取同一消息的 override 证据；None 表示无法确认，不等于没设置。"""
    acm = getattr(manager, "acm", None)
    try:
        try:
            from astrbot.core.config.runtime import current_message_config
        except ImportError:
            scope = None
        else:
            scope = current_message_config.get()
        context = getattr(getattr(getattr(scope, "context", None), "plugin_manager", None), "context", None)
        if (
            acm is not None and getattr(scope, "active", False) and scope.umo == str(umo)
            and getattr(context, "astrbot_config_mgr", None) is acm
        ):
            if isinstance(scope.override_paths, Set):
                return scope.override_paths
            raise TypeError("invalid override paths")
        # 兼容上游插件 mock/包装；官方 v4.30.3 使用模块函数而非 ACM 方法。
        getter = getattr(acm, "get_overrides", None)
        if not callable(getter):
            from astrbot.core.session_overrides import get_overrides as getter
        overrides = getter(str(umo))
        if inspect.isawaitable(overrides):
            overrides = await overrides
        if isinstance(overrides, Mapping):
            return overrides
        raise TypeError("invalid override mapping")
    except Exception as exc:
        logger.debug("[ImagoFusion] 会话 Persona override 不可确认，保留宿主结果 type=%s", type(exc).__name__)
        return None


def _lookup_persona(manager: Any, persona_id: str) -> Any | None:
    for item in getattr(manager, "personas_v3", ()) or ():
        if isinstance(item, Mapping):
            name = item.get("name") or item.get("persona_id") or item.get("id")
        else:
            name = getattr(item, "name", None) or getattr(item, "persona_id", None) or getattr(item, "id", None)
        if name == persona_id:
            return item
    return None


async def resolve_persona(
    manager: Any,
    *,
    umo: str,
    platform_name: str,
    conversation_persona_id: str | None = None,
    provider_settings: dict | None = None,
    runner_persona_id: str | None = None,
) -> PersonaResolution:
    """按签名调用宿主一次，调用体内的 TypeError 不重试、不误判为另一版。"""
    resolver = getattr(manager, "resolve_selected_persona", None)
    if not callable(resolver):
        raise ValueError("当前 AstrBot 不支持 Persona 正式解析")
    legacy, uses_provider_settings = _legacy_signature(resolver)
    kwargs = {"umo": umo, "platform_name": platform_name}
    if legacy:
        kwargs["conversation_persona_id"] = conversation_persona_id
        if uses_provider_settings:
            kwargs["provider_settings"] = provider_settings if provider_settings is not None else {}
    result = resolver(**kwargs)
    if inspect.isawaitable(result):
        result = await result
    persona_id, persona = result[:2]
    winner = str(persona_id or "")
    if legacy:
        forced, webchat = result[2:]
        source = persona_source(
            forced_persona_id=forced, conversation_persona_id=conversation_persona_id,
            runner_persona_id=runner_persona_id, persona_id=winner, webchat_default=webchat,
        )
        return PersonaResolution(winner, persona, source)

    # 4.30.3 宿主 resolver 只处理生效配置；为 Fusion 补旧对话级选择，但不能覆盖
    # 会话强制，也不能因恰好同 ID 就把配置结果猜成对话来源。
    webchat = result[2]
    overrides = await _session_overrides(manager, umo)
    if overrides is None:
        source = PERSONA_SOURCE_IMPLICIT if webchat is True else PERSONA_SOURCE_UNKNOWN
        return PersonaResolution(winner, persona, source)
    override_keys = tuple(key for key in (SESSION_OVERRIDE_KEY, _OTHER_RUNNER_OVERRIDE_KEY) if key in overrides)
    if override_keys:
        matches = not isinstance(overrides, Mapping) or any(overrides[key] == winner for key in override_keys)
        source = PERSONA_SOURCE_UMO if winner and matches else PERSONA_SOURCE_UNKNOWN
        if webchat is True:
            source = PERSONA_SOURCE_IMPLICIT
        return PersonaResolution(winner, persona, source)

    if conversation_persona_id == _DISABLED_PERSONA_ID:
        return PersonaResolution(_DISABLED_PERSONA_ID, None, PERSONA_SOURCE_CONVERSATION)
    if conversation_persona_id:
        matched = persona if winner == conversation_persona_id and persona is not None else _lookup_persona(manager, conversation_persona_id)
        if matched is not None:
            return PersonaResolution(conversation_persona_id, matched, PERSONA_SOURCE_CONVERSATION)
        logger.debug("[ImagoFusion] 对话 Persona 已不可用，保留宿主配置结果")
    source = persona_source(runner_persona_id=runner_persona_id, persona_id=winner, webchat_default=webchat)
    return PersonaResolution(winner, persona, source)
