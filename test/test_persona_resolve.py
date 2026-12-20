"""离线验证 AstrBot 4.30.3 / 4.30.4 的人格签名、会话覆盖与对话补偿。"""

import sys
import unittest
from contextvars import ContextVar
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from imago_fusion.core import persona_resolve as compat


UMO = "test:FriendMessage:1"
CONFIG = {"default": {"name": "default", "prompt": "默认"}, "runner": {"name": "runner", "prompt": "运行器"}}
CONVERSATION = SimpleNamespace(persona_id="conversation", system_prompt="  对话  ")


class ModernHost:
    def __init__(self, winner="default", *, persona=None, webchat=False):
        self.acm = object()
        self.get_persona_v3_by_id = Mock(side_effect={**CONFIG, "conversation": CONVERSATION}.get)
        self.result = winner, persona if persona is not None else CONFIG.get(winner), webchat
        self.calls = []

    async def resolve_selected_persona(self, *, umo, platform_name):
        self.calls.append((umo, platform_name))
        return self.result


def modern_modules(*, overrides=None, scope=None):
    runtime = ModuleType("astrbot.core.config.runtime")
    runtime.current_message_config = ContextVar("test_message_config", default=scope)
    module = ModuleType("astrbot.core.session_overrides")
    module.get_overrides = AsyncMock(return_value=overrides)
    return {runtime.__name__: runtime, module.__name__: module}, module.get_overrides


class PersonaResolveTests(unittest.IsolatedAsyncioTestCase):
    async def resolve(self, host, **kwargs):
        return await compat.resolve_persona(host, umo=UMO, platform_name="webchat", **kwargs)

    async def test_resolver_receives_only_host_keywords_and_preserves_source_precedence(self):
        cases = (
            ("runner", "runner", "runner", "runner", False, "umo_forced"),
            ("runner", None, "runner", "runner", False, "conversation"),
            ("runner", None, None, "runner", False, "runner_config"),
            ("default", None, None, None, False, "implicit_default"),
            ("runner", "changed", "runner", "runner", False, "unknown"),
            ("runner", None, None, "changed", False, "unknown"),
            ("_chatui_default_", None, None, "default", True, "implicit_default"),
        )
        for winner, forced, conversation, runner, webchat, source in cases:
            with self.subTest(source=source, winner=winner, forced=forced):
                host = ModernHost(winner, webchat=webchat)
                overrides = {compat.SESSION_OVERRIDE_KEY: forced} if forced else {}
                modules, _ = modern_modules(overrides=overrides)
                with patch.dict(sys.modules, modules):
                    resolved = await self.resolve(
                        host, conversation_persona_id=conversation, runner_persona_id=runner,
                    )
                self.assertEqual((resolved.persona_id, resolved.persona, resolved.source), (winner, CONFIG.get(winner), source))
                self.assertEqual(host.calls, [(UMO, "webchat")])
                host.get_persona_v3_by_id.assert_not_called()

    async def test_kwargs_only_wrapper_receives_only_host_keywords(self):
        host = ModernHost("runner")
        host.resolve_selected_persona = AsyncMock(wraps=host.resolve_selected_persona)
        modules, _ = modern_modules(overrides={})
        with patch.dict(sys.modules, modules):
            resolved = await self.resolve(host, conversation_persona_id="conversation", runner_persona_id="runner")
        host.resolve_selected_persona.assert_awaited_once_with(umo=UMO, platform_name="webchat")
        host.get_persona_v3_by_id.assert_called_once_with("conversation")
        self.assertIs(resolved.persona, CONVERSATION)

    async def test_resolver_body_type_error_is_not_retried(self):
        resolver = AsyncMock(side_effect=TypeError("body error"))
        with self.assertRaisesRegex(TypeError, "body error"):
            await self.resolve(SimpleNamespace(resolve_selected_persona=resolver))
        resolver.assert_awaited_once_with(umo=UMO, platform_name="webchat")

    async def test_modern_both_runtime_keys_preserve_override_even_when_ids_match(self):
        for key in (compat.SESSION_OVERRIDE_KEY, "agent.config.persona_id"):
            for conversation in ("runner", "conversation", "[%None]"):
                with self.subTest(key=key, conversation=conversation):
                    host = ModernHost("runner")
                    modules, getter = modern_modules(overrides={key: "runner"})
                    with patch.dict(sys.modules, modules):
                        resolved = await self.resolve(host, conversation_persona_id=conversation)
                    self.assertEqual((resolved.persona_id, resolved.source), ("runner", "umo_forced"))
                    self.assertEqual(host.calls, [(UMO, "webchat")])
                    getter.assert_awaited_once_with(UMO)

    async def test_modern_uses_matching_active_snapshot_not_live_overrides(self):
        host = ModernHost("runner")
        scope = SimpleNamespace(
            active=True,
            umo=UMO,
            override_paths=frozenset({compat.SESSION_OVERRIDE_KEY}),
            context=SimpleNamespace(plugin_manager=SimpleNamespace(context=SimpleNamespace(astrbot_config_mgr=host.acm))),
        )
        modules, getter = modern_modules(overrides={}, scope=scope)
        with patch.dict(sys.modules, modules):
            resolved = await self.resolve(host, conversation_persona_id="conversation")
        getter.assert_not_awaited()
        self.assertEqual((resolved.persona_id, resolved.source), ("runner", "umo_forced"))

    async def test_inactive_or_unrelated_snapshot_reads_current_session_overrides(self):
        host = ModernHost("runner")
        for active, umo, acm in ((False, UMO, host.acm), (True, "other", host.acm), (True, UMO, object())):
            with self.subTest(active=active, umo=umo, same_acm=acm is host.acm):
                scope = SimpleNamespace(
                    active=active, umo=umo, override_paths=frozenset({compat.SESSION_OVERRIDE_KEY}),
                    context=SimpleNamespace(plugin_manager=SimpleNamespace(context=SimpleNamespace(astrbot_config_mgr=acm))),
                )
                modules, getter = modern_modules(overrides={"wake_prefix": ["!"]}, scope=scope)
                with patch.dict(sys.modules, modules):
                    result = await self.resolve(host, conversation_persona_id="conversation")
                getter.assert_awaited_once_with(UMO)
                self.assertEqual((result.persona_id, result.source), ("conversation", "conversation"))

    async def test_modern_compensates_conversation_without_skipping_disable_or_deleted(self):
        cases = (("conversation", "conversation", "conversation"), ("[%None]", "[%None]", "conversation"), ("deleted", "runner", "runner_config"))
        for conversation, winner, source in cases:
            with self.subTest(conversation=conversation):
                modules, _ = modern_modules(overrides={})
                with patch.dict(sys.modules, modules):
                    resolved = await self.resolve(ModernHost("runner"), conversation_persona_id=conversation, runner_persona_id="runner")
                self.assertEqual((resolved.persona_id, resolved.source), (winner, source))
                if conversation == "conversation":
                    self.assertEqual(compat.persona_prompt(resolved.persona), "  对话  ")
                if conversation == "[%None]":
                    self.assertIsNone(resolved.persona)

    async def test_modern_preserves_explicit_disable_and_webchat_special_default(self):
        host = ModernHost("[%None]")
        modules, _ = modern_modules(overrides={compat.SESSION_OVERRIDE_KEY: "[%None]"})
        with patch.dict(sys.modules, modules):
            result = await self.resolve(host, conversation_persona_id="conversation")
        self.assertEqual((result.persona_id, result.persona, result.source), ("[%None]", None, "umo_forced"))

        modules, _ = modern_modules(overrides={})
        with patch.dict(sys.modules, modules):
            result = await self.resolve(ModernHost("_chatui_default_", webchat=True))
        self.assertEqual((result.persona_id, result.persona, result.source), ("_chatui_default_", None, "implicit_default"))

    async def test_modern_override_failure_does_not_print_secret_or_replace_host_selection(self):
        host = ModernHost("runner")
        modules, getter = modern_modules()
        getter.side_effect = RuntimeError("Bearer fake_override_credential")
        with patch.dict(sys.modules, modules), self.assertLogs(compat.logger, "DEBUG") as logs:
            result = await self.resolve(host, conversation_persona_id="conversation")
        self.assertEqual((result.persona_id, result.source), ("runner", "unknown"))
        self.assertIn("RuntimeError", logs.output[0])
        self.assertNotIn("fake_override_credential", logs.output[0])

    async def test_invalid_override_evidence_is_not_treated_as_absent(self):
        for overrides in (None, [], ""):
            with self.subTest(overrides=overrides):
                host = ModernHost("runner")
                modules, _ = modern_modules(overrides=overrides)
                with patch.dict(sys.modules, modules):
                    result = await self.resolve(host, conversation_persona_id="conversation", runner_persona_id="runner")
                self.assertEqual((result.persona_id, result.source), ("runner", "unknown"))
                host.get_persona_v3_by_id.assert_not_called()

    def test_runner_config_uses_agent_runtime_and_ignores_obsolete_shapes(self):
        layout = {"persona": {"persona_id": " local "}, "persona_id": "remote"}
        for runtime, expected in (("astrbot", "local"), ("deerflow", "remote")):
            with self.subTest(runtime=runtime):
                config = {"agent": {"runtime": runtime, "config": layout}}
                self.assertEqual(compat.runner_persona_id(config), expected)
        for stale in (
            {"agent_runner": {"runner_type": "local", "config": layout}},
            {"agent_runner": {"runner_type": "provider", "config": layout}},
            {"agent_runner": {"runner_type": "local", **layout}},
            {"agent_runner": {"runner_type": "provider", **layout}},
            {"agent": {"runtime": "astrbot", **layout}},
            {"agent": {"runtime": "astrbot", "config": {"persona": None}}},
            {"session_service_config": {"persona_id": "stale"}},
        ):
            with self.subTest(stale=stale):
                self.assertEqual(compat.runner_persona_id(stale), "")
