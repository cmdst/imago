"""IMAGO·FUSION v1.4.3 双配置面与节点协议回归。

覆盖 t6 契约的四条验收：

1. **七种协议只翻译标签**：Web 目录（``_catalog``）给出稳定英文 ID、中文
   显示名与默认地址；旧 ID 原样可读可写；每种适配器的请求路径/请求体仍按
   各自协议发送。
2. **两套配置面同形**：``GROUP_DEFS`` 与 ``_conf_schema.json`` 的三组键一一
   对应（百度单凭据 + 双布尔、降级独立提示词、退役键缺席、MB 小数、像素上限
   不外露）；保存再回读不截断小数、不因掩码清空 Key。
3. **节点参数全链路退役**：目录/快照/保存/适配器都不再有 ``custom_params``；
   旧页面提交非空节点参数被 400 拒绝（整单零写入），提交空值或不提交仍可保存；
   适配器源码里再无 ``custom_params``/``parse_custom_params``/``node_params``。
4. **地址联动与换域保护**：新建缺地址按协议默认补齐；仅「空地址」或「未手改
   的上一协议默认值」会被回填；手填地址/代理地址保留；native 不填地址、custom
   不猜地址；换目标主机而没提交新 Key 时整单拒绝。

所有下游调用都是假的：``FakeSession`` 只记录 ``session.post`` 的入参并回一份
最小响应；没有任何网络、计费或真实密钥。
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
from pathlib import Path
from unittest import mock

import pytest
from quart import Quart

from imago_fusion.core.models import (
    DEFAULT_FALLBACK_CAPTION_PROMPT,
    GenerationRequest,
    ImageInput,
    ProviderConfig,
)
from imago_fusion.core.params import THINKING_VALUES
from imago_fusion.core.provider_defaults import PROVIDER_TYPE_DEFAULTS
from imago_fusion.integrations.web_api import (
    GROUP_DEFS,
    MASKED_SECRET,
    PROVIDER_FIELDS,
    RETIRED_GROUP_KEYS,
    RETIRED_PROVIDER_FIELDS,
    PageAPI,
)
from imago_fusion.providers import ADAPTERS

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = REPO_ROOT / "_conf_schema.json"
PROVIDERS_DIR = REPO_ROOT / "providers"

# 契约 §（t1 第 8 项）冻结：稳定 ID → 中文显示名 / 默认地址。
EXPECTED_LABELS = {
    "openai_image": "OpenAI 图像接口",
    "openai_chat": "OpenAI 对话接口",
    "gemini_official": "Gemini 官方接口",
    "dashscope_multimodal": "百炼多模态接口",
    "custom_endpoint": "自定义 JSON 接口",
    "astrbot_native": "AstrBot 原生服务",
    "xai_image": "xAI 图像接口",
}

EXPECTED_DEFAULTS = {
    "openai_image": "https://api.openai.com/v1",
    "openai_chat": "https://api.openai.com/v1",
    "gemini_official": "https://generativelanguage.googleapis.com/v1beta",
    "dashscope_multimodal": (
        "https://dashscope.aliyuncs.com/api/v1/services/aigc/"
        "multimodal-generation/generation"
    ),
    "custom_endpoint": "",
    "astrbot_native": "",
    "xai_image": "https://api.x.ai/v1",
}

# 1×1 PNG（只用于让适配器把假响应解成一张图）。
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=="
)
PNG_B64 = base64.b64encode(PNG_BYTES).decode("ascii")


# ---------------------------------------------------------------- 假传输
class FakeResponse:
    def __init__(self, payload, status: int = 200):
        self._payload = payload
        self.status = status

    async def json(self, content_type=None):  # noqa: ARG002 - 适配器签名
        return self._payload

    async def text(self) -> str:
        return json.dumps(self._payload, ensure_ascii=False)


class _FakePost:
    def __init__(self, response: FakeResponse):
        self._response = response

    async def __aenter__(self) -> FakeResponse:
        return self._response

    async def __aexit__(self, *exc) -> bool:  # noqa: ANN002
        return False


class FakeSession:
    """只记录出站请求；不建连接、不解析真实响应。"""

    def __init__(self, payload=None, status: int = 200):
        self.calls: list[dict] = []
        self.error: Exception | None = None
        self._payload = {} if payload is None else payload
        self._status = status

    def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        return _FakePost(FakeResponse(self._payload, self._status))

    @property
    def last(self) -> dict:
        assert self.calls, f"适配器没有发出任何请求（运行期异常：{self.error!r}）"
        return self.calls[-1]


def make_config(api_type: str, **overrides) -> ProviderConfig:
    defaults = {
        "openai_image": ("https://api.openai.com/v1", "gpt-image-1"),
        "openai_chat": ("https://api.openai.com/v1", "gpt-4o"),
        "gemini_official": (
            "https://generativelanguage.googleapis.com/v1beta",
            "gemini-3.1-flash-lite-image",
        ),
        "dashscope_multimodal": (
            "https://dashscope.aliyuncs.com/api/v1/services/aigc/"
            "multimodal-generation/generation",
            "qwen-image",
        ),
        "custom_endpoint": ("https://custom.invalid/generate", "custom-model"),
        "astrbot_native": ("", "provider-owned"),
        "xai_image": ("https://api.x.ai/v1", "grok-2-image"),
    }
    base_url, model = defaults[api_type]
    payload = {
        "id": f"node_{api_type}",
        "api_type": api_type,
        "base_url": base_url,
        "api_keys": ("AK_TEST",),
        "model": model,
        "default_size": "1024x1024",
        "thinking": "",
    }
    payload.update(overrides)
    config = ProviderConfig(**payload)
    # v1.4.3 之后 ``ProviderConfig.custom_params`` 可能已被删除（t7 清理）。
    # 有该字段时故意塞进最容易被误用的原文，用来证明适配器再也读不到它。
    if hasattr(config, "custom_params"):
        object.__setattr__(config, "custom_params", "size=64x64\nquality=max")
    return config


def run_adapter(api_type: str, request: GenerationRequest, *, config=None, payload=None):
    session = FakeSession(payload)
    config = config or make_config(api_type)
    adapter = ADAPTERS[api_type](config, context=object())
    # 结果解析不是本文件的重点（且不同协议返回结构不同）：只要请求真的发出了。
    # 异常不吞掉现场：记到 session 上，断言失败时能直接看到真实原因。
    try:
        asyncio.run(adapter.generate(session, request, "AK_TEST"))
    except Exception as exc:  # noqa: BLE001 - 假传输只关心有没有出站请求
        session.error = exc
    return session


# ---------------------------------------------------------------- Web 夹具
class RawConfig(dict):
    """模拟 AstrBot 配置对象：dict + save_config()（可注入写盘失败）。"""

    def __init__(self, data):
        super().__init__(copy.deepcopy(data))
        self.saved = 0
        self.fail = False
        # R9：按次数注入失败，用来区分「只失败一次（补偿可成）」与「补偿也失败」。
        self.fail_times = 0

    def save_config(self):
        if self.fail:
            raise RuntimeError("disk full")
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("disk full")
        self.saved += 1


class Store:
    def __init__(self, primary="main"):
        self.primary = primary

    def get_primary_provider_id(self):
        return self.primary

    def set_primary_provider_id(self, value):
        self.primary = value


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
    def __init__(self, raw, primary="main"):
        self.raw_config = raw
        self.store = Store(primary)
        self.context = Context()

    async def list_persona_ids(self):
        return []


def node(**overrides) -> dict:
    base = {
        "id": "main",
        "api_type": "openai_image",
        "enabled": True,
        "base_url": "https://api.invalid/v1",
        "api_keys": ["sk-main"],
        "astrbot_provider_id": "",
        "stream": False,
        "enable_proxy": False,
        "fallback_order": 0,
        "model": "gpt-image-1",
        "reference_image_limit": 3,
        "available_models": [],
        "default_size": "1024x1024",
        "timeout": 180,
        "thinking": "high",
    }
    base.update(overrides)
    return base


def node_keep_keys(**overrides) -> dict:
    """提交节点时**不带** api_keys：按三态语义等于「沿用已保存的密钥」。"""
    payload = node(**overrides)
    payload.pop("api_keys")
    return payload


def base_config() -> dict:
    return {
        "providers": [node()],
        "optimizer_config": {
            "optimizer_provider_id": "",
            "vision_provider_id": "",
            "optimizer_prompt": "",
        },
        "quota_config": {"default_policy": {}, "rows": {}},
        "task_config": {"llm_caption": True, "llm_caption_pregen": False},
        "storage_config": {"max_image_mb": 10},
        "reference_fallback_config": {
            "enable": False,
            "max_retries_per_node": 1,
            "caption_max_chars": 200,
            "caption_prompt": "",
            "timeout_seconds": 0,
            "notify_user": True,
        },
        "reference_compress_config": {
            "enable": True,
            "max_edge": 1536,
            "jpeg_quality": 85,
            "keep_alpha": False,
            "target_mb": 0.125,
            "min_mb": 0.03125,
        },
        "baidu_config": {
            "api_key": "",
            "secret_key": "",
            "enable_enhance": False,
            "enable_upscale": False,
            "timeout_seconds": 20,
            "enable_proxy": False,
            "max_image_mb": 10,
        },
        "proxy_url": "",
        "template_override": False,
    }


def build_app(raw, plugin=None):
    api = PageAPI(plugin if plugin is not None else Plugin(raw))
    app = Quart(__name__)
    app.add_url_rule("/imago_fusion/providers", "providers", api.providers, methods=["GET"])
    app.add_url_rule(
        "/imago_fusion/providers/save", "save_providers", api.save_providers, methods=["POST"]
    )
    return app


def request(app, method="GET", body=None):
    async def run():
        async with app.test_client() as client:
            response = (
                await client.get("/imago_fusion/providers")
                if method == "GET"
                else await client.post("/imago_fusion/providers/save", json=body)
            )
        return response.status_code, await response.get_json()

    return asyncio.run(run())


@pytest.fixture()
def env():
    raw = RawConfig(base_config())
    return build_app(raw), raw


def snapshot(app) -> dict:
    status, body = request(app)
    assert status == 200
    return body["data"]


def save(app, payload):
    status, body = request(app, "POST", payload)
    return status, body


def warnings_of(payload, code: str) -> list[dict]:
    return [item for item in payload.get("warnings", []) if item.get("code") == code]


# ---------------------------------------------------------------- 1. 目录
def test_catalog_keeps_seven_stable_ids_with_chinese_labels(env):
    app, _raw = env
    catalog = snapshot(app)["catalog"]

    assert catalog["version"] == 2
    values = [entry["value"] for entry in catalog["api_types"]]
    assert values == [item.api_type for item in PROVIDER_TYPE_DEFAULTS]
    assert set(values) == set(EXPECTED_LABELS)
    for entry in catalog["api_types"]:
        assert entry["label"] == EXPECTED_LABELS[entry["value"]]
        # 只翻译标签：值仍是稳定英文 ID，没有另造本地化键。
        assert entry["value"].isascii()


def test_catalog_default_addresses_and_requirements(env):
    app, _raw = env
    entries = {entry["value"]: entry for entry in snapshot(app)["catalog"]["api_types"]}

    for api_type, expected in EXPECTED_DEFAULTS.items():
        assert entries[api_type]["default_base_url"] == expected

    assert entries["openai_image"]["requires_base_url"] is True
    assert entries["openai_image"]["requires_api_keys"] is True
    assert entries["astrbot_native"]["requires_base_url"] is False
    assert entries["astrbot_native"]["requires_api_keys"] is False
    assert entries["astrbot_native"]["requires_provider_id"] is True
    # custom_endpoint 要有地址但**没有默认值**：插件不猜。
    assert entries["custom_endpoint"]["requires_base_url"] is True
    assert entries["custom_endpoint"]["default_base_url"] == ""


def test_catalog_exposes_only_thinking_carriers_not_node_params(env):
    app, _raw = env
    catalog = snapshot(app)["catalog"]

    carriers = {entry["value"]: entry["thinking"] for entry in catalog["api_types"]}
    assert carriers == {
        "openai_image": "complexity",
        "openai_chat": "reasoning_effort",
        "gemini_official": "thinking_level",
        "dashscope_multimodal": "none",
        "custom_endpoint": "none",
        "astrbot_native": "none",
        "xai_image": "none",
    }
    assert catalog["thinking_values"] == list(THINKING_VALUES)
    text = json.dumps(catalog, ensure_ascii=False)
    for retired in ("custom_params", "param_mode", "param_errors", "parse_custom_params"):
        assert retired not in text


# ------------------------------------------------------- 2. 两套配置面同形
def _schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8-sig"))


@pytest.mark.parametrize(
    "group", ["reference_fallback_config", "reference_compress_config", "baidu_config"]
)
def test_group_defs_match_schema_keys(group):
    schema = _schema()
    declared = {field["key"] for field in GROUP_DEFS[group]["fields"]}

    schema_only = {"enable_color_enhance", "enable_contrast_enhance", "enable_dehaze"} if group == "baidu_config" else set()
    assert declared.isdisjoint(schema_only)
    assert declared | schema_only == set(schema[group]["items"])
    for switch in schema_only:
        assert schema[group]["items"][switch]["default"] is False
    assert len(declared) == len(GROUP_DEFS[group]["fields"])
    assert not (declared & RETIRED_GROUP_KEYS[group])


def test_retired_group_keys_are_not_declared_anywhere():
    text = json.dumps(
        {name: definition["fields"] for name, definition in GROUP_DEFS.items()},
        ensure_ascii=False,
    )
    for retired in ("vision_timeout_seconds", "target_kb", "min_bytes", "max_pixels"):
        assert retired not in text
    assert RETIRED_GROUP_KEYS["reference_compress_config"] == {"target_kb", "min_bytes", "max_pixels"}
    assert "vision_timeout_seconds" in RETIRED_GROUP_KEYS["reference_fallback_config"]


def test_schema_has_no_node_params_and_matches_provider_fields():
    schema = _schema()
    items = schema["providers"]["templates"]["provider"]["items"]

    assert "custom_params" not in items
    assert set(items) == set(PROVIDER_FIELDS) - RETIRED_PROVIDER_FIELDS
    assert items["api_type"]["options"] == [item.api_type for item in PROVIDER_TYPE_DEFAULTS]
    # 宿主支持 labels 元数据（只翻译显示名），但没有跨兄弟字段联动：
    # labels 与 options 同序同长只是展示映射，不含任何地址回填钩子。
    assert len(items["api_type"]["labels"]) == len(items["api_type"]["options"])
    assert not any(
        key in items["api_type"] for key in ("depends_on", "extra_control", "on_change", "backfill")
    )


def test_caption_prompt_default_is_shared_with_runtime():
    schema = _schema()
    field = next(
        item for item in GROUP_DEFS["reference_fallback_config"]["fields"] if item["key"] == "caption_prompt"
    )

    # 面板留空 ⇒ 存空串 ⇒ 运行时回落插件内置专用提示词（B 不读它）。
    assert field["default"] == ""
    assert field["default_prompt"] == DEFAULT_FALLBACK_CAPTION_PROMPT
    assert schema["reference_fallback_config"]["items"]["caption_prompt"]["default"] == (
        DEFAULT_FALLBACK_CAPTION_PROMPT
    )


def test_baidu_group_is_single_pair_with_two_switches():
    fields = {item["key"]: item for item in GROUP_DEFS["baidu_config"]["fields"]}

    assert set(fields) == {
        "api_key",
        "secret_key",
        "enable_enhance",
        "enable_upscale",
        "timeout_seconds",
        "enable_proxy",
        "max_image_mb",
    }
    assert fields["api_key"]["secret"] is True
    assert fields["secret_key"]["secret"] is True
    assert fields["enable_enhance"]["default"] is False
    assert fields["enable_upscale"]["default"] is False


# ------------------------------------------------------- 3. 快照与凭据
def test_snapshot_masks_baidu_secrets_and_derives_shared_mb(env):
    raw = RawConfig(base_config())
    raw["baidu_config"].update(
        {"api_key": "AK_REAL", "secret_key": "SK_REAL", "enable_enhance": True, "max_image_mb": 7}
    )
    app = build_app(raw)

    status, body = request(app)
    assert status == 200
    baidu = body["data"]["baidu"]

    assert baidu["api_key"] == MASKED_SECRET
    assert baidu["secret_key"] == MASKED_SECRET
    assert baidu["api_key_configured"] is True
    assert baidu["secret_key_configured"] is True
    assert baidu["shared_image_mb"] == 7
    assert baidu["enhance_image_mb"] == 7
    assert baidu["upscale_image_mb"] == 4
    text = json.dumps(body, ensure_ascii=False)
    assert "AK_REAL" not in text and "SK_REAL" not in text


def test_snapshot_keeps_decimal_mb_and_drops_retired_keys(env):
    raw = RawConfig(base_config())
    raw["reference_compress_config"].update(
        {
            "target_mb": 0.0625,
            "min_mb": 0.0,
            "target_kb": 128,
            "min_bytes": 32768,
            "max_pixels": 40000000,
        }
    )
    raw["reference_fallback_config"]["vision_timeout_seconds"] = 20
    app = build_app(raw)

    compress = snapshot(app)["reference_compress"]
    fallback = snapshot(app)["reference_fallback"]

    assert compress["target_mb"] == 0.0625
    assert isinstance(compress["target_mb"], float)
    assert compress["min_mb"] == 0.0
    assert "target_kb" not in compress and "min_bytes" not in compress
    assert "max_pixels" not in compress
    assert "vision_timeout_seconds" not in fallback
    assert fallback["timeout_seconds"] == 0


def test_snapshot_has_no_node_param_surface(env):
    raw = RawConfig(base_config())
    raw["providers"][0]["custom_params"] = "size=640x640"
    raw["providers"][0]["legacy_note"] = "keep-me"
    app = build_app(raw)

    data = snapshot(app)
    entry = data["providers"][0]

    assert entry["label"] == "OpenAI 图像接口"
    assert entry["default_base_url"] == "https://api.openai.com/v1"
    for retired in ("custom_params", "params", "param_errors", "param_mode", "capabilities"):
        assert retired not in entry
    text = json.dumps(data, ensure_ascii=False)
    assert "size=640x640" not in text


# ------------------------------------------------------- 4. 节点参数退役
def test_save_rejects_non_empty_node_params(env):
    app, raw = env
    payload = {"providers": [node(custom_params="size=640x640")]}

    status, body = save(app, payload)

    assert status == 400
    assert body["error"]["code"] == "node_params_retired"
    assert body["error"]["field"] == "custom_params"
    assert raw.saved == 0
    assert "custom_params" not in raw["providers"][0]


def test_old_page_can_still_save_without_node_params(env):
    app, raw = env
    raw["providers"][0]["custom_params"] = "size=640x640"
    payload = {"providers": [node(custom_params="")]}

    status, _body = save(app, payload)

    assert status == 200
    # 旧页面交回空串（或干脆不提交）都算“没有这个字段”，但退役原值绝不写回。
    assert "custom_params" not in raw["providers"][0]


def test_unknown_keys_survive_but_retired_keys_do_not(env):
    app, raw = env
    raw["providers"][0]["legacy_note"] = {"keep": True}
    raw["providers"][0]["custom_params"] = "size=640x640"

    status, _body = save(app, {"providers": [node()]})

    assert status == 200
    stored = raw["providers"][0]
    assert stored["legacy_note"] == {"keep": True}
    assert "custom_params" not in stored


def test_adapters_no_longer_reference_node_params():
    for path in sorted(PROVIDERS_DIR.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        for token in (
            "config.custom_params",
            "parse_custom_params(",
            "node_params(",
            "log_param_errors(",
        ):
            assert token not in source, f"{path.name} 仍调用 {token}"


def test_node_params_feature_is_gone_from_core_params():
    source = (REPO_ROOT / "core" / "params.py").read_text(encoding="utf-8")
    for token in ("parse_custom_params", "PARAM_FIELDS", "API_TYPE_META", "build_catalog"):
        assert token not in source


# ------------------------------------------------------- 5. 地址联动 / 换域
def test_new_node_without_address_gets_protocol_default(env):
    app, raw = env
    payload = {
        "providers": [
            node(id="fresh", api_type="gemini_official", base_url="", api_keys=["sk-new"], model="m")
        ]
    }

    status, body = save(app, payload)

    assert status == 200
    stored = next(item for item in raw["providers"] if item["id"] == "fresh")
    assert stored["base_url"] == EXPECTED_DEFAULTS["gemini_official"]
    assert warnings_of(body, "base_url_default_applied")


def test_custom_address_is_never_rewritten(env):
    app, raw = env
    payload = {
        "providers": [
            node(
                id="fresh",
                api_type="gemini_official",
                base_url="https://proxy.invalid/gemini",
                api_keys=["sk-new"],
            )
        ]
    }

    status, _body = save(app, payload)

    assert status == 200
    stored = next(item for item in raw["providers"] if item["id"] == "fresh")
    assert stored["base_url"] == "https://proxy.invalid/gemini"


def test_custom_endpoint_without_address_is_rejected_not_guessed(env):
    app, raw = env
    payload = {"providers": [node(id="fresh", api_type="custom_endpoint", base_url="", api_keys=["k"])]}

    status, body = save(app, payload)

    assert status == 400
    assert body["error"]["code"] == "node_incomplete"
    assert body["error"]["field"] == "base_url"
    assert raw.saved == 0


def test_untouched_default_follows_type_switch_only_with_new_keys(env):
    """地址仍是上一协议默认值 + 换到另一个主机 ⇒ 必须重填 Key（否则整单拒绝）。"""
    app, raw = env
    raw["providers"][0].update(
        {"base_url": EXPECTED_DEFAULTS["openai_image"], "api_keys": ["sk-old"]}
    )

    # ① 不提交 Key：拒绝，且配置一字未动。
    status, body = save(app, {"providers": [node_keep_keys(api_type="gemini_official", base_url="")]})
    assert status == 400
    assert body["error"]["code"] == "cross_host_requires_keys"
    assert raw["providers"][0]["base_url"] == EXPECTED_DEFAULTS["openai_image"]
    assert raw["providers"][0]["api_keys"] == ["sk-old"]

    # ② 提交新 Key（地址留空）：按新协议默认值补齐，Key 整体替换。
    status, body = save(
        app,
        {"providers": [node(api_type="gemini_official", base_url="", api_keys=["sk-new"])]},
    )
    assert status == 200
    assert raw["providers"][0]["base_url"] == EXPECTED_DEFAULTS["gemini_official"]
    assert raw["providers"][0]["api_keys"] == ["sk-new"]
    assert warnings_of(body, "base_url_default_applied")


def test_cross_host_save_with_reused_old_key_is_rejected(tmp_path):
    """换域但提交的仍是旧主机用过的 Key：插件页拒绝，不能自己给自己"授权"。"""
    from imago_fusion.core.credential_binding import CredentialBindings

    raw = RawConfig(base_config())
    plugin = Plugin(raw)
    plugin.bindings = CredentialBindings(tmp_path)
    assert plugin.bindings.remember("main", "https://api.invalid/v1", ("sk-main",)) == (True, "")
    app = build_app(raw, plugin)

    # ① 多 Key 换序、仍是旧凭据：整单拒绝，配置一字未动。
    status, body = save(
        app,
        {
            "providers": [
                node(base_url="https://api.invalid/v1", api_keys=["sk-main", "sk-extra"])
            ]
        },
    )
    assert status == 200  # 同主机加一把新 Key 不算换域

    status, body = save(
        app,
        {
            "providers": [
                node(base_url="https://other.invalid/v1", api_keys=["sk-main", "sk-extra"])
            ]
        },
    )
    assert status == 400
    assert body["error"]["code"] == "cross_host_requires_keys"
    assert body["error"]["field"] == "api_keys"
    assert plugin.bindings.entries["main"]["origin"] == "https://api.invalid:443"

    # ② 真正的新凭据才放行，并重绑到新主机。
    status, _body = save(
        app,
        {"providers": [node(base_url="https://other.invalid/v1", api_keys=["sk-brand-new"])]},
    )
    assert status == 200
    assert plugin.bindings.entries["main"]["origin"] == "https://other.invalid:443"


def test_unchanged_node_rows_never_register_or_activate_anything(tmp_path):
    """R7-F1b：页面上只改了别的东西（节点行逐字段未变）不得登记、也不得激活旧提案。"""
    from imago_fusion.core import credential_binding as binding_module
    from imago_fusion.core.credential_binding import (
        BINDING_FILE,
        REASON_ORIGIN_CHANGED,
        REASON_UNPERSISTED,
        REASON_UNREGISTERED,
        CredentialBindings,
    )

    raw = RawConfig(base_config())
    plugin = Plugin(raw)
    plugin.bindings = CredentialBindings(tmp_path)
    app = build_app(raw, plugin)

    # ① 未登记的节点：整表原样保存一次也不会被当成"首次登记"。
    status, body = save(app, {"providers": [node_keep_keys()]})
    assert status == 200
    assert not warnings_of(body, REASON_UNREGISTERED)
    assert not (tmp_path / BINDING_FILE).exists()

    # ② 已有可信绑定后，提交新址+新 Key 但写盘失败：如实报告，不静默吞掉。
    assert plugin.bindings.remember("main", "https://api.invalid/v1", ("sk-main",)) == (True, "")
    before = (tmp_path / BINDING_FILE).read_bytes()
    with mock.patch.object(
        binding_module.tempfile, "mkstemp", side_effect=PermissionError("read-only file system")
    ):
        status, body = save(
            app,
            {"providers": [node(base_url="https://other.invalid/v1", api_keys=["sk-brand-new"])]},
        )
    assert status == 200
    assert warnings_of(body, REASON_UNPERSISTED)
    assert (tmp_path / BINDING_FILE).read_bytes() == before

    # ③ 再保存一次"什么都没改"的整表（节点行未提交 Key、地址仍是已保存的那个）：
    #    不得把失败提案补写进去。
    status, _body = save(
        app, {"providers": [node_keep_keys(base_url="https://other.invalid/v1")]}
    )
    assert status == 200
    assert (tmp_path / BINDING_FILE).read_bytes() == before
    probe = CredentialBindings(tmp_path)
    assert probe.check(
        ProviderConfig("main", "openai_image", "https://other.invalid/v1", ("sk-brand-new",))
    ) == (False, REASON_ORIGIN_CHANGED)
    assert probe.check(
        ProviderConfig("main", "openai_image", "https://api.invalid/v1", ("sk-main",))
    ) == (True, "")

    # ④ 写能力恢复后，只有显式提交该节点才真正登记。
    status, _body = save(
        app, {"providers": [node(base_url="https://other.invalid/v1", api_keys=["sk-brand-new"])]}
    )
    assert status == 200
    assert CredentialBindings(tmp_path).check(
        ProviderConfig("main", "openai_image", "https://other.invalid/v1", ("sk-brand-new",))
    ) == (True, "")


def test_masked_key_placeholder_is_not_a_submission(tmp_path):
    """页面回显的是固定占位符：原样回传既不算重填 Key，也不能用来授权换域。"""
    from imago_fusion.core.credential_binding import BINDING_FILE, CredentialBindings

    raw = RawConfig(base_config())
    plugin = Plugin(raw)
    plugin.bindings = CredentialBindings(tmp_path)
    app = build_app(raw, plugin)

    # 同主机回传占位符：保留已保存的 Key，不登记假凭据。
    status, _body = save(
        app, {"providers": [node(base_url="https://api.invalid/v1", api_keys=[MASKED_SECRET])]}
    )
    assert status == 200
    assert raw["providers"][0]["api_keys"] == ["sk-main"]
    assert not (tmp_path / BINDING_FILE).exists()

    # 换域 + 只有占位符：必须按"没提交 Key"拒绝。
    status, body = save(
        app, {"providers": [node(base_url="https://other.invalid/v1", api_keys=[MASKED_SECRET])]}
    )
    assert status == 400
    assert body["error"]["code"] == "cross_host_requires_keys"
    assert raw["providers"][0]["base_url"] == "https://api.invalid/v1"


def test_failed_registration_is_reported_and_later_reload_cannot_authorize(tmp_path):
    """R7-F1a：首绑没写成 ⇒ 之后普通重载也不能把当前地址当成授权。"""
    from imago_fusion.core import credential_binding as binding_module
    from imago_fusion.core.credential_binding import (
        BINDING_FILE,
        REASON_UNPERSISTED,
        REASON_UNREGISTERED,
        CredentialBindings,
    )

    raw = RawConfig(base_config())
    plugin = Plugin(raw)
    plugin.bindings = CredentialBindings(tmp_path)
    app = build_app(raw, plugin)

    with mock.patch.object(
        binding_module.tempfile, "mkstemp", side_effect=PermissionError("read-only file system")
    ):
        status, body = save(app, {"providers": [node()]})
    assert status == 200
    assert warnings_of(body, REASON_UNPERSISTED)
    assert not (tmp_path / BINDING_FILE).exists()

    # 恢复可写 + 宿主把地址改走 + 普通重载：只读复核，不自动固定。
    raw["providers"][0]["base_url"] = "https://other.invalid/v1"
    assert CredentialBindings(tmp_path).check(
        ProviderConfig("main", "openai_image", "https://other.invalid/v1", ("sk-main",))
    ) == (False, REASON_UNREGISTERED)
    assert not (tmp_path / BINDING_FILE).exists()


def test_untouched_default_address_follows_protocol_change(env):
    """页面只换了协议、地址仍是上一协议默认值（＝没人手改过）⇒ 跟到新默认值。"""
    app, raw = env
    raw["providers"][0].update(
        {"base_url": EXPECTED_DEFAULTS["openai_image"], "api_keys": ["sk-old"]}
    )

    status, body = save(
        app,
        {
            "providers": [
                node(
                    api_type="gemini_official",
                    base_url=EXPECTED_DEFAULTS["openai_image"],
                    api_keys=["sk-new"],
                )
            ]
        },
    )

    assert status == 200
    assert raw["providers"][0]["base_url"] == EXPECTED_DEFAULTS["gemini_official"]
    assert warnings_of(body, "base_url_default_followed")


def test_same_host_type_switch_keeps_keys_and_address(env):
    app, raw = env
    raw["providers"][0].update(
        {"base_url": EXPECTED_DEFAULTS["openai_image"], "api_keys": ["sk-old"]}
    )

    status, _body = save(app, {"providers": [node_keep_keys(api_type="openai_chat", base_url="")]})

    assert status == 200
    assert raw["providers"][0]["base_url"] == EXPECTED_DEFAULTS["openai_image"]
    assert raw["providers"][0]["api_keys"] == ["sk-old"]


def test_manual_address_survives_type_switch(env):
    app, raw = env
    raw["providers"][0].update(
        {"base_url": "https://relay.invalid/v1", "api_keys": ["sk-old"]}
    )

    status, _body = save(
        app,
        {"providers": [node_keep_keys(api_type="openai_chat", base_url="https://relay.invalid/v1")]},
    )

    assert status == 200
    assert raw["providers"][0]["base_url"] == "https://relay.invalid/v1"
    assert raw["providers"][0]["api_keys"] == ["sk-old"]


def test_native_node_needs_provider_not_address(env):
    app, raw = env
    payload = {
        "providers": [
            node(
                id="native",
                api_type="astrbot_native",
                base_url="",
                api_keys=[],
                astrbot_provider_id="cpa_Gemini/web-gemini-image",
            )
        ]
    }

    status, _body = save(app, payload)

    assert status == 200
    stored = next(item for item in raw["providers"] if item["id"] == "native")
    assert stored["base_url"] == ""
    assert stored["api_keys"] == []
    assert stored["astrbot_provider_id"] == "cpa_Gemini/web-gemini-image"


def test_native_node_without_provider_is_rejected(env):
    app, raw = env
    payload = {"providers": [node(id="native", api_type="astrbot_native", base_url="", api_keys=[])]}

    status, body = save(app, payload)

    assert status == 400
    assert body["error"]["code"] == "native_missing_provider"
    assert raw.saved == 0


def test_proxy_address_is_preserved_verbatim(env):
    app, raw = env
    payload = {"providers": [node(base_url="http://127.0.0.1:8317/v1", enable_proxy=True)]}

    status, _body = save(app, payload)

    assert status == 200
    assert raw["providers"][0]["base_url"] == "http://127.0.0.1:8317/v1"
    assert raw["providers"][0]["enable_proxy"] is True


# ------------------------------------------------------- 6. 百度凭据三态
def _baidu_payload(**overrides) -> dict:
    payload = {
        "baidu": {
            "enable_enhance": True,
            "enable_upscale": False,
            "timeout_seconds": 30,
            "enable_proxy": False,
            "max_image_mb": 7,
            "api_key": MASKED_SECRET,
            "secret_key": MASKED_SECRET,
        }
    }
    payload["baidu"].update(overrides)
    return payload


def test_baidu_mask_round_trip_keeps_stored_keys(env):
    app, raw = env
    raw["baidu_config"].update({"api_key": "AK_REAL", "secret_key": "SK_REAL"})

    status, body = save(app, _baidu_payload())

    assert status == 200
    assert raw["baidu_config"]["api_key"] == "AK_REAL"
    assert raw["baidu_config"]["secret_key"] == "SK_REAL"
    assert raw["baidu_config"]["timeout_seconds"] == 30
    assert raw["baidu_config"]["max_image_mb"] == 7
    assert body["data"]["baidu"]["api_key"] == MASKED_SECRET
    assert "AK_REAL" not in json.dumps(body, ensure_ascii=False)


def test_baidu_new_value_replaces_and_clear_empties(env):
    app, raw = env
    raw["baidu_config"].update({"api_key": "AK_OLD", "secret_key": "SK_OLD"})

    status, _body = save(app, _baidu_payload(api_key="AK_NEW"))
    assert status == 200
    assert raw["baidu_config"]["api_key"] == "AK_NEW"
    assert raw["baidu_config"]["secret_key"] == "SK_OLD"

    status, _body = save(
        app,
        _baidu_payload(
            api_key="", secret_key="", clear_api_key=True, clear_secret_key=True
        ),
    )
    assert status == 200
    assert raw["baidu_config"]["api_key"] == ""
    assert raw["baidu_config"]["secret_key"] == ""


def test_baidu_enabled_without_pair_warns(env):
    app, raw = env

    status, body = save(app, _baidu_payload(api_key="", secret_key=""))

    assert status == 200
    assert warnings_of(body, "baidu_keys_incomplete")
    assert raw["baidu_config"]["enable_enhance"] is True


# ------------------------------------------------------- 7. 小数与退役键
def test_compress_decimal_round_trip_is_lossless(env):
    app, raw = env
    payload = {
        "reference_compress": {
            "enable": True,
            "max_edge": 2048,
            "jpeg_quality": 90,
            "keep_alpha": True,
            "target_mb": 0.0625,
            "min_mb": 0.0,
        }
    }

    status, body = save(app, payload)

    assert status == 200
    assert raw["reference_compress_config"]["target_mb"] == 0.0625
    assert raw["reference_compress_config"]["min_mb"] == 0.0
    assert body["data"]["reference_compress"]["target_mb"] == 0.0625
    # 默认值也能原样往返（0.03125 = 32 KiB，不四舍五入成 0.03）。
    defaults = {
        item["key"]: item["default"]
        for item in GROUP_DEFS["reference_compress_config"]["fields"]
    }
    assert defaults["target_mb"] == 0.125
    assert defaults["min_mb"] == 0.03125
    assert isinstance(defaults["target_mb"], float)


def test_saving_group_purges_retired_keys(env):
    app, raw = env
    raw["reference_compress_config"].update(
        {"target_kb": 128, "min_bytes": 32768, "max_pixels": 40000000}
    )
    raw["reference_fallback_config"]["vision_timeout_seconds"] = 20

    status, _body = save(
        app,
        {
            "reference_compress": {"enable": True},
            "reference_fallback": {"enable": True, "caption_prompt": "  只描述主体  "},
        },
    )

    assert status == 200
    compress = raw["reference_compress_config"]
    fallback = raw["reference_fallback_config"]
    assert "target_kb" not in compress and "min_bytes" not in compress
    assert "max_pixels" not in compress
    assert "vision_timeout_seconds" not in fallback
    # 面板原样保存（不擅自改用户文本）；运行时空白才回落内置提示词。
    assert fallback["caption_prompt"].strip() == "只描述主体"
    # 未提交的键原样保留。
    assert compress["max_edge"] == 1536
    assert fallback["notify_user"] is True


# ------------------------------------------------------- 8. 七种协议请求
def test_openai_image_request_uses_generations_and_edits():
    request_obj = GenerationRequest(prompt="p", count=2, extra_params={"quality": "high"})
    session = run_adapter("openai_image", request_obj, payload={"data": [{"b64_json": PNG_B64}]})

    call = session.last
    assert call["url"] == "https://api.openai.com/v1/images/generations"
    body = call["json"]
    assert body["model"] == "gpt-image-1"
    assert body["n"] == 2
    assert body["quality"] == "high"
    assert body["size"] == "1024x1024"
    # 节点级原文（size=64x64 / quality=max）绝不能出现在请求里。
    assert "64x64" not in json.dumps(body)

    edit = GenerationRequest(
        prompt="p", references=[ImageInput(data=PNG_BYTES, mime_type="image/png")]
    )
    session = run_adapter("openai_image", edit, payload={"data": [{"url": "https://cdn.invalid/a.png"}]})
    assert session.last["url"] == "https://api.openai.com/v1/images/edits"
    assert session.last["data"] is not None


def test_openai_chat_request_uses_reasoning_effort_without_size():
    config = make_config("openai_chat", thinking="high")
    request_obj = GenerationRequest(
        prompt="p", size="1536x1024", extra_params={"reasoning_effort": "low"}
    )
    session = run_adapter(
        "openai_chat",
        request_obj,
        config=config,
        payload={"choices": [{"message": {"images": [{"image_url": {"url": "https://cdn.invalid/b.png"}}]}}]},
    )

    call = session.last
    assert call["url"] == "https://api.openai.com/v1/chat/completions"
    body = call["json"]
    assert "size" not in body
    # 思考档位覆盖调用级同名字段（配置为 high）。
    assert body["reasoning_effort"] == "high"
    assert body["messages"][0]["content"] == "p"


def test_gemini_request_uses_aspect_ratio_and_thinking_level():
    config = make_config("gemini_official", thinking="low")
    request_obj = GenerationRequest(
        prompt="p", size="1536x1024", extra_params={"image_size": "2K"}
    )
    session = run_adapter(
        "gemini_official",
        request_obj,
        config=config,
        payload={"candidates": [{"content": {"parts": [{"inlineData": {"data": PNG_B64, "mimeType": "image/png"}}]}}]},
    )

    call = session.last
    assert call["url"].startswith(
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite-image:generateContent"
    )
    assert "key=AK_TEST" in call["url"]
    generation = call["json"]["generationConfig"]
    assert generation["imageConfig"] == {"aspectRatio": "3:2", "imageSize": "2K"}
    # gemini-3.1-flash-lite-image 的 low 映射到 MINIMAL，不允许关闭。
    assert generation["thinkingConfig"] == {"thinkingLevel": "MINIMAL"}
    assert "size" not in json.dumps(generation)


def test_dashscope_request_puts_params_into_parameters():
    request_obj = GenerationRequest(
        prompt="p",
        size="1328*1328",
        references=[ImageInput(data=PNG_BYTES, mime_type="image/png")],
        extra_params={"prompt_extend": "false", "seed": "7", "watermark": "true"},
    )
    session = run_adapter(
        "dashscope_multimodal",
        request_obj,
        payload={"output": {"choices": [{"message": {"content": [{"image": "https://cdn.invalid/c.png"}]}}]}},
    )

    call = session.last
    assert call["url"] == EXPECTED_DEFAULTS["dashscope_multimodal"]
    body = call["json"]
    assert body["parameters"]["prompt_extend"] is False
    assert body["parameters"]["watermark"] is True
    assert body["parameters"]["seed"] == 7
    assert body["parameters"]["size"] == "1328*1328"
    assert body["parameters"]["n"] == 1
    assert body["input"]["messages"][0]["content"][0]["image"].startswith("data:image/png;base64,")


def test_custom_endpoint_posts_declared_json_shape():
    request_obj = GenerationRequest(
        prompt="p",
        count=2,
        size="800x600",
        aspect_ratio="4:3",
        extra_params={"steps": "20", "guidance": "7.5"},
    )
    session = run_adapter("custom_endpoint", request_obj, payload={"data": [{"url": "https://cdn.invalid/d.png"}]})

    call = session.last
    assert call["url"] == "https://custom.invalid/generate"
    body = call["json"]
    assert body["count"] == 2
    assert body["aspect_ratio"] == "4:3"
    assert body["size"] == "800x600"
    assert body["parameters"] == {"steps": "20", "guidance": "7.5"}
    assert body["references"] == []


def test_xai_request_keeps_resolution_and_call_level_edit_mode():
    request_obj = GenerationRequest(
        prompt="p", extra_params={"resolution": "2k", "quality": "high"}
    )
    session = run_adapter(
        "xai_image", request_obj, config=make_config("xai_image", thinking="low"),
        payload={"data": [{"url": "https://cdn.invalid/e.png"}]},
    )

    call = session.last
    assert call["url"] == "https://api.x.ai/v1/images/generations"
    body = call["json"]
    assert body["resolution"] == "2k"
    assert body["quality"] == "high"
    # xAI 生图体没有 size 槽：尺寸只折算成 aspect_ratio（默认 1024x1024 → 1:1）。
    assert "size" not in body
    assert body["aspect_ratio"] == "1:1"

    edit = GenerationRequest(
        prompt="p",
        extra_params={"edit_mode": "multipart"},
        references=[ImageInput(data=PNG_BYTES, mime_type="image/png")],
    )
    session = run_adapter("xai_image", edit, payload={"data": [{"url": "https://cdn.invalid/f.png"}]})
    assert session.last["url"] == "https://api.x.ai/v1/images/edits"
    assert session.last["data"] is not None


def test_all_seven_protocols_still_have_adapters():
    assert set(ADAPTERS) == set(EXPECTED_LABELS)
    assert all(callable(ADAPTERS[key]) for key in ADAPTERS)


def test_request_level_defaults_are_not_node_overridable():
    """节点默认尺寸只兜底一次：调用级 size 优先，节点级原文不参与。"""
    config = make_config("openai_image", default_size="512x512")
    request_obj = GenerationRequest(prompt="p", size="1792x1024")
    session = run_adapter(
        "openai_image", request_obj, config=config, payload={"data": [{"url": "https://cdn.invalid/g.png"}]}
    )

    assert session.last["json"]["size"] == "1792x1024"


# ---------------------------------------------------------------------------
# 宿主配置面：labels 元数据 + 宿主自己的保存链路
# ---------------------------------------------------------------------------


def _schema_items() -> dict:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return schema["providers"]["templates"]["provider"]["items"]


def test_schema_api_type_carries_parallel_chinese_labels():
    """宿主下拉的中文显示只能来自 `labels`（与 `options` 同序同长）。"""
    item = _schema_items()["api_type"]
    options = list(item["options"])
    labels = list(item.get("labels") or [])

    assert options == [entry.api_type for entry in PROVIDER_TYPE_DEFAULTS]
    assert len(labels) == len(options), "labels 必须与 options 一一对应，否则宿主会退回英文值"
    assert labels == [EXPECTED_LABELS[key] for key in options]
    assert all(any("\u4e00" <= ch <= "\u9fff" for ch in label) for label in labels)


def test_schema_hint_states_stable_ids_and_retired_node_params():
    """提示词要说清"只翻译显示名"，且不再把调用级参数写成节点参数。"""
    hint = str(_schema_items()["api_type"]["hint"])

    assert "英文协议 ID" in hint
    assert "调用级" in hint and "resolution" in hint
    assert "custom_params" not in hint
    assert "节点级" not in hint


class _HostConfig(dict):
    """最小 AstrBotConfig 替身：宿主 `save_config` 只用到 schema 与保存方法。"""

    def __init__(self, data: dict, schema: dict) -> None:
        super().__init__(data)
        self.schema = schema
        self.saved: dict | None = None

    def save_config(self, post: dict | None = None) -> bool:  # noqa: N802 - 宿主 API 名
        if post is not None:
            self.saved = post
        return True


def _host_schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def test_host_panel_save_goes_through_core_schema_not_plugin_api(monkeypatch):
    """宿主面板保存走核心 schema 校验，**不经过**插件页 Web API。"""
    dashboard = pytest.importorskip("astrbot.dashboard.services.config_service")

    calls: list[dict] = []
    monkeypatch.setattr(
        PageAPI,
        "save_providers",
        lambda self, *args, **kwargs: calls.append(kwargs) or {},
        raising=True,
    )
    config = _HostConfig(
        {
            "providers": [
                {
                    "__template_key": "provider",
                    "id": "node_a",
                    "api_type": "xai_image",
                    "base_url": "https://api.x.ai/v1",
                    "api_keys": ["AK_HOST"],
                    "enabled": True,
                }
            ],
            "baidu_config": {
                "api_key": "AK_BAIDU",
                "secret_key": "SK_BAIDU",
                "enable_enhance": True,
                "enable_upscale": False,
                "max_image_mb": 7,
            },
            "reference_compress_config": {"enable": True, "target_mb": 0.0625, "min_mb": 0.0},
        },
        _host_schema(),
    )
    post = copy.deepcopy(dict(config))
    post["baidu_config"]["max_image_mb"] = 4

    dashboard.save_config(post, config)

    assert calls == [], "宿主保存不应调用插件页 API"
    assert config.saved is not None
    assert config.saved["baidu_config"]["max_image_mb"] == 4
    assert config.saved["reference_compress_config"]["target_mb"] == 0.0625
    assert config.saved["reference_compress_config"]["min_mb"] == 0.0
    assert config.saved["providers"][0]["api_keys"] == ["AK_HOST"]
    assert "custom_params" not in config.saved["providers"][0]


def test_host_panel_save_requires_template_key_and_never_backfills_address():
    """宿主模板列表要求 `__template_key`；它也不会替用户改地址（没有兄弟字段联动）。"""
    dashboard = pytest.importorskip("astrbot.dashboard.services.config_service")
    schema = _host_schema()
    missing_key = _HostConfig(
        {
            "providers": [
                {"id": "node_a", "api_type": "openai_image", "base_url": "", "api_keys": ["K"]}
            ]
        },
        schema,
    )

    with pytest.raises(ValueError) as excinfo:
        dashboard.save_config(copy.deepcopy(dict(missing_key)), missing_key)
    assert "__template_key" in str(excinfo.value)

    switched = _HostConfig(
        {
            "providers": [
                {
                    "__template_key": "provider",
                    "id": "node_a",
                    "api_type": "gemini_official",
                    "base_url": "https://api.openai.com/v1",
                    "api_keys": ["K"],
                    "enabled": True,
                }
            ]
        },
        schema,
    )
    dashboard.save_config(copy.deepcopy(dict(switched)), switched)

    # 宿主真实保存链（config_service.save_config → validate_config →
    # metadata.config.save_config → plugin_manager.reload）只做 schema 校验与原样落盘：
    # 它既不调用插件 Web API，也没有兄弟字段联动。所以切到 Gemini 后地址仍是旧值 ——
    # 这不是缺陷，而是「宿主只能手填/按 hint 默认值填」的证明；跨域保护与自动回填
    # 都是插件管理台（本仓库 pages/webui + integrations/web_api.py）的能力。
    assert switched.saved["providers"][0]["base_url"] == "https://api.openai.com/v1"
    assert switched.saved["providers"][0]["api_type"] == "gemini_official"


# ------------------------------------ R9：保存事务与凭据归属的成功边界（R8-F1/F2）
class RecordingBindings:
    """只记录登记/清除意图的假绑定；可注入返回值或异常。"""

    def __init__(
        self, outcome=(True, ""), *, forget_error: bool = False,
        forget_outcome=("deleted", ""),
    ):
        self.calls: list[tuple] = []
        self.outcome = outcome
        self.forget_error = forget_error
        self.forget_outcome = forget_outcome

    def remember(self, node_id, base_url, api_keys):
        self.calls.append(("remember", node_id, base_url, tuple(api_keys)))
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    def forget(self, node_id):
        self.calls.append(("forget", node_id))
        if self.forget_error:
            raise RuntimeError("state dir read-only")
        return self.forget_outcome

    def origin_change_blocked(self, node_id, base_url, api_keys):  # noqa: ARG002
        return False

    def check(self, provider):  # noqa: ARG002
        return True, ""


class FlakyStore(Store):
    """主节点存储：前 ``fail_times`` 次写入失败，用来区分失败与补偿失败。"""

    def __init__(self, primary="main", *, fail_times: int = 0):
        super().__init__(primary)
        self.fail_times = fail_times
        self.attempts = 0

    def set_primary_provider_id(self, value):
        self.attempts += 1
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("primary store unavailable")
        super().set_primary_provider_id(value)


def _plugin(raw, bindings=None, *, primary="main", store=None):
    plugin = Plugin(raw, primary)
    if bindings is not None:
        plugin.bindings = bindings
    if store is not None:
        plugin.store = store
    return plugin


def _two_nodes() -> dict:
    data = base_config()
    data["providers"] = [
        node(),
        node(id="alt", base_url="https://alt.invalid/v1", api_keys=["sk-alt"]),
    ]
    return data


def test_group_only_save_succeeds_and_never_touches_bindings():
    """R8-F1：只提交降级组（不带节点行）必须 200 且落地，不能 500 却已写盘。"""
    raw = RawConfig(base_config())
    bindings = RecordingBindings()
    app = build_app(raw, _plugin(raw, bindings))

    status, body = save(app, {"reference_fallback": {"enable": True, "max_retries_per_node": 2}})

    assert status == 200
    assert body["ok"] is True
    assert "explicit_nodes" not in json.dumps(body, ensure_ascii=False)
    assert raw["reference_fallback_config"]["enable"] is True
    assert raw["reference_fallback_config"]["max_retries_per_node"] == 2
    assert raw.saved == 1
    assert bindings.calls == []
    assert body["bindings"]["state"] == "applied"
    assert body["bindings"]["registered"] == []
    assert body["bindings"]["forgotten"] == []
    # 组值确实读得回来（不是「报错但写了」也不是「报成功但没写」）。
    assert snapshot(app)["reference_fallback"]["enable"] is True


def test_group_only_save_with_every_group_keeps_nodes_untouched():
    """三组各自单独提交都成功；节点行与绑定一律不参与。"""
    raw = RawConfig(base_config())
    bindings = RecordingBindings()
    app = build_app(raw, _plugin(raw, bindings))

    for payload in (
        {"reference_fallback": {"enable": False, "caption_prompt": "只描述画面"}},
        {"reference_compress": {"target_mb": 0.0625}},
        {"baidu": {"enable_enhance": False, "max_image_mb": 7}},
    ):
        status, body = save(app, payload)
        assert status == 200, body
        assert body["ok"] is True
    assert raw.saved == 3
    assert bindings.calls == []


def test_unchanged_full_table_registers_and_forgets_nothing():
    raw = RawConfig(base_config())
    bindings = RecordingBindings()
    app = build_app(raw, _plugin(raw, bindings))

    status, body = save(app, {"providers": [node_keep_keys()]})

    assert status == 200
    assert bindings.calls == []
    assert body["bindings"]["registered"] == []
    assert body["bindings"]["unpersisted"] == []


def test_masked_placeholder_row_is_not_a_registration_intent():
    raw = RawConfig(base_config())
    bindings = RecordingBindings()
    app = build_app(raw, _plugin(raw, bindings))

    status, body = save(app, {"providers": [node(api_keys=[MASKED_SECRET])]})

    assert status == 200
    assert raw["providers"][0]["api_keys"] == ["sk-main"]
    assert bindings.calls == []
    assert body["bindings"]["registered"] == []


def test_explicit_reentry_registers_after_config_persist():
    raw = RawConfig(base_config())
    bindings = RecordingBindings()
    app = build_app(raw, _plugin(raw, bindings))

    status, body = save(
        app,
        {"providers": [node(api_keys=["sk-new"])], "primary_provider_id": "main"},
    )

    assert status == 200
    assert bindings.calls == [("remember", "main", "https://api.invalid/v1", ("sk-new",))]
    assert body["bindings"]["registered"] == ["main"]
    assert body["bindings"]["unpersisted"] == []
    assert raw["providers"][0]["api_keys"] == ["sk-new"]
    assert raw.saved == 1  # 登记不额外触发一次配置写


def test_primary_store_failure_runs_no_binding_side_effect_and_reports_rollback():
    """R8-F2：主节点存储失败时归属一步未动，rollback=ok 与事实一致。"""
    raw = RawConfig(_two_nodes())
    bindings = RecordingBindings()
    store = FlakyStore("main", fail_times=1)
    app = build_app(raw, _plugin(raw, bindings, store=store))

    status, body = save(
        app,
        {
            "providers": [
                node(api_keys=["sk-new"]),
                node(id="alt", base_url="https://alt.invalid/v1"),
            ],
            "primary_provider_id": "alt",
        },
    )

    assert status == 500
    error = body["error"]
    assert error["code"] == "primary_store_failed"
    assert error["rollback"] == "ok"
    assert error["config_restored"] is True
    assert error["store_restored"] is True
    assert error["bindings"]["state"] == "untouched"
    assert error["bindings"]["registered"] == []
    assert bindings.calls == []  # 关键：没有「先写归属，再回滚配置」
    assert store.primary == "main"
    assert raw["providers"][0]["api_keys"] == ["sk-main"]  # 内存回到保存前
    assert raw.saved == 2  # 首次写 + 补偿写


def test_primary_store_compensation_failure_is_reported_honestly():
    raw = RawConfig(_two_nodes())
    bindings = RecordingBindings()
    store = FlakyStore("main", fail_times=2)
    app = build_app(raw, _plugin(raw, bindings, store=store))

    status, body = save(
        app,
        {
            "providers": [
                node(api_keys=["sk-new"]),
                node(id="alt", base_url="https://alt.invalid/v1"),
            ],
            "primary_provider_id": "alt",
        },
    )

    assert status == 500
    error = body["error"]
    assert error["code"] == "primary_store_failed"
    assert error["rollback"] == "failed"
    assert error["config_restored"] is True
    assert error["store_restored"] is False
    assert error["rollback_error"]
    assert error["bindings"]["state"] == "untouched"
    assert bindings.calls == []
    assert raw["providers"][0]["api_keys"] == ["sk-main"]


def test_config_write_failure_registers_nothing_and_rolls_back():
    raw = RawConfig(base_config())
    raw.fail_times = 1  # 首次失败、补偿成功
    bindings = RecordingBindings()
    app = build_app(raw, _plugin(raw, bindings))

    status, body = save(app, {"providers": [node(api_keys=["sk-new"])]})

    assert status == 500
    error = body["error"]
    assert error["code"] == "config_write_failed"
    assert error["rollback"] == "ok"
    assert error["bindings"]["state"] == "untouched"
    assert bindings.calls == []
    assert raw["providers"][0]["api_keys"] == ["sk-main"]
    assert raw.saved == 1  # 只有补偿那次真的写成功


def test_config_write_failure_with_failed_compensation_reports_failed():
    raw = RawConfig(base_config())
    raw.fail_times = 2
    bindings = RecordingBindings()
    app = build_app(raw, _plugin(raw, bindings))

    status, body = save(app, {"providers": [node(api_keys=["sk-new"])]})

    assert status == 500
    error = body["error"]
    assert error["code"] == "config_write_failed"
    assert error["rollback"] == "failed"
    assert error["rollback_error"]
    assert error["bindings"]["state"] == "untouched"
    assert bindings.calls == []
    assert raw.saved == 0


def test_binding_failure_after_successful_save_is_reported_without_rollback():
    raw = RawConfig(base_config())
    bindings = RecordingBindings(outcome=(False, "credential_binding_unpersisted"))
    app = build_app(raw, _plugin(raw, bindings))

    status, body = save(app, {"providers": [node(api_keys=["sk-new"])]})

    assert status == 200  # 配置本身已成功，不因归属写失败而回滚
    assert raw["providers"][0]["api_keys"] == ["sk-new"]
    assert body["bindings"]["registered"] == []
    assert body["bindings"]["unpersisted"] == ["main"]
    # 只尝试登记，绝不因为一个节点写不进就把别的节点清除（也没撤销既有健康节点）
    assert [call[0] for call in bindings.calls] == ["remember"]
    assert body["bindings"]["forgotten"] == []
    assert body["bindings"]["unforgotten"] == []
    warning = warnings_of(body, "credential_binding_unpersisted")
    assert warning and warning[0]["node"] == "main"
    assert "不会用这个节点的凭据发送请求" in warning[0]["message"]
    assert raw.saved == 1


def test_binding_exception_after_successful_save_is_reported_without_rollback():
    raw = RawConfig(base_config())
    bindings = RecordingBindings(outcome=RuntimeError("state dir read-only"))
    app = build_app(raw, _plugin(raw, bindings))

    status, body = save(app, {"providers": [node(api_keys=["sk-new"])]})

    assert status == 200
    assert body["bindings"]["unpersisted"] == ["main"]
    assert body["bindings"]["registered"] == []
    warning = warnings_of(body, "RuntimeError")
    assert warning and warning[0]["node"] == "main"
    assert raw["providers"][0]["api_keys"] == ["sk-new"]


def test_deleted_node_is_forgotten_only_after_success():
    raw = RawConfig(base_config())
    bindings = RecordingBindings()
    app = build_app(raw, _plugin(raw, bindings))

    status, body = save(
        app, {"providers": [], "deleted_provider_ids": ["main"], "primary_provider_id": ""}
    )

    assert status == 200
    assert bindings.calls == [("forget", "main")]
    assert body["bindings"]["forgotten"] == ["main"]
    assert raw["providers"] == []
    assert raw.saved == 1


def test_delete_node_without_binding_record_reports_absent():
    """删除节点时本来就没有绑定记录：不能报成 forgotten，也不能报失败。"""
    raw = RawConfig(base_config())
    bindings = RecordingBindings(forget_outcome=("absent", ""))
    app = build_app(raw, _plugin(raw, bindings))

    status, body = save(
        app, {"providers": [], "deleted_provider_ids": ["main"], "primary_provider_id": ""}
    )

    assert status == 200
    assert body["bindings"]["forgotten"] == []
    assert body["bindings"]["absent"] == ["main"]
    assert body["bindings"]["unforgotten"] == []
    assert body["bindings"]["unreadable"] == []
    assert body["bindings"].get("state") == "applied"


def test_unreadable_binding_delete_is_reported_and_record_is_kept():
    """状态不可判定时不能声称已删除；必须单列 unreadable，并保留恢复路径。"""
    raw = RawConfig(base_config())
    bindings = RecordingBindings(
        forget_outcome=("unreadable", "credential_binding_unreadable")
    )
    app = build_app(raw, _plugin(raw, bindings))

    status, body = save(
        app, {"providers": [], "deleted_provider_ids": ["main"], "primary_provider_id": ""}
    )

    assert status == 200
    assert body["bindings"]["forgotten"] == []
    assert body["bindings"]["unreadable"] == ["main"]
    assert body["bindings"]["unforgotten"] == ["main"]
    warning = warnings_of(body, "credential_binding_unreadable")
    assert warning and warning[0]["node"] == "main"
    assert "不要删文件当解封" in warning[0]["message"]


def test_forget_without_a_truthy_result_is_not_reported_as_deleted():
    """旧实现返回 None 时也必须按未清除处理，不能靠「没抛异常」冒充成功。"""
    raw = RawConfig(base_config())

    class NoneForget(RecordingBindings):
        def forget(self, node_id):
            self.calls.append(("forget", node_id))
            return None

    bindings = NoneForget()
    app = build_app(raw, _plugin(raw, bindings))

    status, body = save(
        app, {"providers": [], "deleted_provider_ids": ["main"], "primary_provider_id": ""}
    )

    assert status == 200
    assert body["bindings"]["forgotten"] == []
    assert body["bindings"]["unforgotten"] == ["main"]
    assert warnings_of(body, "credential_binding_unpersisted")


def test_delete_with_failing_primary_store_keeps_the_binding_record():
    raw = RawConfig(base_config())
    bindings = RecordingBindings()
    store = FlakyStore("main", fail_times=1)
    app = build_app(raw, _plugin(raw, bindings, store=store))

    status, body = save(
        app, {"providers": [], "deleted_provider_ids": ["main"], "primary_provider_id": ""}
    )

    assert status == 500
    assert body["error"]["code"] == "primary_store_failed"
    assert body["error"]["rollback"] == "ok"
    assert body["error"]["bindings"]["state"] == "untouched"
    assert bindings.calls == []  # 清除同样受成功边界保护
    assert store.primary == "main"
    assert [item["id"] for item in raw["providers"]] == ["main"]


def test_forget_failure_is_reported_but_config_is_kept():
    raw = RawConfig(base_config())
    bindings = RecordingBindings(forget_error=True)
    app = build_app(raw, _plugin(raw, bindings))

    status, body = save(
        app, {"providers": [], "deleted_provider_ids": ["main"], "primary_provider_id": ""}
    )

    assert status == 200
    assert bindings.calls == [("forget", "main")]
    assert body["bindings"]["forgotten"] == []
    assert body["bindings"]["unforgotten"] == ["main"]
    assert raw["providers"] == []


# ---------------- R9：用真实绑定实现证明「前置失败不留下任何归属」
def _provider_stub(node_id: str, base_url: str, keys) -> object:
    from types import SimpleNamespace

    return SimpleNamespace(
        id=node_id,
        api_type="openai_image",
        base_url=base_url,
        api_keys=tuple(keys),
        astrbot_provider_id="",
    )


def test_failed_primary_store_leaves_no_state_file_and_no_authorization(tmp_path):
    """R8-F2：主节点失败回滚后，绑定文件连「不存在」这件事都不能变。"""
    from imago_fusion.core.credential_binding import (
        REASON_UNREGISTERED,
        CredentialBindings,
    )

    data_dir = tmp_path / "imago_fusion"
    data_dir.mkdir(parents=True)
    bindings = CredentialBindings(data_dir)
    state_file = data_dir / "node_credentials.json"
    assert not state_file.exists()

    raw = RawConfig(_two_nodes())
    store = FlakyStore("main", fail_times=1)
    app = build_app(raw, _plugin(raw, bindings, store=store))

    status, body = save(
        app,
        {
            "providers": [
                node(api_keys=["sk-new"]),
                node(id="alt", base_url="https://alt.invalid/v1"),
            ],
            "primary_provider_id": "alt",
        },
    )

    assert status == 500
    assert body["error"]["code"] == "primary_store_failed"
    assert body["error"]["rollback"] == "ok"
    assert body["error"]["bindings"]["state"] == "untouched"
    # 文件的不存在性不变（没有新建、没有临时文件残留）
    assert not state_file.exists()
    assert list(data_dir.iterdir()) == []
    # 内存里也没有新增授权：新 Key 与旧 Key 都还是「未登记」
    assert bindings.entries == {}
    allowed, reason = bindings.check(_provider_stub("main", "https://api.invalid/v1", ["sk-new"]))
    assert allowed is False
    assert reason == REASON_UNREGISTERED


def test_failed_delete_keeps_the_existing_state_file_byte_identical(tmp_path):
    """R8-F2：删除节点的前置失败不能让已有绑定记录被清掉或改写。"""
    from imago_fusion.core.credential_binding import CredentialBindings

    data_dir = tmp_path / "imago_fusion"
    data_dir.mkdir(parents=True)
    bindings = CredentialBindings(data_dir)
    # 先做一次成功登记（模拟历史里已经确认过的节点）
    assert bindings.remember("main", "https://api.invalid/v1", ["sk-main"])[0] is True
    state_file = data_dir / "node_credentials.json"
    before = state_file.read_bytes()
    assert before

    raw = RawConfig(base_config())
    store = FlakyStore("main", fail_times=1)
    app = build_app(raw, _plugin(raw, bindings, store=store))

    status, body = save(
        app, {"providers": [], "deleted_provider_ids": ["main"], "primary_provider_id": ""}
    )

    assert status == 500
    assert body["error"]["code"] == "primary_store_failed"
    assert body["error"]["bindings"]["state"] == "untouched"
    # 记录原样保留：既没被 forget 掉，也没被重新序列化
    assert state_file.read_bytes() == before
    assert "main" in bindings.entries
    assert [item["id"] for item in raw["providers"]] == ["main"]
