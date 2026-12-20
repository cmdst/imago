"""失败通知不得把 provider 异常或模型编造的技术内容送进普通群聊。"""

import unittest

import pytest

from test_v150_entry import app, make_plugin, Event, _async_test, _balance
from imago_fusion.core.errors import ConfigurationError, ProviderError, failure_notice, credential_failure_text
from pathlib import Path
from tempfile import TemporaryDirectory

import test_v142_wire as wire


@pytest.mark.parametrize("reason, expected", [
    ("credential_binding_unregistered", "尚未登记"),
    ("credential_origin_changed", "已变"),
    ("credential_binding_unreadable", "不可读"),
    ("credential_binding_unpersisted", "未能落盘"),
])
def test_binding_recovery_reasons(reason, expected):
    text = credential_failure_text([("node1", reason)])
    assert "当前没有可用节点" in text and "node1" in text and expected in text
    assert "请稍后再试" not in text and reason not in text
    assert "SECRET_TEST" not in credential_failure_text([("https://SECRET_TEST", reason)])


@pytest.mark.parametrize("exc, expected, retry", [
    (ConfigurationError("SECRET_TEST"), "配置", False),
    (ProviderError("SECRET_TEST", status=401), "鉴权", False),
    (ProviderError("SECRET_TEST", status=402), "额度", False),
    (ProviderError("SECRET_TEST", status=404), "模型", False),
    (ProviderError("SECRET_TEST", status=400), "请求被拒绝", False),
    (ProviderError("SECRET_TEST", status=500), "请稍后再试", True),
    (ProviderError("SECRET_TEST", status=429), "请稍后再试", True),
    (RuntimeError("SECRET_TEST"), "请稍后再试", True),
])
def test_structured_failure_messages(exc, expected, retry):
    text = failure_notice(exc, "node1")
    assert expected in text and "SECRET_TEST" not in text
    assert ("请稍后再试" in text) == retry


@_async_test
async def test_no_available_nodes_rejected_before_queue_and_quota(make_plugin):
    plugin, _ = make_plugin()
    plugin.scheduler.bindings = type("Bindings", (), {"check": lambda self, p: (False, "credential_binding_unregistered")})()
    before = _balance(plugin, "1001")
    result = await plugin.generate_fusion_image(Event(), "画一只猫")
    assert "暂时画不出来" in result and "尚未登记" not in result and "test-node" not in result
    assert [part async for part in plugin.draw_command(Event(), "画一只猫")] == ["这次没能画出来，等会儿再试试好吗？"]
    plugin.raw_config["task_config"]["debug_mode"] = True
    result = await plugin.generate_fusion_image(Event(), "画一只猫")
    assert "当前没有可用节点" in result and "尚未登记" in result
    assert "已创建" not in result and "请稍后再试" not in result
    assert _balance(plugin, "1001") == before
    assert not plugin.scheduler.tasks and not plugin.context.outbound and not plugin.session.calls
    await plugin.scheduler.close()


@_async_test
async def test_one_available_node_still_accepts_request(make_plugin):
    plugin, _ = make_plugin()
    second = dict(plugin.raw_config["providers"][0], id="good-node")
    plugin.raw_config["providers"].append(second)
    plugin.scheduler.bindings = type("Bindings", (), {
        "check": lambda self, p: (p.id == "good-node", "credential_binding_unregistered")
    })()
    result = await plugin.generate_fusion_image(Event(), "画一只猫")
    assert "已创建" in result
    [(task, handle)] = list(plugin.scheduler.tasks.values())
    await handle
    # 被拒节点沿用既有 partial_success 记账，健康节点仍须成功出图。
    assert task.state.value == "partial_success"
    assert task.runtime["generation_success"] is True
    assert len(plugin.session.calls) == 1
    await plugin.scheduler.close()


@_async_test
async def test_binding_changes_after_acceptance_produce_safe_permanent_notice(make_plugin):
    plugin, _ = make_plugin()

    class Bindings:
        count = 0

        def check(self, provider):
            self.count += 1
            return (True, "") if self.count == 1 else (False, "credential_binding_unregistered")

    plugin.scheduler.bindings = Bindings()
    response = await plugin.generate_fusion_image(Event(), "画一只猫")
    assert "已创建" in response
    [(task, handle)] = list(plugin.scheduler.tasks.values())
    await handle
    assert task.state.value == "failed"
    assert "尚未登记" in task.runtime["failure_notice"]
    assert "请稍后再试" not in task.runtime["failure_notice"]
    assert not plugin.session.calls
    await plugin.scheduler.close()


@pytest.mark.parametrize("case", ["permanent_then_server", "empty_then_server", "no_output_400_then_auth"])
@_async_test
async def test_multi_node_failure_attribution(case, make_plugin, monkeypatch):
    plugin, _ = make_plugin()
    plugin.raw_config["providers"][0]["api_type"] = "custom_endpoint"
    plugin.raw_config["providers"].append(dict(plugin.raw_config["providers"][0], id="node-b"))
    plugin.scheduler.logger = lambda *args: None
    scheduler_module = __import__(plugin.scheduler.__class__.__module__, fromlist=["ADAPTERS"])
    errors = __import__(plugin.scheduler.__class__.__module__.rsplit(".services", 1)[0] + ".core.errors", fromlist=["ProviderError"])

    class Adapter:
        def __init__(self, config):
            self.config = config

        async def generate(self, session, request, key):
            if self.config.id == "test-node":
                if case == "empty_then_server":
                    return []
                if case == "no_output_400_then_auth":
                    raise errors.NoOutputError("SECRET_TEST rejection", status=400)
                raise errors.ProviderError("SECRET_TEST auth", status=401)
            if case == "no_output_400_then_auth":
                raise errors.ProviderError("SECRET_TEST auth", status=401)
            raise errors.ProviderError("SECRET_TEST server", status=500)

    monkeypatch.setitem(scheduler_module.ADAPTERS, "custom_endpoint", Adapter)
    result = await plugin.generate_fusion_image(Event(), "画一只猫")
    assert "已创建" in result
    [(task, handle)] = list(plugin.scheduler.tasks.values())
    await handle
    notice = task.runtime["failure_notice"]
    assert "SECRET_TEST" not in notice
    if case == "permanent_then_server":
        assert "test-node" in notice and "鉴权" in notice and "请稍后再试" not in notice
    elif case == "no_output_400_then_auth":
        assert task.state.value == "no_output"
        assert "test-node" in notice and "请求被拒绝" in notice
        assert "node-b" not in notice and "鉴权" not in notice and "请稍后再试" not in notice
    else:
        assert task.state.value == "no_output"
        assert "node-b" not in notice
    await plugin.scheduler.close()


class FailureTextTests(unittest.IsolatedAsyncioTestCase):
    async def run_failure(self, *, debug=False, status=404, rule="", reply="今天的灵感跑去躲雨啦，晚点再画给你。"):
        provider_error = wire._mods()["sched"].ProviderError

        async def response(conf, request):
            raise provider_error("upstream SECRET_TEST https://user:URL_SECRET@example.invalid", status=status)

        with TemporaryDirectory() as directory, wire._Rig(Path(directory), response) as rig:
            rig.plugin.raw_config["task_config"].update(debug_mode=debug, llm_caption=False)
            rig.plugin.raw_config["prompt_config"] = {"failure_caption": rule}
            from unittest.mock import AsyncMock
            from types import SimpleNamespace

            lookup = AsyncMock(return_value="current-session-chat")
            persona = AsyncMock(return_value="你是说话俏皮的会话人设。")
            rig.context.get_current_chat_provider_id = lookup
            rig.plugin._session_persona_prompt = persona
            chat = AsyncMock(side_effect=reply if isinstance(reply, Exception) else None,
                             return_value=SimpleNamespace(completion_text=reply))
            rig.context.llm_generate = chat
            task = await rig.done(await rig.draw(rig.event(wire.USER_A), "画一只猫 ORIGINAL_SCENE"))
            self.assertEqual(task.state.value, "failed")
            self.assertEqual(len(rig.bot.out), 1)
            self.assertEqual(rig.bot.out[0].at, (wire.USER_A,))
            return rig.bot.out[0].text[0], chat, lookup, persona, task.umo

    async def test_group_failure_uses_session_persona_even_with_success_caption_off(self):
        text, chat, lookup, persona, umo = await self.run_failure()
        self.assertEqual(text, "今天的灵感跑去躲雨啦，晚点再画给你。")
        lookup.assert_awaited_once_with(umo)
        persona.assert_awaited_once()
        chat.assert_awaited_once()
        request = chat.await_args.kwargs
        self.assertEqual(request["chat_provider_id"], "current-session-chat")
        self.assertIn("俏皮的会话人设", request["system_prompt"])
        self.assertIn("暂时画不出来", request["prompt"])
        for forbidden in ("SECRET_TEST", "URL_SECRET", "wire-node", "404", "ORIGINAL_SCENE"):
            self.assertNotIn(forbidden, str(request))

    async def test_group_failure_caption_custom_rule_never_includes_error_or_request(self):
        _, chat, *_ = await self.run_failure(rule="简洁安抚{{persona}}说明{{result}}{{result}}")
        request = chat.await_args.kwargs
        self.assertIn("简洁安抚<persona>", request["prompt"])
        self.assertIn("不要提及任何技术原因", request["system_prompt"])
        self.assertEqual(str(request).count("暂时画不出来"), 1)
        self.assertEqual(str(request).count("俏皮的会话人设"), 1)
        for forbidden in ("SECRET_TEST", "wire-node", "404", "ORIGINAL_SCENE"):
            self.assertNotIn(forbidden, str(request))

    async def test_group_failure_uses_plain_fallback_for_timeout_and_technical_completion(self):
        for reply in (TimeoutError(), RuntimeError("SECRET_TEST"), "模型 404 鉴权失败", "wire-node 不可用", ""):
            with self.subTest(reply=type(reply).__name__):
                text, chat, _, _, _ = await self.run_failure(reply=reply)
                chat.assert_awaited_once()
                self.assertEqual(text, "这次没能画出来，等会儿再试试好吗？")

    async def test_debug_failure_uses_structured_node_and_cause_without_upstream_secrets(self):
        for status, reason in ((404, "模型或接口不存在"), (403, "鉴权失败"), (408, "超时"), (503, "上游")):
            with self.subTest(status=status):
                text, chat, _, _, _ = await self.run_failure(debug=True, status=status)
                chat.assert_not_awaited()
                self.assertIn("wire-node", text)
                self.assertIn(reason, text)
                for forbidden in ("SECRET_TEST", "URL_SECRET", "example.invalid", "WIRE_FAKE_KEY"):
                    self.assertNotIn(forbidden, text)
