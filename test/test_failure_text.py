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
    assert _balance(plugin, "1001") == before
    assert "当前没有可用节点" in result and "尚未登记" in result
    assert "已创建" not in result and "请稍后再试" not in result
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
    async def test_group_failure_never_calls_caption_or_echoes_technical_error(self):
        async def response(conf, request):
            raise RuntimeError("ProviderError: upstream technical details SECRET_TEST")

        with TemporaryDirectory() as directory, wire._Rig(Path(directory), response) as rig:
            rig.plugin.raw_config["task_config"]["llm_caption"] = True
            captions = []

            async def caption(*args, **kwargs):
                captions.append(True)
                return "ProviderError: upstream technical details SECRET_TEST"

            rig.plugin._build_caption = caption
            task = await rig.done(await rig.draw(rig.event(wire.USER_A), "画一只猫"))
            self.assertEqual(task.state.value, "failed")
            self.assertEqual(captions, [])
            self.assertEqual(len(rig.bot.out), 1)
            self.assertEqual(rig.bot.out[0].at, (wire.USER_A,))
            self.assertEqual(rig.bot.out[0].text, ("绘制失败，请稍后再试。",))
