"""从 AstrBot 的生效配置、会话覆盖和对话记录解析 Fusion 人格来源。"""

from __future__ import annotations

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
    """读取 Personality 字典或 Persona 记录，保留原始 prompt 空白。"""
    if isinstance(persona, Mapping):
        return str(persona.get("prompt") or persona.get("system_prompt") or "")
    return str(getattr(persona, "prompt", "") or getattr(persona, "system_prompt", "") or "")


def runner_persona_id(config: Any) -> str:
    """只取 UMO 生效配置的显式人格 ID；缺项不能冒充 runner 来源。"""
    agent = config.get("agent") if isinstance(config, Mapping) else None
    if not isinstance(agent, Mapping):
        return ""
    runner = agent.get("config")
    if agent.get("runtime") == "astrbot" and isinstance(runner, Mapping):
        runner = runner.get("persona")
    return str(runner.get("persona_id") or "").strip() if isinstance(runner, Mapping) else ""


async def _session_overrides(manager: Any, umo: str) -> Mapping | Set | None:
    """与宿主使用同一消息快照；None 表示无法确认，不等于没设置。"""
    from astrbot.core.config.runtime import current_message_config
    from astrbot.core.session_overrides import get_overrides

    try:
        scope = current_message_config.get()
        if (
            scope is not None
            and scope.active
            and scope.umo == str(umo)
            and scope.context.plugin_manager.context.astrbot_config_mgr is manager.acm
        ):
            if isinstance(scope.override_paths, Set):
                return scope.override_paths
            raise TypeError("invalid override paths")
        overrides = await get_overrides(str(umo))
        if isinstance(overrides, Mapping):
            return overrides
        raise TypeError("invalid override mapping")
    except Exception as exc:
        logger.debug("[ImagoFusion] 会话 Persona override 不可确认，保留宿主结果 type=%s", type(exc).__name__)
        return None


async def resolve_persona(
    manager: Any,
    *,
    umo: str,
    platform_name: str,
    conversation_persona_id: str | None = None,
    runner_persona_id: str | None = None,
) -> PersonaResolution:
    """宿主只解析生效配置；仅在确认没有会话强制时补对话级选择。"""
    resolver = getattr(manager, "resolve_selected_persona", None)
    if not callable(resolver):
        raise ValueError("当前 AstrBot 不支持 Persona 正式解析")
    persona_id, persona, webchat = await resolver(umo=umo, platform_name=platform_name)
    winner = str(persona_id or "")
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
        matched = persona if winner == conversation_persona_id else None
        if matched is None:
            matched = manager.get_persona_v3_by_id(conversation_persona_id)
        if matched is not None:
            return PersonaResolution(conversation_persona_id, matched, PERSONA_SOURCE_CONVERSATION)
        logger.debug("[ImagoFusion] 对话 Persona 已不可用，保留宿主配置结果")

    runner = str(runner_persona_id or "").strip()
    if webchat is True:
        source = PERSONA_SOURCE_IMPLICIT
    elif runner:
        source = PERSONA_SOURCE_RUNNER if not winner or runner == winner else PERSONA_SOURCE_UNKNOWN
    elif not winner or winner == _SYSTEM_DEFAULT_PERSONA_ID:
        source = PERSONA_SOURCE_IMPLICIT
    else:
        source = PERSONA_SOURCE_UNKNOWN
    return PersonaResolution(winner, persona, source)
