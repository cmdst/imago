"""离线模拟 AstrBot 4.29 / 4.30.3 宿主的人格签名和覆盖证据。"""

import sys
import unittest
from contextvars import ContextVar
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

from imago_fusion.core import persona_resolve as compat


UMO = "test:FriendMessage:1"
CONFIG = {"default": {"name": "default", "prompt": "默认"}, "runner": {"name": "runner", "prompt": "运行器"}}
CONVERSATION = SimpleNamespace(persona_id="conversation", system_prompt="  对话  ")
LEGACY_SETTINGS = {"default_personality": "profile"}


class LegacyHost:
    def __init__(self, result):
        self.result = result
        self.calls = []

    async def resolve_selected_persona(self, *, umo, conversation_persona_id, platform_name, provider_settings):
        self.calls.append((umo, conversation_persona_id, platform_name, provider_settings))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class ModernHost:
    def __init__(self, winner="default", *, persona=None, webchat=False):
        self.acm = object()  # 真实 v4.30.3 的 ACM 没有 get_overrides 方法。
        self.personas_v3 = [*CONFIG.values(), CONVERSATION]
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

    async def test_legacy_passes_provider_settings_and_preserves_source_precedence(self):
        cases = (
            ("same", "same", "same", "runner", False, "umo_forced"),
            ("conversation", None, "conversation", "runner", False, "conversation"),
            ("runner", None, None, "runner", False, "runner_config"),
            ("default", None, None, None, False, "implicit_default"),
            ("unknown", None, "conversation", "runner", False, "unknown"),
            ("_chatui_default_", None, None, None, True, "implicit_default"),
        )
        for winner, forced, conversation, runner, webchat, source in cases:
            with self.subTest(source=source, winner=winner):
                persona = CONFIG["default"]
                host = LegacyHost((winner, persona, forced, webchat))
                resolved = await self.resolve(
                    host, conversation_persona_id=conversation,
                    provider_settings=LEGACY_SETTINGS, runner_persona_id=runner,
                )
                self.assertEqual((resolved.persona_id, resolved.persona, resolved.source), (winner, persona, source))
                self.assertEqual(host.calls, [(UMO, conversation, "webchat", LEGACY_SETTINGS)])

    async def test_kwargs_only_existing_legacy_stub_receives_legacy_keywords(self):
        host = LegacyHost(("runner", CONFIG["runner"], None, False))

        async def passthrough(**kwargs):
            return await host.resolve_selected_persona(**kwargs)

        await self.resolve(SimpleNamespace(resolve_selected_persona=passthrough), provider_settings=LEGACY_SETTINGS)
        self.assertEqual(host.calls, [(UMO, None, "webchat", LEGACY_SETTINGS)])

    async def test_legacy_resolver_body_type_error_is_not_retried(self):
        host = LegacyHost(TypeError("body error"))
        with self.assertRaisesRegex(TypeError, "body error"):
            await self.resolve(host)
        self.assertEqual(len(host.calls), 1)

    async def test_modern_both_runtime_keys_preserve_override_even_when_ids_match(self):
        for key in (compat.SESSION_OVERRIDE_KEY, "agent.config.persona_id"):
            for conversation in ("runner", "conversation", "[%None]"):
                with self.subTest(key=key, conversation=conversation):
                    host = ModernHost("runner")
                    modules, getter = modern_modules(overrides={key: "runner"})
                    with patch.dict(sys.modules, modules):
                        resolved = await self.resolve(host, conversation_persona_id=conversation, provider_settings=LEGACY_SETTINGS)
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

    def test_runner_config_detects_both_host_versions_and_fusion_legacy_shape(self):
        for key, name, runtime, layout in (
            ("agent_runner", "runner_type", "local", {"persona": {"persona_id": "p"}}),
            ("agent_runner", "runner_type", "provider", {"persona_id": "p"}),
            ("agent", "runtime", "astrbot", {"persona": {"persona_id": "p"}}),
            ("agent", "runtime", "deerflow", {"persona_id": "p"}),
        ):
            with self.subTest(key=key, runtime=runtime):
                self.assertEqual(compat.runner_persona_id({key: {name: runtime, "config": layout}}), "p")
        self.assertEqual(compat.runner_persona_id({"agent_runner": {"runner_type": "local", "persona": {"persona_id": "p"}}}), "p")
        self.assertEqual(compat.runner_persona_id({"session_service_config": {"persona_id": "stale"}}), "")
