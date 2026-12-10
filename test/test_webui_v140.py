"""IMAGO·FUSION 双配置面回归（v1.4.0 建立，v1.4.3 逐条改写）。

覆盖双界面契约的读写形状：catalog 单一来源、三态保存、密钥不回显、类型切换、
主节点停用语义、三组参考图策略与原子性；旧页面渲染与载荷由
``test/test_webui_v140.js`` 在冻结的 v1.4 资产上验证，当前 Studio 的页面契约单独验证。

v1.4.3 改写说明（逐条按批准行为替换，不删用例凑绿）：
* 节点级 ``custom_params`` 整体退役 —— 快照不再下发 ``params``/``param_errors``/
  ``param_mode``/``capabilities``，提交非空旧值写前拒绝（``node_params_retired``），
  磁盘上的历史残留只识别不参与运行；
* catalog 升到 version 2，只描述「协议 → 中文显示名 / 默认地址 / 必填项 / 思考承载」，
  不再下发每协议字段表；
* 参考图策略三组并存：文字降级（含 ``caption_prompt`` 与共享 ``timeout_seconds``）、
  参考图压缩（MB 小数）、百度共享配置（一对凭据 + 两个开关）。

v1.4.0 保留的契约用例（§10.5）：T-P1..T-P5 / T-U3 / T-Y1。
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import subprocess
from pathlib import Path

import pytest
from quart import Quart

from imago_fusion.core.config import load_config
from imago_fusion.integrations.web_api import (
    PROVIDER_FIELDS,
    RETIRED_PROVIDER_FIELDS,
    PageAPI,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
JS_TEST = REPO_ROOT / "test" / "test_webui_v140.js"


# ---------------------------------------------------------------- 夹具
class RawConfig(dict):
    """模拟 AstrBot 的配置对象：dict + save_config()，可注入写盘失败与真实落盘文件。"""

    def __init__(self, data, path=None):
        super().__init__(copy.deepcopy(data))
        self.saved = 0
        self.fail = False
        self.path = Path(path) if path else None

    def save_config(self):
        if self.fail:
            raise RuntimeError("disk full")
        if self.path is not None:
            self.path.write_text(json.dumps(dict(self), ensure_ascii=False, indent=2), encoding="utf-8")
        self.saved += 1


class Store:
    def __init__(self, primary="main"):
        self.primary = primary
        self.calls = []
        self.fail_next = False

    def get_primary_provider_id(self):
        return self.primary

    def set_primary_provider_id(self, value):
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("store unavailable")
        self.primary = value
        self.calls.append(value)


class Provider:
    def __init__(self, provider_id, model, kind):
        self._id = provider_id
        self._model = model
        self._kind = kind

    def meta(self):
        return type("Meta", (), {"id": self._id, "model": self._model, "type": self._kind})()


class Context:
    def __init__(self, providers=None):
        self._providers = providers or []

    def get_all_providers(self):
        return self._providers


class Plugin:
    def __init__(self, raw, primary="main", providers=None):
        self.raw_config = raw
        self.store = Store(primary)
        self.context = Context(providers)

    async def list_persona_ids(self):
        return []


def base_config():
    return {
        "providers": [
            {
                "id": "main",
                "api_type": "openai_image",
                "enabled": True,
                "base_url": "https://api.invalid/v1",
                "api_keys": ["sk-main", "sk-backup"],
                "astrbot_provider_id": "",
                "stream": False,
                "enable_proxy": False,
                "fallback_order": 5,
                "model": "gpt-image-1",
                "reference_image_limit": 3,
                "available_models": ["gpt-image-1-mini"],
                "default_size": "1024x1024",
                "timeout": 180,
                "thinking": "high",
                # v1.4.2 及更早版本写在节点上的高级参数原文：v1.4.3 只识别、不再
                # 参与运行；保存一次就会被清掉（见 TestProvidersSave）。
                "custom_params": "quality=high\nfoo=bar",
                "extra_legacy": {"keep": True},
            },
            {
                "id": "native",
                "api_type": "astrbot_native",
                "enabled": False,
                "base_url": "",
                "api_keys": [],
                "astrbot_provider_id": "cpa/gemini",
                "stream": True,
                "enable_proxy": False,
                "fallback_order": 1,
                "model": "",
                "reference_image_limit": 0,
                "available_models": [],
                "default_size": "1024x1024",
                "timeout": 180,
                "thinking": "",
                "custom_params": "",
            },
        ],
        "optimizer_config": {"optimizer_provider_id": "", "vision_provider_id": "vision-1"},
        "reference_fallback_config": {
            "enable": False,
            "max_retries_per_node": 1,
            "caption_max_chars": 200,
            "caption_prompt": "",
            "timeout_seconds": 0,
            "notify_user": True,
        },
    }


def build_app(raw, primary="main"):
    plugin = Plugin(raw, primary)
    api = PageAPI(plugin)
    app = Quart(__name__)
    app.add_url_rule("/imago_fusion/providers", "providers", api.providers, methods=["GET"])
    app.add_url_rule("/imago_fusion/providers/save", "save_providers", api.save_providers, methods=["POST"])
    return app, plugin


def request(app, method="GET", path="/imago_fusion/providers", body=None):
    async def run():
        async with app.test_client() as client:
            if method == "GET":
                response = await client.get(path)
            else:
                response = await client.post(path, json=body)
        return response.status_code, await response.get_json()

    return asyncio.run(run())


@pytest.fixture()
def env():
    raw = RawConfig(base_config())
    app, plugin = build_app(raw)
    return app, plugin, raw


def get_state(env):
    app, _plugin, _raw = env
    status, payload = request(app)
    assert status == 200
    return payload


def save(env, body):
    app, _plugin, _raw = env
    return request(app, "POST", "/imago_fusion/providers/save", body)


# ---------------------------------------------------------------- catalog / GET
class TestProvidersRead:
    def test_provider_fields_are_the_frozen_fifteen(self):
        assert len(PROVIDER_FIELDS) == 15
        assert set(PROVIDER_FIELDS) == {
            "enabled", "id", "api_type", "base_url", "api_keys", "astrbot_provider_id",
            "stream", "enable_proxy", "fallback_order", "model", "reference_image_limit",
            "available_models", "default_size", "timeout", "thinking",
        }
        # 节点级高级参数已退役：字段表里没有它，但仍登记在「只识别不写回」名单里。
        assert "custom_params" not in PROVIDER_FIELDS
        assert RETIRED_PROVIDER_FIELDS == frozenset({"custom_params"})

    def test_catalog_v2_only_translates_labels(self, env):
        catalog = get_state(env)["catalog"]
        assert catalog["version"] == 2
        # 稳定英文协议 ID 原样保留、顺序冻结；中文只出现在 label 上。
        assert [entry["value"] for entry in catalog["api_types"]] == [
            "openai_image", "openai_chat", "gemini_official", "dashscope_multimodal",
            "custom_endpoint", "astrbot_native", "xai_image",
        ]
        assert {entry["value"]: entry["label"] for entry in catalog["api_types"]} == {
            "openai_image": "OpenAI 图像接口",
            "openai_chat": "OpenAI 对话接口",
            "gemini_official": "Gemini 官方接口",
            "dashscope_multimodal": "百炼多模态接口",
            "custom_endpoint": "自定义 JSON 接口",
            "astrbot_native": "AstrBot 原生服务",
            "xai_image": "xAI 图像接口",
        }
        by_value = {entry["value"]: entry for entry in catalog["api_types"]}
        # 思考承载随协议不同（openai_image→complexity、chat→reasoning_effort、
        # gemini→thinking_level），其余协议没有承载 → "none"。
        assert [by_value[value]["thinking"] for value in by_value] == [
            "complexity", "reasoning_effort", "thinking_level", "none", "none", "none", "none",
        ]
        # 默认地址与必填项是「表单初值」的唯一来源，native/custom 没有地址。
        assert by_value["openai_image"]["default_base_url"] == "https://api.openai.com/v1"
        assert by_value["openai_chat"]["default_base_url"] == "https://api.openai.com/v1"
        assert by_value["gemini_official"]["default_base_url"] == (
            "https://generativelanguage.googleapis.com/v1beta"
        )
        assert by_value["dashscope_multimodal"]["default_base_url"].endswith(
            "/api/v1/services/aigc/multimodal-generation/generation"
        )
        assert by_value["xai_image"]["default_base_url"] == "https://api.x.ai/v1"
        assert by_value["astrbot_native"]["default_base_url"] == ""
        assert by_value["custom_endpoint"]["default_base_url"] == ""
        assert by_value["astrbot_native"]["requires_provider_id"] is True
        assert by_value["astrbot_native"]["requires_base_url"] is False
        for value in ("openai_image", "openai_chat", "gemini_official",
                      "dashscope_multimodal", "custom_endpoint", "xai_image"):
            assert by_value[value]["requires_provider_id"] is False, value
            assert by_value[value]["requires_base_url"] is True, value

    def test_catalog_carries_no_per_protocol_field_table(self, env):
        catalog = get_state(env)["catalog"]
        # v1.4.3：节点级参数退役后，catalog 不再下发每协议字段表/能力三元组；
        # quality 之类的值只能由调用级参数（extra_params）传入。
        for entry in catalog["api_types"]:
            assert set(entry) == {
                "value", "label", "default_base_url",
                "requires_base_url", "requires_api_keys", "requires_provider_id",
                "thinking", "supports_model_probe",
            }, entry["value"]
            assert "fields" not in entry and "capabilities" not in entry
        # 协议目录自身不含 quality 字样（压缩组的 jpeg_quality 属于另一个域）。
        assert "quality" not in json.dumps(catalog["api_types"], ensure_ascii=False)

    def test_catalog_retains_the_three_v143_groups_and_appends_task(self, env):
        groups = {group["key"]: group for group in get_state(env)["catalog"]["groups"]}
        # v1.5.3 在三组参考图/百度配置之后追加任务开关。
        assert list(groups) == [
            "reference_fallback_config", "reference_compress_config", "baidu_config", "task_config",
        ]
        group = groups["reference_fallback_config"]
        assert [field["key"] for field in group["fields"]] == [
            "enable", "max_retries_per_node", "caption_max_chars",
            "caption_prompt", "timeout_seconds", "notify_user",
        ]
        serialized = json.dumps(groups, ensure_ascii=False)
        for obsolete in ("occluder_provider_id", "occlusion_prompt", "max_images",
                         "max_extra_attempts", "vision_timeout_seconds", "target_kb",
                         "min_bytes", "max_pixels", "depends_on"):
            assert obsolete not in serialized, obsolete
        # 百度组：一对秘钥 + 两个开关 + 共享超时/代理/容量。
        baidu = groups["baidu_config"]
        assert [field["key"] for field in baidu["fields"]] == [
            "api_key", "secret_key", "enable_enhance", "enable_upscale",
            "timeout_seconds", "enable_proxy", "max_image_mb",
        ]
    def test_get_never_echoes_api_keys(self, env):
        _status, text = request(env[0])
        body = json.dumps(text, ensure_ascii=False)
        assert "sk-main" not in body
        assert "sk-backup" not in body
        main = next(item for item in text["providers"] if item["id"] == "main")
        assert main["api_keys_configured"] is True
        assert "api_keys" not in main

    def test_node_carries_protocol_meta_and_no_param_channel(self, env):
        main = next(item for item in get_state(env)["providers"] if item["id"] == "main")
        assert main["enabled"] is True
        assert main["thinking"] == "high"
        assert main["thinking_carrier"] == "complexity"
        assert main["label"] == "OpenAI 图像接口"
        assert main["default_base_url"] == "https://api.openai.com/v1"
        assert main["requires_base_url"] is True
        assert main["requires_api_keys"] is True
        assert main["requires_provider_id"] is False
        # 节点级参数的四个通道全部消失：原文、解析结果、错误、模式、能力表。
        for gone in ("custom_params", "params", "param_errors", "param_mode", "capabilities"):
            assert gone not in main, gone
        # 历史残留仍在磁盘上（只识别不运行），但快照不得回显原文。
        assert env[2]["providers"][0]["custom_params"] == "quality=high\nfoo=bar"

        native = next(item for item in get_state(env)["providers"] if item["id"] == "native")
        assert native["thinking_carrier"] == "none"
        assert native["requires_provider_id"] is True
        assert native["requires_base_url"] is False

    def test_stored_primary_wins_even_with_worse_fallback_order(self, env):
        state = get_state(env)
        assert state["stored_primary_provider_id"] == "main"
        assert state["primary_provider_id"] == "main"
        main = next(item for item in state["providers"] if item["id"] == "main")
        native = next(item for item in state["providers"] if item["id"] == "native")
        assert main["primary"] is True
        assert native["enabled"] is False

    def test_disabled_stored_primary_falls_back_and_flags(self, env):
        env[2]["providers"][0]["enabled"] = False
        state = get_state(env)
        assert state["stored_primary_provider_id"] == "main"
        main = next(item for item in state["providers"] if item["id"] == "main")
        assert main["primary"] is False
        assert main["primary_disabled"] is True
        # native 也停用 → 没有可用节点
        assert state["primary_provider_id"] == ""

    def test_all_disabled_returns_empty_primary_and_all_nodes(self, env):
        env[2]["providers"][0]["enabled"] = False
        state = get_state(env)
        assert state["primary_provider_id"] == ""
        assert len(state["providers"]) == 2

    def test_fallback_picks_first_enabled_complete_node(self, env):
        env[2]["providers"][0]["enabled"] = False
        env[2]["providers"][1]["enabled"] = True
        env[2]["providers"][1]["enabled"] = True
        state = get_state(env)
        assert state["primary_provider_id"] == "native"
        main = next(item for item in state["providers"] if item["id"] == "main")
        assert main["primary_disabled"] is True

    def test_groups_get_shape_and_vision_flags(self, env):
        state = get_state(env)
        fallback = state["reference_fallback"]
        assert fallback["enable"] is False
        assert fallback["max_retries_per_node"] == 1
        assert fallback["vision_provider_id"] == "vision-1"
        assert fallback["vision_provider_ready"] is False  # 假 context 里没有该 chat provider
        for obsolete in ("experimental_reference", "occluder_ready", "dependency_ready"):
            assert obsolete not in state
        for obsolete in ("occluder_ready", "dependency_ready", "max_extra_attempts"):
            assert obsolete not in fallback
    def test_success_shape_duplicates_data_for_bridge_compat(self, env):
        state = get_state(env)
        assert state["ok"] is True and state["success"] is True
        assert state["data"]["providers"] == state["providers"]


# ---------------------------------------------------------------- POST 三态
class TestProvidersSave:
    def test_absent_fields_keep_stored_values(self, env):
        status, payload = save(env, {"providers": [{"id": "main", "api_type": "openai_image"}]})
        assert status == 200, payload
        stored = env[2]["providers"][0]
        assert stored["model"] == "gpt-image-1"
        assert stored["thinking"] == "high"
        assert stored["api_keys"] == ["sk-main", "sk-backup"]
        # 未提交的旧节点参数残留到不了磁盘：保存一次即清（它已不是运行入口）。
        assert "custom_params" not in stored
        assert stored["timeout"] == 180
        assert stored["fallback_order"] == 5
        assert stored["enabled"] is True

    def test_explicit_empty_values_are_written(self, env):
        status, payload = save(env, {"providers": [{
            "id": "main", "api_type": "openai_image",
            "enabled": False, "thinking": "", "custom_params": "",
            "model": "", "fallback_order": 0, "default_size": "",
        }]})
        assert status == 200, payload
        stored = env[2]["providers"][0]
        assert stored["enabled"] is False
        assert stored["thinking"] == ""
        assert "custom_params" not in stored
        assert stored["model"] == ""
        assert stored["fallback_order"] == 0
        assert stored["default_size"] == ""

    def test_invalid_field_only_warns_and_keeps_old_value(self, env):
        status, payload = save(env, {"providers": [{
            "id": "main", "api_type": "openai_image",
            "timeout": "abc", "reference_image_limit": -9,
            "thinking": "ultra", "enabled": "maybe",
        }]})
        assert status == 200, payload
        stored = env[2]["providers"][0]
        assert stored["timeout"] == 180
        assert stored["reference_image_limit"] == 0
        assert stored["thinking"] == "high"
        assert stored["enabled"] is True
        codes = [warning["code"] for warning in payload["warnings"]]
        assert codes.count("param_invalid_value") >= 3

    def test_clamped_integer_fields_follow_contract(self, env):
        status, _payload = save(env, {"providers": [{
            "id": "main", "api_type": "openai_image",
            "timeout": 3, "reference_image_limit": 12,
        }]})
        assert status == 200
        stored = env[2]["providers"][0]
        assert stored["timeout"] == 10
        assert stored["reference_image_limit"] == 12

    def test_api_keys_absent_or_empty_keeps_and_non_empty_replaces(self, env):
        status, _payload = save(env, {"providers": [{
            "id": "main", "api_type": "openai_image", "api_keys": [],
        }]})
        assert status == 200
        assert env[2]["providers"][0]["api_keys"] == ["sk-main", "sk-backup"]

        status, _payload = save(env, {"providers": [{
            "id": "main", "api_type": "openai_image", "api_keys": ["sk-new"],
        }]})
        assert status == 200
        assert env[2]["providers"][0]["api_keys"] == ["sk-new"]

        # FF-R2-01：显式 clear 是唯一清空通道；HTTP 节点即使请求 enabled=true，
        # 服务端也必须落成“已停用”，不能假成功。
        status, payload = save(env, {"providers": [{
            "id": "main", "api_type": "openai_image", "clear_api_keys": True,
        }]})
        assert status == 200, payload
        assert env[2]["providers"][0]["api_keys"] == []
        assert env[2]["providers"][0]["enabled"] is False

        # 已经清空并停用的 HTTP 节点，后续普通保存仍然合法（空 keys 不清、不报错）。
        status, payload = save(env, {"providers": [{
            "id": "main", "api_type": "openai_image", "model": "gpt-image-2",
        }]})
        assert status == 200, payload
        assert env[2]["providers"][0]["api_keys"] == []
        assert env[2]["providers"][0]["enabled"] is False

    def test_type_switch_keeps_shared_fields_and_address(self, env):
        # 手填地址（不是任何协议默认值）不得被切换动作改写；密钥/模型同样保留。
        status, payload = save(env, {"providers": [{
            "id": "main", "api_type": "xai_image",
            "enabled": True, "thinking": "max",
        }]})
        assert status == 200, payload
        stored = env[2]["providers"][0]
        assert stored["api_type"] == "xai_image"
        assert stored["thinking"] == "max"
        assert stored["base_url"] == "https://api.invalid/v1"
        assert stored["model"] == "gpt-image-1"
        assert stored["api_keys"] == ["sk-main", "sk-backup"]
        assert stored["astrbot_provider_id"] == ""
        assert stored["stream"] is False
        assert "custom_params" not in stored
        main = next(item for item in payload["providers"] if item["id"] == "main")
        # xAI 没有思考承载 → 只保存不发送。
        assert main["thinking_carrier"] == "none"

    def test_native_requires_provider_id(self, env):
        status, payload = save(env, {"providers": [{
            "id": "native", "api_type": "astrbot_native", "astrbot_provider_id": "",
        }]})
        assert status == 400
        assert payload["error"]["code"] == "native_missing_provider"
        assert payload["error"]["field"] == "astrbot_provider_id"

    def test_duplicate_or_missing_id_rejects_whole_request_atomically(self, env):
        before = copy.deepcopy(dict(env[2]))
        status, payload = save(env, {"providers": [
            {"id": "main", "api_type": "openai_image"},
            {"id": "main", "api_type": "openai_chat"},
        ]})
        assert status == 400
        assert payload["error"]["code"] == "duplicate_id"
        assert dict(env[2]) == before
        assert env[2].saved == 0

        status, payload = save(env, {"providers": [{"id": "", "api_type": "openai_image"}]})
        assert status == 400
        assert payload["error"]["code"] == "missing_field"

    def test_unknown_api_type_rejects(self, env):
        status, payload = save(env, {"providers": [{"id": "main", "api_type": "midjourney"}]})
        assert status == 400
        assert payload["error"]["code"] == "invalid_api_type"

    def test_unknown_legacy_keys_survive_round_trip(self, env):
        status, _payload = save(env, {"providers": [{"id": "main", "api_type": "openai_image"}]})
        assert status == 200
        assert env[2]["providers"][0]["extra_legacy"] == {"keep": True}
        assert env[2]["providers"][0]["__template_key"] == "provider"

    def test_primary_may_point_to_disabled_node_and_template_prefix(self, env):
        status, payload = save(env, {
            "providers": [
                {"id": "main", "api_type": "openai_image", "enabled": False},
                {"id": "native", "api_type": "astrbot_native", "enabled": True,
                 "astrbot_provider_id": "cpa/gemini"},
            ],
            "primary_provider_id": "main",
        })
        assert status == 200, payload
        assert env[1].store.primary == "main"
        assert payload["primary_provider_id"] == "native"
        main = next(item for item in payload["providers"] if item["id"] == "main")
        assert main["primary_disabled"] is True

        status, payload = save(env, {"providers": [
            {"id": "native", "api_type": "astrbot_native", "enabled": True,
             "astrbot_provider_id": "cpa/gemini"},
        ], "primary_provider_id": "native/cpa"})
        assert status == 200, payload
        assert env[1].store.primary == "native/cpa"

    def test_write_failure_rolls_back_memory(self, env):
        env[2].fail = True
        before = copy.deepcopy(dict(env[2]))
        status, payload = save(env, {"providers": [{
            "id": "main", "api_type": "openai_image", "model": "changed",
        }]})
        assert status == 500
        assert payload["ok"] is False
        assert dict(env[2]) == before

    def test_node_params_are_rejected_before_any_write(self, env):
        # 旧客户端仍可能提交 custom_params：写前拒绝，配置一个字节都不动。
        before = copy.deepcopy(dict(env[2]))
        status, payload = save(env, {"providers": [{
            "id": "main", "api_type": "xai_image",
            "custom_params": "quality=high",
        }]})
        assert status == 400
        assert payload["error"]["code"] == "node_params_retired"
        assert payload["error"]["field"] == "custom_params"
        assert dict(env[2]) == before
        assert env[2].saved == 0
        # 空串等价于「旧页面原样保存」，不触发拒绝；但也不会被写回磁盘。
        status, payload = save(env, {"providers": [{
            "id": "main", "api_type": "xai_image", "custom_params": "",
        }]})
        assert status == 200, payload
        assert "custom_params" not in env[2]["providers"][0]

    def test_thinking_ignored_warning_for_unsupported_protocol(self, env):
        status, payload = save(env, {"providers": [{
            "id": "main", "api_type": "xai_image", "thinking": "high",
        }]})
        assert status == 200
        assert any(w["code"] == "thinking_ignored" for w in payload["warnings"])


# ---------------------------------------------------------------- t24 / r3 回归
@pytest.fixture()
def env_disk(tmp_path):
    """真实配置文件 + 内存 store：用于验证成功后才落盘、失败零写入。"""

    raw = RawConfig(base_config(), path=tmp_path / "imago_fusion_config.json")
    raw.save_config()
    app, plugin = build_app(raw)
    return app, plugin, raw


def disk_config(env):
    path = env[2].path
    assert path is not None
    return json.loads(path.read_text(encoding="utf-8"))


class TestRepairR3:
    def test_http_clear_forces_disabled_and_disk_key_count_zero(self, env_disk):
        status, payload = save(env_disk, {"providers": [{
            "id": "main", "api_type": "openai_image",
            "clear_api_keys": True, "enabled": True,
        }]})
        assert status == 200, payload
        stored = env_disk[2]["providers"][0]
        assert stored["api_keys"] == []
        assert stored["enabled"] is False
        on_disk = disk_config(env_disk)["providers"][0]
        assert on_disk["api_keys"] == []
        assert on_disk["enabled"] is False
        client_main = next(item for item in payload["providers"] if item["id"] == "main")
        assert client_main["api_keys_configured"] is False

    def test_native_clear_keeps_enabled_provider_and_stream(self, env_disk):
        env_disk[2]["providers"][1]["enabled"] = True
        env_disk[2].save_config()
        status, payload = save(env_disk, {"providers": [{
            "id": "native", "api_type": "astrbot_native",
            "clear_api_keys": True,
            "enabled": False, "stream": False, "astrbot_provider_id": "other/provider",
        }]})
        assert status == 200, payload
        stored = env_disk[2]["providers"][1]
        assert stored["api_keys"] == []
        assert stored["enabled"] is True
        assert stored["astrbot_provider_id"] == "cpa/gemini"
        assert stored["stream"] is True
        on_disk = disk_config(env_disk)["providers"][1]
        assert on_disk["enabled"] is True
        assert on_disk["astrbot_provider_id"] == "cpa/gemini"
        assert on_disk["stream"] is True

    def test_missing_api_type_rejects_without_any_write(self, env_disk):
        before_memory = copy.deepcopy(dict(env_disk[2]))
        before_disk = disk_config(env_disk)
        status, payload = save(env_disk, {"providers": [{"id": "main", "model": "changed"}]})
        assert status == 400
        assert payload["error"]["code"] == "missing_field"
        assert payload["error"]["field"] == "api_type"
        assert dict(env_disk[2]) == before_memory
        assert disk_config(env_disk) == before_disk
        assert env_disk[2].saved == 1
        assert env_disk[1].store.calls == []

    def test_missing_id_and_non_string_shapes_reject_atomically(self, env_disk):
        before_memory = copy.deepcopy(dict(env_disk[2]))
        before_disk = disk_config(env_disk)
        cases = [
            ({"model": "changed"}, "missing_field", "id"),
            ({"id": 7, "api_type": "openai_image"}, "invalid_id", "id"),
            ({"id": "main", "api_type": None}, "invalid_api_type", "api_type"),
            ({"id": "main", "api_type": ["openai_image"]}, "invalid_api_type", "api_type"),
        ]
        for node, code, field in cases:
            status, payload = save(env_disk, {"providers": [node]})
            assert status == 400, (node, payload)
            assert payload["error"]["code"] == code
            assert payload["error"]["field"] == field
            assert dict(env_disk[2]) == before_memory
            assert disk_config(env_disk) == before_disk
        assert env_disk[2].saved == 1
        assert env_disk[1].store.calls == []

    def test_new_http_node_without_key_still_rejected(self, env_disk):
        before_memory = copy.deepcopy(dict(env_disk[2]))
        status, payload = save(env_disk, {"providers": [{
            "id": "brand-new", "api_type": "openai_image",
            "base_url": "https://api.invalid/v1", "model": "gpt-image-1",
        }]})
        assert status == 400
        assert payload["error"]["code"] == "node_incomplete"
        assert dict(env_disk[2]) == before_memory


# ---------------------------------------------------------------- t28 / FF-R3-01
class FileStore:
    """把 primary 真正写进独立 JSON 文件，用于两档持久化回归。"""

    def __init__(self, path, primary="main"):
        self.path = Path(path)
        self.primary = primary
        self.calls = []

    def get_primary_provider_id(self):
        return self.primary

    def set_primary_provider_id(self, value):
        self.path.write_text(
            json.dumps({"primary_provider_id": value}, ensure_ascii=False), encoding="utf-8"
        )
        self.primary = value
        self.calls.append(value)


@pytest.fixture()
def env_r4(tmp_path):
    config_path = tmp_path / "imago_fusion_config.json"
    primary_path = tmp_path / "primary_provider.json"
    raw = RawConfig(base_config(), path=config_path)
    raw.save_config()
    primary_path.write_text(json.dumps({"primary_provider_id": "main"}), encoding="utf-8")
    plugin = Plugin(raw)
    plugin.store = FileStore(primary_path)
    app = Quart(__name__)
    api = PageAPI(plugin)
    app.add_url_rule("/imago_fusion/providers", "providers", api.providers, methods=["GET"])
    app.add_url_rule("/imago_fusion/providers/save", "save_providers", api.save_providers, methods=["POST"])
    return app, plugin, raw, config_path, primary_path


def save_r4(env, body):
    return request(env[0], "POST", "/imago_fusion/providers/save", body)


def disk_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def loaded_ids(env):
    return [item.id for item in load_config(env[2]).providers]


class TestRepairR4:
    def test_http_to_native_with_clear_keeps_new_provider_and_stream(self, env_r4):
        """原 HTTP → 新 native 同时 clear：必须保留新 provider/stream/启停。"""

        status, payload = save_r4(env_r4, {"providers": [{
            "id": "main",
            "api_type": "astrbot_native",
            "astrbot_provider_id": "vision-test",
            "stream": True,
            "enabled": True,
            "clear_api_keys": True,
        }]})
        assert status == 200, payload
        stored = env_r4[2]["providers"][0]
        assert stored["api_type"] == "astrbot_native"
        assert stored["astrbot_provider_id"] == "vision-test"
        assert stored["stream"] is True
        assert stored["enabled"] is True
        assert stored["api_keys"] == []
        on_disk = disk_json(env_r4[3])["providers"][0]
        assert on_disk["astrbot_provider_id"] == "vision-test"
        assert on_disk["stream"] is True
        assert on_disk["enabled"] is True
        assert on_disk["api_keys"] == []
        assert disk_json(env_r4[4])["primary_provider_id"] == "main"
        # 真实 load_config 必须保留这个节点且字段一致，不能 200 后丢节点。
        loaded = {item.id: item for item in load_config(env_r4[2]).providers}
        assert "main" in loaded
        assert loaded["main"].api_type == "astrbot_native"
        assert loaded["main"].astrbot_provider_id == "vision-test"
        assert loaded["main"].stream is True
        assert loaded["main"].enabled is True

    def test_new_native_with_clear_keeps_new_provider_and_stream(self, env_r4):
        """新建 native 同时 clear：old={}，不得回写成空 provider。"""

        status, payload = save_r4(env_r4, {"providers": [{
            "id": "new-native",
            "api_type": "astrbot_native",
            "astrbot_provider_id": "vision-test",
            "stream": True,
            "enabled": True,
            "clear_api_keys": True,
        }]})
        assert status == 200, payload
        stored = next(item for item in env_r4[2]["providers"] if item["id"] == "new-native")
        assert stored["astrbot_provider_id"] == "vision-test"
        assert stored["stream"] is True
        on_disk = next(
            item for item in disk_json(env_r4[3])["providers"] if item["id"] == "new-native"
        )
        assert on_disk["astrbot_provider_id"] == "vision-test"
        assert on_disk["stream"] is True
        loaded = {item.id: item for item in load_config(env_r4[2]).providers}
        assert "new-native" in loaded
        assert loaded["new-native"].astrbot_provider_id == "vision-test"

    def test_existing_native_clear_keeps_original_enabled_true_and_false(self, env_r4):
        env_r4[2]["providers"][1]["enabled"] = True
        env_r4[2].save_config()
        for requested in (False, True):
            status, payload = save_r4(env_r4, {"providers": [{
                "id": "native",
                "api_type": "astrbot_native",
                "clear_api_keys": True,
                "enabled": requested,
                "stream": not requested,
                "astrbot_provider_id": "other/provider",
            }]})
            assert status == 200, payload
            stored = env_r4[2]["providers"][1]
            assert stored["enabled"] is True
            assert stored["astrbot_provider_id"] == "cpa/gemini"
            assert stored["stream"] is True
            assert disk_json(env_r4[3])["providers"][1]["enabled"] is True
            assert env_r4[1].store.primary == "main"

    def test_http_to_native_without_clear_keeps_dormant_keys_and_loads(self, env_r4):
        status, payload = save_r4(env_r4, {"providers": [{
            "id": "main",
            "api_type": "astrbot_native",
            "astrbot_provider_id": "vision-test",
            "stream": False,
        }]})
        assert status == 200, payload
        stored = env_r4[2]["providers"][0]
        assert stored["api_type"] == "astrbot_native"
        assert stored["astrbot_provider_id"] == "vision-test"
        assert stored["api_keys"] == ["sk-main", "sk-backup"]
        loaded = {item.id: item for item in load_config(env_r4[2]).providers}
        assert "main" in loaded
        assert loaded["main"].api_keys == ("sk-main", "sk-backup")

    def test_http_clear_control_still_forces_off(self, env_r4):
        status, payload = save_r4(env_r4, {"providers": [{
            "id": "main",
            "api_type": "openai_image",
            "clear_api_keys": True,
            "enabled": True,
        }]})
        assert status == 200, payload
        assert env_r4[2]["providers"][0]["enabled"] is False
        assert env_r4[2]["providers"][0]["api_keys"] == []


# ---------------------------------------------------------------- 配置组
class TestConfigGroups:
    def test_fallback_group_absent_is_kept(self, env):
        status, payload = save(env, {"providers": [{"id": "main", "api_type": "openai_image"}]})
        assert status == 200
        assert env[2]["reference_fallback_config"]["enable"] is False
        assert payload["reference_fallback"]["enable"] is False

    def test_fallback_group_writes_and_clamps(self, env):
        status, payload = save(env, {"reference_fallback": {
            "enable": True, "max_retries_per_node": 9, "caption_max_chars": 999,
            "timeout_seconds": 1, "notify_user": False,
        }})
        assert status == 200, payload
        stored = env[2]["reference_fallback_config"]
        assert stored["enable"] is True
        assert stored["max_retries_per_node"] == 3
        assert stored["caption_max_chars"] == 400
        # 共享降级时长 0..3600：0 = 继承节点超时，1 秒是合法的小值（不再是 5..60）。
        assert stored["timeout_seconds"] == 1
        assert stored["notify_user"] is False
        assert payload["reference_fallback"]["enable"] is True
        assert payload["reference_fallback"]["timeout_seconds"] == 1
        from imago_fusion.integrations.web_api import GROUP_DEFS as _GROUP_DEFS

        timeout_field = next(
            field for field in _GROUP_DEFS["reference_fallback_config"]["fields"]
            if field["key"] == "timeout_seconds"
        )
        assert (timeout_field["min"], timeout_field["max"]) == (0, 3600)
        # 旧键不再被写入，也不会因为被提交而复活。
        for retired in ("max_extra_attempts", "vision_timeout_seconds"):
            assert retired not in stored, retired

    def test_fallback_timeout_zero_means_inherit_node_timeout(self, env):
        status, payload = save(env, {"reference_fallback": {
            "timeout_seconds": 0,
        }})
        assert status == 200, payload
        assert env[2]["reference_fallback_config"]["timeout_seconds"] == 0
        assert payload["reference_fallback"]["timeout_seconds"] == 0

    def test_caption_prompt_round_trips_verbatim(self, env):
        prompt = "只描述画面主体与构图，不写风格评价。"
        status, payload = save(env, {"reference_fallback": {"caption_prompt": prompt}})
        assert status == 200, payload
        assert env[2]["reference_fallback_config"]["caption_prompt"] == prompt
        assert payload["reference_fallback"]["caption_prompt"] == prompt
        # 空白按原文保存，运行期才替换成内置默认（快照不替用户改写内容）。
        status, payload = save(env, {"reference_fallback": {"caption_prompt": "   "}})
        assert status == 200, payload
        assert payload["reference_fallback"]["caption_prompt"] == "   "
        from imago_fusion.core.config import load_config

        builtin = load_config({}).reference_fallback.caption_prompt
        assert load_config(
            {"reference_fallback_config": {"caption_prompt": "   "}}
        ).reference_fallback.caption_prompt == builtin
        assert load_config(
            {"reference_fallback_config": {"caption_prompt": "自定义"}}
        ).reference_fallback.caption_prompt == "自定义"
    def test_fallback_group_invalid_value_warns_and_keeps_old(self, env):
        status, payload = save(env, {"reference_fallback": {"max_retries_per_node": "many"}})
        assert status == 200
        assert env[2]["reference_fallback_config"]["max_retries_per_node"] == 1
        assert any(w["code"] == "param_invalid_value" for w in payload["warnings"])
    def test_group_payload_shape_must_be_object(self, env):
        status, payload = save(env, {"reference_fallback": "on"})
        assert status == 400
        assert payload["error"]["code"] == "invalid_request"

    def test_providers_and_groups_save_in_one_atomic_request(self, env):
        status, payload = save(env, {
            "providers": [{"id": "main", "api_type": "openai_image", "enabled": True}],
            "reference_fallback": {"enable": True, "max_retries_per_node": 2},
        })
        assert status == 200, payload
        assert env[2]["reference_fallback_config"]["enable"] is True
        assert env[2]["reference_fallback_config"]["max_retries_per_node"] == 2
        assert env[2].saved == 1
# ---------------------------------------------------------------- 复审修复回归（t16）
class TestRepairFindings:
    """覆盖 t6 复审 FF-01…FF-10 的前端/接口行为（逐条对应正式报告）。"""

    # FF-01：普通保存不得把“当前生效”误存为“用户已选主节点”。
    def test_unrelated_save_without_primary_keeps_stored_primary(self, env):
        status, payload = save(env, {"providers": [
            {"id": "main", "api_type": "openai_image", "enabled": False},
            {"id": "native", "api_type": "astrbot_native", "enabled": True,
             "astrbot_provider_id": "cpa/gemini"},
        ]})
        assert status == 200
        assert env[1].store.primary == "main"
        assert payload["stored_primary_provider_id"] == "main"
        # 存储主节点已停用 → 当前生效按 fallback_order 落到 native，但存储值不动。
        assert payload["primary_provider_id"] == "native"

    # FF-02：HTTP → native 不得丢弃休眠密钥；切回来仍可用；只有显式 clear 才清空。
    def test_http_to_native_keeps_dormant_keys_and_round_trips(self, env):
        status, _payload = save(env, {"providers": [{
            "id": "main", "api_type": "astrbot_native", "astrbot_provider_id": "cpa/gemini",
        }]})
        assert status == 200
        main = next(item for item in env[2]["providers"] if item["id"] == "main")
        assert main["api_keys"] == ["sk-main", "sk-backup"]
        assert main["stream"] is False

        status, payload = save(env, {"providers": [{"id": "main", "api_type": "openai_image"}]})
        assert status == 200
        main = next(item for item in env[2]["providers"] if item["id"] == "main")
        assert main["api_keys"] == ["sk-main", "sk-backup"]
        state = get_state(env)
        main_state = next(item for item in state["providers"] if item["id"] == "main")
        assert main_state["api_keys_configured"] is True
        assert main_state["complete"] is True

    # FF-03：改名不会“偷走”旧节点密钥；新 ID 只能作为完整的新节点显式新增。
    def test_new_complete_id_is_added_without_stealing_old_keys(self, env):
        status, payload = save(env, {"providers": [{
            "id": "renamed", "api_type": "openai_image",
            "base_url": "https://api.invalid/v2", "api_keys": ["sk-renamed"],
        }]})
        assert status == 200
        ids = [item["id"] for item in env[2]["providers"]]
        assert "main" in ids and "renamed" in ids
        main = next(item for item in env[2]["providers"] if item["id"] == "main")
        assert main["api_keys"] == ["sk-main", "sk-backup"]
        assert any(w["code"] == "new_node_no_key_inheritance" for w in payload["warnings"])
        state = get_state(env)
        assert all("api_keys" not in item for item in state["providers"])

    def test_rename_attempt_without_complete_config_is_rejected(self, env):
        before = copy.deepcopy(dict(env[2]))
        status, payload = save(env, {"providers": [{
            "id": "main-renamed", "api_type": "openai_image",
        }]})
        assert status == 400
        assert payload["error"]["code"] == "node_incomplete"
        assert dict(env[2]) == before

    # FF-04：严格形状 + 字段级拒绝；致命项整单原子。
    def test_invalid_string_fields_are_field_level_rejected(self, env):
        status, payload = save(env, {"providers": [{
            "id": "main", "api_type": "openai_image",
            "thinking": 5, "base_url": 123, "api_keys": 7, "enabled": "maybe", "timeout": "soon",
        }]})
        assert status == 200
        warned = {w["key"] for w in payload["warnings"] if w["code"] == "param_invalid_value"}
        assert {"thinking", "base_url", "api_keys", "enabled", "timeout"} <= warned
        main = next(item for item in env[2]["providers"] if item["id"] == "main")
        assert main["thinking"] == "high"
        assert main["base_url"] == "https://api.invalid/v1"
        assert main["api_keys"] == ["sk-main", "sk-backup"]
        assert main["enabled"] is True
        assert main["timeout"] == 180

    def test_invalid_id_and_api_type_are_fatal_whole_order(self, env):
        before = copy.deepcopy(dict(env[2]))
        status, payload = save(env, {"providers": [{"id": 123, "api_type": "openai_image"}]})
        assert status == 400
        assert payload["error"]["code"] == "invalid_id"
        assert dict(env[2]) == before
        status, payload = save(env, {"providers": [{"id": "main", "api_type": 5}]})
        assert status == 400
        assert payload["error"]["code"] == "invalid_api_type"
        assert dict(env[2]) == before

    def test_later_invalid_node_blocks_whole_save(self, env):
        before = copy.deepcopy(dict(env[2]))
        status, payload = save(env, {"providers": [
            {"id": "main", "api_type": "openai_image", "timeout": 90},
            {"id": "fresh", "api_type": "openai_image", "base_url": "https://api.invalid/2"},
        ]})
        assert status == 400
        assert payload["error"]["field"] == "api_keys"
        assert dict(env[2]) == before

    # FF-05：旧配置里的字符串 "false"/"0" 不能被 bool() 当 true。
    def test_legacy_false_strings_are_not_truthy_in_snapshot(self, env):
        env[2]["providers"][0]["enable_proxy"] = "false"
        env[2]["providers"][1]["stream"] = "false"
        env[2]["providers"][1]["enable_proxy"] = "0"
        state = get_state(env)
        main = next(item for item in state["providers"] if item["id"] == "main")
        native = next(item for item in state["providers"] if item["id"] == "native")
        assert main["enable_proxy"] is False
        assert native["stream"] is False
        assert native["enable_proxy"] is False
        env[2]["providers"][0]["enable_proxy"] = "1"
        main = next(item for item in get_state(env)["providers"] if item["id"] == "main")
        assert main["enable_proxy"] is True

    # FF-06：两份持久化（配置 + 主节点存储）任一步失败都要回滚到保存前。
    def test_store_failure_restores_config_file_and_memory(self, tmp_path):
        cfg_path = tmp_path / "imago_fusion_config.json"
        raw = RawConfig(base_config(), path=cfg_path)
        raw.save_config()
        before_file = cfg_path.read_text(encoding="utf-8")
        before = copy.deepcopy(dict(raw))
        app, plugin = build_app(raw)
        env = (app, plugin, raw)
        plugin.store.fail_next = True
        status, payload = save(env, {
            "providers": [{"id": "main", "api_type": "openai_image", "timeout": 90}],
            "primary_provider_id": "native",
        })
        assert status == 500
        assert payload["error"]["code"] == "primary_store_failed"
        assert payload["error"]["rollback"] == "ok"
        assert cfg_path.read_text(encoding="utf-8") == before_file
        assert dict(raw) == before
        assert plugin.store.primary == "main"
        assert raw["providers"][0]["timeout"] == 180

    def test_config_write_failure_keeps_memory_and_disk(self, tmp_path):
        cfg_path = tmp_path / "imago_fusion_config.json"
        raw = RawConfig(base_config(), path=cfg_path)
        raw.save_config()
        before_file = cfg_path.read_text(encoding="utf-8")
        before = copy.deepcopy(dict(raw))
        app, plugin = build_app(raw)
        env = (app, plugin, raw)
        raw.fail = True
        status, payload = save(env, {"providers": [{
            "id": "main", "api_type": "openai_image", "timeout": 90,
        }]})
        assert status == 500
        assert payload["error"]["code"] == "config_write_failed"
        assert cfg_path.read_text(encoding="utf-8") == before_file
        assert dict(raw) == before

    # FF-09：告警必须说明 xAI quality 实际会透传，不能伪称“不会发送”。
    def test_xai_quality_now_only_arrives_at_call_level(self, env):
        # v1.4.3：quality 不再是「节点参数」，只能由调用级 extra_params 传入；
        # 真实请求构造器必须原样保留它并给出透传说明（不是静默丢弃）。
        from imago_fusion.core.models import GenerationRequest, ProviderConfig
        from imago_fusion.providers.xai_image import XaiImageAdapter

        config = ProviderConfig(
            id="main",
            api_type="xai_image",
            base_url="https://api.invalid/v1",
            api_keys=("sk-main",),
        )
        # 节点级写入一律拒绝。
        status, payload = save(env, {"providers": [{
            "id": "main", "api_type": "xai_image", "custom_params": "quality=high",
        }]})
        assert status == 400
        assert payload["error"]["code"] == "node_params_retired"
        # 调用级仍然生效。
        options = XaiImageAdapter(config)._request_options(
            GenerationRequest(prompt="p", extra_params={"quality": "high"})
        )
        assert options.get("quality") == "high"

    def test_native_node_has_no_param_channel_at_all(self, env):
        # native 节点既不接受节点参数，也没有任何参数下发通道：保留的只有
        # provider 绑定、模型与思考（且思考无承载 → 只保存不发送）。
        status, payload = save(env, {"providers": [{
            "id": "native", "api_type": "astrbot_native", "astrbot_provider_id": "cpa/gemini",
            "thinking": "high",
        }]})
        assert status == 200, payload
        stored = env[2]["providers"][1]
        assert "custom_params" not in stored
        node = next(item for item in payload["providers"] if item["id"] == "native")
        assert node["thinking_carrier"] == "none"
        assert node["base_url"] == ""
        assert any(w["code"] == "thinking_ignored" for w in payload["warnings"])


# ---------------------------------------------------------------- 前端静态契约
class TestWebuiAssets:
    def test_page_manifest_and_containers(self):
        webui = REPO_ROOT / "pages" / "webui"
        assert (webui / "_page.json").exists()
        html = (webui / "index.html").read_text(encoding="utf-8")
        provider_view = html[html.index('id="view-providers"'):html.index('id="view-quotas"')]
        for element_id in ("provider-list", "provider-summary", "provider-warnings"):
            assert f'id="{element_id}"' in provider_view
        assert 'id="settings-panel"' not in provider_view
        settings_view = html[html.index('id="view-settings"'):html.index('id="save-bar"')]
        assert 'id="settings-panel"' in settings_view

    def test_app_js_syntax(self):
        result = subprocess.run(
            ["node", "--check", str(REPO_ROOT / "pages" / "webui" / "app.js")],
            capture_output=True, text=True, check=False,
        )
        assert result.returncode == 0, result.stderr

    def test_app_js_has_no_field_table_copy(self):
        source = (REPO_ROOT / "pages" / "webui" / "app.js").read_text(encoding="utf-8")
        for api_type in ("openai_image", "openai_chat", "gemini_official", "custom_endpoint"):
            assert f"{api_type}:" not in source
        assert "PARAM_FIELDS" not in source

    def test_studio_mobile_drawer_uses_right_edge(self):
        webui = REPO_ROOT / "pages" / "webui"
        html = (webui / "index.html").read_text(encoding="utf-8")
        topbar_right = html[html.index('class="topbar-right"'):html.index('</header>')]
        assert 'id="menu-btn"' in topbar_right
        css = "".join((webui / "style.css").read_text(encoding="utf-8").split())
        mobile = css.split("@media(max-width:820px){", 1)[1].split("@media", 1)[0]
        sidebar_rule = mobile.split(".sidebar{", 1)[1].split("}", 1)[0]
        assert "right:0" in sidebar_rule and "left:auto" in sidebar_rule
        assert "transform:translateX(100%)" in sidebar_rule
        assert ".sidebar.open{transform:translateX(0)}" in mobile

    def test_studio_mobile_grid_and_node_header_stack(self):
        css = "".join((REPO_ROOT / "pages" / "webui" / "style.css").read_text(encoding="utf-8").split())
        tablet = css.split("@media(max-width:1080px){", 1)[1].split("@media", 1)[0]
        assert ".pg-layout,.persona-layout{grid-template-columns:1fr}" in tablet
        mobile = css.split("@media(max-width:820px){", 1)[1].split("@media", 1)[0]
        assert ".grid-2,.grid-3{grid-template-columns:1fr}" in mobile
        assert "flex-direction:column" in mobile.split(".node-head{", 1)[1].split("}", 1)[0]
        assert "border-top:" in mobile.split(".node-actions{", 1)[1].split("}", 1)[0]
        assert "overflow-x:auto" in css  # 宽表自身横滚，不撑破页面

    def test_frozen_catalog_rendering_against_live_legacy_api(self, tmp_path):
        if not JS_TEST.exists():
            pytest.fail("缺少 test/test_webui_v140.js")
        # v1.4.3：catalog 由真实 PageAPI 快照生成后桥接给 Node —— 前端夹具一旦
        # 与后端字段漂移就红，且不再依赖已退役的 core.params.build_catalog()。
        raw = RawConfig(base_config())
        app, _plugin = build_app(raw)
        status, state = request(app)
        assert status == 200
        catalog_file = tmp_path / "catalog.json"
        catalog_file.write_text(json.dumps(state["catalog"], ensure_ascii=False), encoding="utf-8")
        env = dict(os.environ, IMAGO_WEBUI_CATALOG=str(catalog_file))
        result = subprocess.run(
            ["node", str(JS_TEST)], capture_output=True, text=True,
            cwd=str(REPO_ROOT), check=False, env=env,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "桥接" in result.stdout
        assert "全部" in result.stdout


# ---------------------------------------------------------------- v1.4.0 契约（§10.5）
class TestV140Contract:
    """T-P1..T-P5 / T-U3 / T-Y1：实验遮挡整组消失，只剩参考图文字降级。"""

    def test_p1_snapshot_shape(self, env):
        state = get_state(env)
        fallback = state["reference_fallback"]
        assert set(fallback) >= {
            "enable", "max_retries_per_node", "caption_max_chars",
            "caption_prompt", "timeout_seconds", "notify_user",
            "vision_provider_id", "vision_provider_ready",
        }
        assert state["catalog"]["groups"][0]["key"] == "reference_fallback_config"
        for obsolete in ("experimental_reference", "occluder_ready", "dependency_ready"):
            assert obsolete not in state
        for retired in ("max_extra_attempts", "vision_timeout_seconds"):
            assert retired not in fallback, retired

    @pytest.mark.parametrize("raw,expected", [(3, 3), (4, 3), (-1, 0), ("2", 2)])
    def test_p2_save_clamps_retry_budget(self, env, raw, expected):
        status, payload = save(env, {"reference_fallback": {"max_retries_per_node": raw}})
        assert status == 200, payload
        assert env[2]["reference_fallback_config"]["max_retries_per_node"] == expected

    def test_p2_bad_type_is_field_level_reject(self, env):
        before = copy.deepcopy(dict(env[2]))
        status, payload = save(env, {"reference_fallback": {"max_retries_per_node": {"x": 1}}})
        assert status == 200
        assert env[2]["reference_fallback_config"]["max_retries_per_node"] == 1
        assert dict(env[2]) == before
        assert any(w["code"] == "param_invalid_value" for w in payload["warnings"])

    def test_p3_legacy_payload_does_not_revive_experimental_group(self, env_disk):
        status, payload = save(env_disk, {
            "reference_fallback": {"enable": True},
            "experimental_reference": {"enable": True, "occluder_provider_id": "main"},
        })
        assert status == 200, payload
        assert "experimental_reference_config" not in env_disk[2]
        stored = disk_config(env_disk)
        assert "experimental_reference_config" not in stored
        assert "experimental_reference" not in payload
        assert env_disk[2]["reference_fallback_config"]["enable"] is True

    def test_p4_save_failure_rolls_back_memory_and_disk(self, env_disk):
        before_memory = copy.deepcopy(dict(env_disk[2]))
        before_disk = disk_config(env_disk)
        env_disk[2].fail = True
        status, payload = save(env_disk, {"reference_fallback": {"enable": True}})
        assert status != 200
        assert dict(env_disk[2]) == before_memory
        assert disk_config(env_disk) == before_disk
        assert "experimental_reference_config" not in before_memory

    def test_p5_no_experimental_warnings(self, env):
        status, payload = save(env, {
            "providers": [{"id": "main", "api_type": "openai_image", "enabled": True}],
            "reference_fallback": {"enable": True},
        })
        assert status == 200, payload
        codes = {w["code"] for w in payload["warnings"]}
        assert "experimental_without_fallback" not in codes
        assert "occluder_unavailable" not in codes

    def test_u3_snapshot_with_experimental_key_is_ignored(self, env):
        from imago_fusion.integrations.web_api import GROUP_DEFS

        # 旧快照（后端已删组）里多出的键不得被当作组定义，也不得进 payload。
        assert "experimental_reference_config" not in GROUP_DEFS
        assert set(GROUP_DEFS) == {
            "reference_fallback_config", "reference_compress_config", "baidu_config", "task_config",
        }
        status, payload = save(env, {"providers": [], "experimental_reference": {"enable": True}})
        assert status == 200, payload
        assert "experimental_reference" not in payload

    def test_y1_schema_group_defs_and_webui_stay_in_sync(self):
        from imago_fusion.integrations.web_api import GROUP_DEFS

        schema = json.loads((REPO_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        definition = GROUP_DEFS["reference_fallback_config"]
        schema_keys = set(schema["reference_fallback_config"]["items"])
        assert schema_keys == {field["key"] for field in definition["fields"]}
        assert schema_keys == {
            "enable", "max_retries_per_node", "caption_max_chars",
            "caption_prompt", "timeout_seconds", "notify_user",
        }
        # 旧的 enhance_config / upscale_config 已由 baidu_config 合并取代。
        assert set(schema) == {
            "log_with_bot_id", "providers", "optimizer_config", "quota_config",
            "task_config", "persona_config", "storage_config", "reference_fallback_config",
            "reference_compress_config", "baidu_config", "proxy_url", "template_override",
        }
        for retired in ("enhance_config", "upscale_config"):
            assert retired not in schema, retired
        # 边界只在两处：schema 的 default 与 web_api 的 min/max。
        items = schema["reference_fallback_config"]["items"]
        assert items["max_retries_per_node"]["default"] == 1
        # ★caption_prompt 的 Schema 初值就是内置默认识图提示词；GROUP_DEFS 让输入框
        # 留空显示占位符，两者等价：留空的运行期语义就是「用这条默认」。
        caption_field = next(
            field for field in definition["fields"] if field["key"] == "caption_prompt"
        )
        assert caption_field["default"] == ""
        assert items["caption_prompt"]["default"] == caption_field["default_prompt"]
        assert items["timeout_seconds"]["default"] == 0
        by_key = {field["key"]: field for field in definition["fields"]}
        assert (by_key["max_retries_per_node"]["min"], by_key["max_retries_per_node"]["max"]) == (0, 3)
        assert (by_key["caption_max_chars"]["min"], by_key["caption_max_chars"]["max"]) == (80, 400)
        # 共享降级时长：0 = 继承节点超时，上界 3600（与 core.config 的 clamp 一致）。
        assert (by_key["timeout_seconds"]["min"], by_key["timeout_seconds"]["max"]) == (0, 3600)
        # 节点级高级参数不得回到 Schema 的节点模板里。
        assert "custom_params" not in schema["providers"]["templates"]["provider"]["items"]
        app_js = (REPO_ROOT / "pages" / "webui" / "app.js").read_text(encoding="utf-8")
        # 文案里可以出现「custom_params 已退役」，但不得留下任何读写通道：
        # 控件、载荷键、解析函数、参数模式一律不存在。
        for obsolete in ("experimental", "occluder", "occlusion", "max_extra_attempts", "遮挡",
                         'data-field="custom_params"', "custom_params:", "param_mode",
                         "data-param=", "param_errors", "PARAM_FIELDS"):
            assert obsolete not in app_js, obsolete
