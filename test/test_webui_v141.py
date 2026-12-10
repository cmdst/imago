"""IMAGO·FUSION 参考图压缩组（Web API + WebUI）回归，按 v1.4.3 契约更新。

契约 §6.4 / §6.5 的可执行版本：``GROUP_DEFS`` 是唯一形状源，catalog、快照与保存
回路都从它派生，前端不写第二份字段表。v1.4.3 的变化：

* 压缩组只剩 6 键，容量统一按 MB（1 MB = 1,048,576 B，``target_mb`` / ``min_mb``
  都是浮点，保存再回读不截断）；``target_kb`` / ``min_bytes`` / ``max_pixels``
  退役，像素总数守卫固定在 ``core.compress.COMPRESS_MAX_PIXELS``，不再是旋钮；
* 文字降级组改成 6 键：新增 ``caption_prompt``（A 腿专用识图提示词，空 = 内置
  默认）与 ``timeout_seconds``（整段降级共享时长，0 = 继承节点超时），
  ``vision_timeout_seconds`` 退役；
* 新增 ``baidu_config``：一对凭据 + 两个 Boolean 开关，快照只回 ``********`` 与
  ``<key>_configured``；提交掩码或留空都不得清空已存密钥。

v1.4 前端数据驱动契约用 Node 从 Git 读取冻结资产；当前 v1.5.4 Studio 的参考图
设置位于独立系统设置视图，另在本文件验证其入口与字段绑定。
"""

from __future__ import annotations

import asyncio
import copy
import json
import subprocess
from pathlib import Path

import pytest
from quart import Quart

from imago_fusion.core.models import DEFAULT_FALLBACK_CAPTION_PROMPT
from imago_fusion.integrations.web_api import GROUP_DEFS, PageAPI

REPO_ROOT = Path(__file__).resolve().parent.parent
JS_TEST = REPO_ROOT / "test" / "test_webui_v141.js"
SCHEMA = REPO_ROOT / "_conf_schema.json"

COMPRESS_GROUP = "reference_compress_config"
COMPRESS_PAYLOAD = "reference_compress"
FALLBACK_GROUP = "reference_fallback_config"
BAIDU_GROUP = "baidu_config"

# v1.4.3 冻结的 6 键（顺序即 catalog 顺序）。
COMPRESS_KEYS = [
    "enable",
    "max_edge",
    "jpeg_quality",
    "target_mb",
    "min_mb",
    "keep_alpha",
]

# 1 MB = 1,048,576 B；目标体积是浮点，不允许被截成整数。
COMPRESS_RANGES = {
    "max_edge": (0, 4096),
    "jpeg_quality": (40, 95),
    "target_mb": (0.03125, 2),
    "min_mb": (0, 1),
}

COMPRESS_DEFAULTS = {
    "enable": True,
    "max_edge": 1536,
    "jpeg_quality": 85,
    "target_mb": 0.125,
    "min_mb": 0.03125,
    "keep_alpha": False,
}

FALLBACK_KEYS = [
    "enable",
    "max_retries_per_node",
    "caption_max_chars",
    "caption_prompt",
    "timeout_seconds",
    "notify_user",
]

BAIDU_KEYS = [
    "api_key",
    "secret_key",
    "enable_enhance",
    "enable_upscale",
    "timeout_seconds",
    "enable_proxy",
    "max_image_mb",
]

MASK = "********"


# ---------------------------------------------------------------- 夹具
class RawConfig(dict):
    """模拟 AstrBot 配置对象：dict + save_config()，可注入写盘失败与真实落盘。"""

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


def base_config():
    """与升级前的真实配置同形：**没有** reference_compress_config / baidu_config。"""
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
                "fallback_order": 0,
                "model": "gpt-image-1",
                "reference_image_limit": 3,
                "available_models": [],
                "default_size": "1024x1024",
                "timeout": 180,
                "thinking": "high",
                "extra_legacy": {"keep": True},
            }
        ],
        "optimizer_config": {"optimizer_provider_id": "", "vision_provider_id": ""},
        "reference_fallback_config": {
            "enable": False,
            "max_retries_per_node": 2,
            "caption_max_chars": 200,
            "caption_prompt": "",
            "timeout_seconds": 0,
            "notify_user": True,
        },
    }


def build_app(raw):
    plugin = Plugin(raw)
    api = PageAPI(plugin)
    app = Quart(__name__)
    app.add_url_rule("/imago_fusion/providers", "providers", api.providers, methods=["GET"])
    app.add_url_rule("/imago_fusion/providers/save", "save_providers", api.save_providers, methods=["POST"])
    return app, plugin


def request(app, method="GET", path="/imago_fusion/providers", body=None):
    async def run():
        async with app.test_client() as client:
            response = await client.get(path) if method == "GET" else await client.post(path, json=body)
        return response.status_code, await response.get_json()

    return asyncio.run(run())


@pytest.fixture()
def env():
    raw = RawConfig(base_config())
    app, _plugin = build_app(raw)
    return app, raw


@pytest.fixture()
def env_disk(tmp_path):
    path = tmp_path / "imago_fusion_config.json"
    raw = RawConfig(base_config(), path=path)
    app, _plugin = build_app(raw)
    return app, raw, path


def get_state(env):
    status, payload = request(env[0])
    assert status == 200, payload
    return payload


def save(env, body):
    return request(env[0], "POST", "/imago_fusion/providers/save", body)


def read_disk(env_disk):
    return json.loads(env_disk[2].read_text(encoding="utf-8"))


# ---------------------------------------------------------------- catalog
class TestCompressCatalog:
    def test_catalog_preserves_v143_group_order_before_task(self, env):
        catalog = get_state(env)["catalog"]
        keys = [group["key"] for group in catalog["groups"]]
        # 参考图/百度配置顺序保持；v1.5.3 仅追加任务组，不带已退役的实验组。
        assert keys == [FALLBACK_GROUP, COMPRESS_GROUP, BAIDU_GROUP, "task_config"]

        group = next(item for item in catalog["groups"] if item["key"] == COMPRESS_GROUP)
        assert group["payload"] == COMPRESS_PAYLOAD
        assert group["label"] == "参考图压缩"
        assert [field["key"] for field in group["fields"]] == COMPRESS_KEYS
        for field in group["fields"]:
            assert field["label"], field["key"]
            assert field["help"], field["key"]
            assert field["control"] in {"switch", "number", "textarea", "select", "provider_select", "secret"}
            assert field["type"] in {"bool", "int", "float", "str"}

    def test_catalog_defaults_match_conf_schema(self, env):
        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        items = schema[COMPRESS_GROUP]["items"]
        # 宿主 Schema 的键顺序是它自己冻结的顺序（enable/max_edge/jpeg_quality/
        # keep_alpha/target_mb/min_mb），catalog 按 GROUP_DEFS 的语义顺序排列；
        # 两者只保证同一集合，不强制同一顺序。
        assert list(items) == ["enable", "max_edge", "jpeg_quality", "keep_alpha", "target_mb", "min_mb"]
        assert set(items) == set(COMPRESS_KEYS)
        group = next(item for item in get_state(env)["catalog"]["groups"] if item["key"] == COMPRESS_GROUP)
        by_key = {field["key"]: field for field in group["fields"]}
        for key in COMPRESS_KEYS:
            assert by_key[key]["default"] == items[key]["default"], key
            assert by_key[key]["type"] == items[key]["type"], key
        assert {key: by_key[key]["default"] for key in COMPRESS_KEYS} == COMPRESS_DEFAULTS

    def test_catalog_ranges_match_contract_and_zero_is_legal(self, env):
        group = next(item for item in get_state(env)["catalog"]["groups"] if item["key"] == COMPRESS_GROUP)
        by_key = {field["key"]: field for field in group["fields"]}
        for key, (low, high) in COMPRESS_RANGES.items():
            assert (by_key[key]["min"], by_key[key]["max"]) == (low, high), key
        # max_edge=0 是「完全不缩放」的合法值，不能被写成 min=1 之类的禁用态。
        assert by_key["max_edge"]["min"] == 0
        assert "0" in by_key["max_edge"]["help"]
        assert "不缩放" in by_key["max_edge"]["help"]
        assert "0" in by_key["min_mb"]["help"]
        # 退役像素旋钮不回到面板上。
        assert set(by_key) == set(COMPRESS_KEYS)

    def test_catalog_help_states_mb_target_and_close_semantics(self, env):
        group = next(item for item in get_state(env)["catalog"]["groups"] if item["key"] == COMPRESS_GROUP)
        by_key = {field["key"]: field for field in group["fields"]}
        target_help = by_key["target_mb"]["help"]
        assert "1,048,576" in target_help, "1 MB = 1,048,576 B 必须写在面板上"
        assert "软目标" in target_help or "不是硬限制" in target_help
        assert "零解码" in by_key["min_mb"]["help"]
        assert "启用参考图压缩" == by_key["enable"]["label"]
        # 关闭语义必须在开关旁可见：按原字节发送，不产生压缩文件/诊断/日志。
        assert "原字节" in by_key["enable"]["help"]
        assert "不产生任何压缩文件" in by_key["enable"]["help"]

    def test_catalog_description_keeps_compress_separate_from_enhance(self, env):
        groups = {group["key"]: group for group in get_state(env)["catalog"]["groups"]}
        description = groups[COMPRESS_GROUP]["description"]
        assert "副本" in description
        assert "inputs/" in description
        assert "关闭时零解码" in description
        # 增强/放大属于百度组：压缩组的说明不得把它们说成自己的行为。
        baidu = groups[BAIDU_GROUP]["description"]
        assert "增强" in baidu and "放大" in baidu

    def test_fallback_group_keeps_its_own_extra_control(self, env):
        groups = {group["key"]: group for group in get_state(env)["catalog"]["groups"]}
        assert groups[FALLBACK_GROUP].get("extra_control") == "vision_provider_select"
        assert [field["key"] for field in groups[FALLBACK_GROUP]["fields"]] == FALLBACK_KEYS
        for other in (COMPRESS_GROUP, BAIDU_GROUP):
            assert "extra_control" not in groups[other]
            assert "depends_on" not in groups[other]

    def test_catalog_group_defs_shape_is_single_source(self):
        definition = GROUP_DEFS[COMPRESS_GROUP]
        assert definition["payload"] == COMPRESS_PAYLOAD
        assert [field["key"] for field in definition["fields"]] == COMPRESS_KEYS
        # 压缩是纯本地运算：字段表里不得混入密钥类字段。
        serialized = json.dumps(definition, ensure_ascii=False)
        for forbidden in ("api_key", "secret", "token", "provider_id"):
            assert forbidden not in serialized
        # 百度组则必须有恰好一对密钥字段，并标记为 secret。
        secrets = [field for field in GROUP_DEFS[BAIDU_GROUP]["fields"] if field.get("secret")]
        assert [field["key"] for field in secrets] == ["api_key", "secret_key"]


# ---------------------------------------------------------------- 快照
class TestCompressSnapshot:
    def test_snapshot_fills_defaults_when_group_missing(self, env):
        values = get_state(env)[COMPRESS_PAYLOAD]
        assert set(values) == set(COMPRESS_KEYS)
        assert values == COMPRESS_DEFAULTS

    def test_snapshot_keeps_false_zero_and_decimals_verbatim(self, env):
        env[1][COMPRESS_GROUP] = {
            "enable": False,
            "max_edge": 0,
            "jpeg_quality": 60,
            "target_mb": 0.0625,
            "min_mb": 0.0,
            "keep_alpha": False,
        }
        values = get_state(env)[COMPRESS_PAYLOAD]
        assert values["enable"] is False
        assert values["max_edge"] == 0
        assert values["min_mb"] == 0.0
        assert values["keep_alpha"] is False
        assert values["target_mb"] == 0.0625, "MB 小数不得被截断/取整"

    def test_snapshot_accepts_legacy_string_booleans(self, env):
        env[1][COMPRESS_GROUP] = {"enable": "false", "keep_alpha": "true"}
        values = get_state(env)[COMPRESS_PAYLOAD]
        assert values["enable"] is False
        assert values["keep_alpha"] is True

    def test_snapshot_clamps_corrupted_numbers_for_display(self, env):
        env[1][COMPRESS_GROUP] = {"max_edge": 999999, "jpeg_quality": 5, "target_mb": "abc"}
        values = get_state(env)[COMPRESS_PAYLOAD]
        assert values["max_edge"] == 4096
        assert values["jpeg_quality"] == 40
        assert values["target_mb"] == COMPRESS_DEFAULTS["target_mb"]

    def test_snapshot_never_returns_derived_or_secret_fields(self, env):
        env[1][BAIDU_GROUP] = {"api_key": "AK_REAL", "secret_key": "SK_REAL"}
        state = get_state(env)
        values = state[COMPRESS_PAYLOAD]
        assert set(values) == set(COMPRESS_KEYS)
        for derived in ("vision_provider_id", "vision_provider_ready", "target_bytes", "api_key", "secret_key"):
            assert derived not in values
        baidu = state["baidu"]
        assert baidu["api_key"] == MASK and baidu["api_key_configured"] is True
        assert baidu["secret_key"] == MASK and baidu["secret_key_configured"] is True
        body = json.dumps(state, ensure_ascii=False)
        for secret in ("sk-main", "sk-backup", "AK_REAL", "SK_REAL"):
            assert secret not in body, secret

    def test_baidu_snapshot_derives_shared_capacity(self, env):
        env[1][BAIDU_GROUP] = {"api_key": "AK", "secret_key": "SK", "max_image_mb": 7}
        baidu = get_state(env)["baidu"]
        assert baidu["shared_image_mb"] == 7
        assert baidu["enhance_image_mb"] == 7
        assert baidu["upscale_image_mb"] == 4, "放大受官方 4 MB 上限约束"
        assert baidu["configured"] is True
        env[1][BAIDU_GROUP]["max_image_mb"] = 2
        baidu = get_state(env)["baidu"]
        assert (baidu["shared_image_mb"], baidu["enhance_image_mb"], baidu["upscale_image_mb"]) == (2, 2, 2)

    def test_defaults_match_runtime_load_config(self):
        """面板默认值必须和真正跑推理的 load_config() 一致，否则「看着开着其实关着」。"""
        from imago_fusion.core.compress import COMPRESS_MAX_PIXELS
        from imago_fusion.core.config import load_config

        config = load_config({})
        compress = config.reference_compress
        assert compress.enable is True
        assert compress.max_edge == COMPRESS_DEFAULTS["max_edge"]
        assert compress.jpeg_quality == COMPRESS_DEFAULTS["jpeg_quality"]
        assert compress.target_mb == COMPRESS_DEFAULTS["target_mb"]
        assert compress.target_bytes == round(COMPRESS_DEFAULTS["target_mb"] * 1024 * 1024)
        assert compress.min_mb == COMPRESS_DEFAULTS["min_mb"]
        assert compress.keep_alpha is False
        # 像素总数是固定守卫，不是配置旋钮。
        assert compress.max_pixels == COMPRESS_MAX_PIXELS == 16_777_216

        off = load_config({COMPRESS_GROUP: {"enable": False, "max_edge": 0}}).reference_compress
        assert off.enable is False
        assert off.max_edge == 0


# ---------------------------------------------------------------- 保存
class TestCompressSave:
    def test_absent_group_keeps_stored_values(self, env):
        env[1][COMPRESS_GROUP] = dict(COMPRESS_DEFAULTS, enable=False, max_edge=0)
        status, payload = save(env, {"providers": []})
        assert status == 200, payload
        assert env[1][COMPRESS_GROUP]["enable"] is False
        assert env[1][COMPRESS_GROUP]["max_edge"] == 0

    def test_all_six_keys_round_trip(self, env):
        body = {
            COMPRESS_PAYLOAD: {
                "enable": False,
                "max_edge": 0,
                "jpeg_quality": 70,
                "target_mb": 0.25,
                "min_mb": 0.0,
                "keep_alpha": True,
            }
        }
        status, payload = save(env, body)
        assert status == 200, payload
        stored = env[1][COMPRESS_GROUP]
        assert stored["enable"] is False
        assert stored["max_edge"] == 0
        assert stored["keep_alpha"] is True
        assert stored["target_mb"] == 0.25
        # 保存响应里直接带回新快照，前端不用再 GET 一次。
        assert payload[COMPRESS_PAYLOAD]["max_edge"] == 0
        assert payload[COMPRESS_PAYLOAD]["keep_alpha"] is True
        assert get_state(env)[COMPRESS_PAYLOAD]["jpeg_quality"] == 70

    @pytest.mark.parametrize(
        "key,raw,expected",
        [
            ("max_edge", 99999, 4096),
            ("max_edge", -3, 0),
            ("jpeg_quality", 10, 40),
            ("jpeg_quality", 200, 95),
            ("target_mb", 0.001, 0.03125),
            ("target_mb", 99, 2),
            ("min_mb", -1, 0),
            ("min_mb", 9.5, 1),
        ],
    )
    def test_out_of_range_values_are_clamped(self, env, key, raw, expected):
        status, payload = save(env, {COMPRESS_PAYLOAD: {key: raw}})
        assert status == 200, payload
        assert env[1][COMPRESS_GROUP][key] == expected

    def test_decimal_mb_survives_submit_and_reread(self, env):
        # 0.0625 MB = 64 KiB：非整 KB、非两位小数，必须逐字节保持不变。
        for value in (0.0625, 0.0, 0.03125, 2.0):
            status, payload = save(env, {COMPRESS_PAYLOAD: {"target_mb": max(value, 0.03125)}})
            assert status == 200, payload
            reread = get_state(env)[COMPRESS_PAYLOAD]["target_mb"]
            assert reread == max(value, 0.03125), value
            assert isinstance(reread, float)

    @pytest.mark.parametrize("bad", [{"x": 1}, "abc", None])
    def test_invalid_type_warns_and_keeps_old_value(self, env, bad):
        env[1][COMPRESS_GROUP] = dict(COMPRESS_DEFAULTS)
        status, payload = save(env, {COMPRESS_PAYLOAD: {"target_mb": bad, "jpeg_quality": 88}})
        assert status == 200, payload
        # 同一请求里合法字段照写，非法字段保留旧值 —— 不因一个键整单 500。
        assert env[1][COMPRESS_GROUP]["target_mb"] == COMPRESS_DEFAULTS["target_mb"]
        assert env[1][COMPRESS_GROUP]["jpeg_quality"] == 88
        warnings = [item for item in payload["warnings"] if item["code"] == "param_invalid_value"]
        assert [item["key"] for item in warnings] == [f"{COMPRESS_GROUP}.target_mb"]
        assert "目标体积" in warnings[0]["message"]

    def test_boolean_field_accepts_string_false(self, env):
        status, payload = save(env, {COMPRESS_PAYLOAD: {"enable": "false", "keep_alpha": "1"}})
        assert status == 200, payload
        assert env[1][COMPRESS_GROUP]["enable"] is False
        assert env[1][COMPRESS_GROUP]["keep_alpha"] is True

    def test_unknown_key_inside_group_is_ignored(self, env):
        status, payload = save(env, {COMPRESS_PAYLOAD: {"enable": False, "unknown_knob": 7}})
        assert status == 200, payload
        assert "unknown_knob" not in env[1][COMPRESS_GROUP]
        assert "unknown_knob" not in payload[COMPRESS_PAYLOAD]

    def test_retired_keys_are_purged_on_save(self, env):
        env[1][COMPRESS_GROUP] = dict(COMPRESS_DEFAULTS, target_kb=128, min_bytes=32768, max_pixels=40000000)
        env[1][FALLBACK_GROUP]["vision_timeout_seconds"] = 20
        # 退役键只在「该组本次确实被提交」时清理：只改压缩组时不得顺手改降级组。
        status, payload = save(env, {COMPRESS_PAYLOAD: {"max_edge": 1024}})
        assert status == 200, payload
        assert env[1][FALLBACK_GROUP]["vision_timeout_seconds"] == 20
        status, payload = save(
            env,
            {COMPRESS_PAYLOAD: {"max_edge": 1024}, "reference_fallback": {"enable": True}},
        )
        assert status == 200, payload
        for retired in ("target_kb", "min_bytes", "max_pixels"):
            assert retired not in env[1][COMPRESS_GROUP], retired
            assert retired not in payload[COMPRESS_PAYLOAD], retired
        assert "vision_timeout_seconds" not in env[1][FALLBACK_GROUP]

    def test_group_payload_must_be_object(self, env):
        before = copy.deepcopy(dict(env[1]))
        status, payload = save(env, {COMPRESS_PAYLOAD: ["enable"]})
        assert status == 400
        assert payload["error"]["field"] == COMPRESS_PAYLOAD
        assert "参考图压缩" in payload["message"]
        assert dict(env[1]) == before

    def test_save_compress_keeps_fallback_provider_and_other_keys(self, env):
        before_provider = copy.deepcopy(env[1]["providers"][0])
        status, payload = save(env, {COMPRESS_PAYLOAD: {"max_edge": 1024}})
        assert status == 200, payload
        assert env[1]["providers"][0] == before_provider
        assert env[1]["providers"][0]["api_keys"] == ["sk-main", "sk-backup"]
        assert env[1]["providers"][0]["extra_legacy"] == {"keep": True}
        assert env[1]["reference_fallback_config"]["max_retries_per_node"] == 2
        assert env[1]["optimizer_config"] == {"optimizer_provider_id": "", "vision_provider_id": ""}

    def test_save_fallback_keeps_compress_values(self, env):
        env[1][COMPRESS_GROUP] = dict(COMPRESS_DEFAULTS, enable=False, max_edge=0, target_mb=0.5)
        status, payload = save(env, {"reference_fallback": {"enable": True}})
        assert status == 200, payload
        assert env[1][COMPRESS_GROUP]["enable"] is False
        assert env[1][COMPRESS_GROUP]["max_edge"] == 0
        assert env[1][COMPRESS_GROUP]["target_mb"] == 0.5
        assert env[1]["reference_fallback_config"]["enable"] is True
        assert payload[COMPRESS_PAYLOAD]["target_mb"] == 0.5

    def test_both_groups_save_in_one_atomic_request(self, env):
        status, payload = save(
            env,
            {
                COMPRESS_PAYLOAD: {"enable": False, "max_edge": 0},
                "reference_fallback": {"enable": True, "max_retries_per_node": 3},
            },
        )
        assert status == 200, payload
        assert env[1][COMPRESS_GROUP]["max_edge"] == 0
        assert env[1]["reference_fallback_config"]["max_retries_per_node"] == 3
        assert env[1].saved == 1, "两组必须落在同一次 save_config()"

    def test_one_bad_group_rolls_back_the_other(self, env):
        before = copy.deepcopy(dict(env[1]))
        status, payload = save(
            env,
            {
                COMPRESS_PAYLOAD: {"max_edge": 1024},
                "reference_fallback": ["not-an-object"],
            },
        )
        assert status == 400
        assert payload["error"]["field"] == "reference_fallback"
        assert dict(env[1]) == before, "整单拒绝时压缩组不得被写入"

    def test_disk_round_trip_keeps_both_groups_and_secrets(self, env_disk):
        status, payload = save(
            env_disk,
            {COMPRESS_PAYLOAD: {"enable": False, "max_edge": 0, "target_mb": 0.0625}},
        )
        assert status == 200, payload
        stored = read_disk(env_disk)
        assert stored[COMPRESS_GROUP]["enable"] is False
        assert stored[COMPRESS_GROUP]["max_edge"] == 0
        assert stored[COMPRESS_GROUP]["target_mb"] == 0.0625
        assert stored["providers"][0]["api_keys"] == ["sk-main", "sk-backup"]
        assert stored["reference_fallback_config"]["max_retries_per_node"] == 2

    def test_write_failure_rolls_back_memory(self, env_disk):
        before = copy.deepcopy(dict(env_disk[1]))
        env_disk[1].fail = True
        status, payload = save(env_disk, {COMPRESS_PAYLOAD: {"enable": False}})
        assert status == 500
        assert payload["error"]["code"] == "config_write_failed"
        assert dict(env_disk[1]) == before
        if env_disk[2].exists():
            assert COMPRESS_GROUP not in read_disk(env_disk)


# ---------------------------------------------------------------- 百度共享组
class TestBaiduGroup:
    def test_schema_retains_group_defs_and_adds_only_the_studio_switches(self):
        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        schema_keys = list(schema[BAIDU_GROUP]["items"])
        new_switches = {"enable_color_enhance", "enable_contrast_enhance", "enable_dehaze"}
        assert set(schema_keys) - set(BAIDU_KEYS) == new_switches
        assert [key for key in schema_keys if key not in new_switches] == BAIDU_KEYS
        assert [field["key"] for field in GROUP_DEFS[BAIDU_GROUP]["fields"]] == BAIDU_KEYS

    def test_mask_round_trip_never_clears_the_pair(self, env):
        env[1][BAIDU_GROUP] = {"api_key": "AK_REAL", "secret_key": "SK_REAL"}
        state = get_state(env)
        body = {
            "baidu": {
                "api_key": state["baidu"]["api_key"],
                "secret_key": state["baidu"]["secret_key"],
                "enable_enhance": True,
            }
        }
        status, payload = save(env, body)
        assert status == 200, payload
        # 掩码回传 = 保留原值；explicit clear 才清空。
        assert env[1][BAIDU_GROUP]["api_key"] == "AK_REAL"
        assert env[1][BAIDU_GROUP]["secret_key"] == "SK_REAL"
        assert env[1][BAIDU_GROUP]["enable_enhance"] is True
        assert payload["baidu"]["api_key"] == MASK
        assert payload["baidu"]["secret_key"] == MASK
        assert payload["baidu"]["api_key_configured"] is True
        assert payload["baidu"]["secret_key_configured"] is True

    def test_empty_submission_keeps_stored_keys(self, env):
        env[1][BAIDU_GROUP] = {"api_key": "AK_REAL", "secret_key": "SK_REAL"}
        status, payload = save(env, {"baidu": {"api_key": "", "secret_key": "", "enable_upscale": True}})
        assert status == 200, payload
        assert env[1][BAIDU_GROUP]["api_key"] == "AK_REAL"
        assert env[1][BAIDU_GROUP]["secret_key"] == "SK_REAL"

    def test_new_value_replaces_only_that_key(self, env):
        env[1][BAIDU_GROUP] = {"api_key": "AK_REAL", "secret_key": "SK_REAL"}
        status, payload = save(env, {"baidu": {"api_key": "AK_NEW"}})
        assert status == 200, payload
        assert env[1][BAIDU_GROUP]["api_key"] == "AK_NEW"
        assert env[1][BAIDU_GROUP]["secret_key"] == "SK_REAL"

    def test_clear_flags_empty_both(self, env):
        env[1][BAIDU_GROUP] = {"api_key": "AK_REAL", "secret_key": "SK_REAL"}
        status, payload = save(env, {"baidu": {"clear_api_key": True, "clear_secret_key": True}})
        assert status == 200, payload
        # 清空 = 写入空字符串（宿主 Schema 只有 string 类型，删键会被自动补默认）。
        assert env[1][BAIDU_GROUP].get("api_key", "") == ""
        assert env[1][BAIDU_GROUP].get("secret_key", "") == ""
        assert payload["baidu"]["api_key"] == ""
        assert payload["baidu"]["api_key_configured"] is False

    def test_switch_on_without_pair_warns(self, env):
        status, payload = save(env, {"baidu": {"enable_enhance": True}})
        assert status == 200, payload
        warnings = [item for item in payload["warnings"] if item["code"] == "baidu_keys_incomplete"]
        assert len(warnings) == 1
        assert "两把 Key" in warnings[0]["message"] or "钥匙" in warnings[0]["message"]

    def test_retired_enhance_upscale_groups_are_ignored(self, env):
        env[1]["enhance_config"] = {"enable": True, "api_key": "OLD"}
        env[1]["upscale_config"] = {"enable": True}
        status, payload = save(env, {"baidu": {"max_image_mb": 6}})
        assert status == 200, payload
        assert payload["baidu"]["max_image_mb"] == 6
        assert payload["baidu"]["enable_enhance"] is False
        # 旧组的开关不得被当成新组开关。
        assert payload["baidu"]["configured"] is False


# ---------------------------------------------------------------- 前端（真实 app.js）
class TestCompressWebui:
    def test_v141_js_suite_runs_against_frozen_app_js(self):
        if not JS_TEST.exists():
            pytest.fail("缺少 test/test_webui_v141.js")
        result = subprocess.run(
            ["node", str(JS_TEST)],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "FAIL" not in result.stdout
        assert result.stdout.count("PASS") >= 10

    def test_studio_reference_controls_use_current_schema_fields(self):
        source = (REPO_ROOT / "pages" / "webui" / "app.js").read_text(encoding="utf-8")
        fields = json.loads(SCHEMA.read_text(encoding="utf-8"))
        for group in (COMPRESS_GROUP, FALLBACK_GROUP):
            for field in fields[group]["items"]:
                assert f'"{group}.{field}"' in source
        for retired in ("target_kb", "min_bytes", "max_pixels", "vision_timeout_seconds"):
            assert retired not in source
        for size in ("target_mb", "min_mb"):
            assert f'type="number" step="any" class="input" data-cfg-num="{COMPRESS_GROUP}.{size}"' in source

    def test_studio_settings_tabs_and_no_inline_script(self):
        html = (REPO_ROOT / "pages" / "webui" / "index.html").read_text(encoding="utf-8")
        settings = html[html.index('id="view-settings"'):html.index('id="save-bar"')]
        for tab in ("optimizer", "task", "reference", "baidu", "network"):
            assert f'data-sub="{tab}"' in settings
        assert 'id="settings-panel"' in settings
        assert '<script src="app.js"></script>' in html
        assert "<script>" not in html
