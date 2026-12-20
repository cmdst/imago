"""v1.4.3 新 Schema、配置读取与节点/百度共享契约的合成测试。

所有 fixture 都是合成值（``AK_TEST`` / ``SK_TEST`` / ``.invalid``），不读取生产
配置、不发起网络请求、不写用户素材。目标是把迁移器放行后的形状固定下来：

* 新 ``baidu_config`` 只有一套凭据，增强/放大各自开关且默认不计费；
* 共享容量/超时/代理不放大端点硬限；
* 参考压缩的容量键统一为 MB（1 MB = 1,048,576 B）；
* 七种协议（含无需 URL/Key 的 ``astrbot_native``）与自设地址可识别。
"""

from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))

from imago_fusion.core.config import load_config  # noqa: E402
from imago_fusion.core.models import (  # noqa: E402
    COMPRESS_MAX_PIXELS,
    DEFAULT_FALLBACK_CAPTION_PROMPT,
    ENHANCE_MAX_ASPECT,
    ENHANCE_MAX_EDGE_PX,
    UPSCALE_MAX_PIXELS,
    ReferenceCompressConfig,
    ReferenceFallbackConfig,
)
from imago_fusion.core.params import API_TYPE_ORDER  # noqa: E402
from imago_fusion.core.provider_defaults import (  # noqa: E402
    PROVIDER_TYPE_DEFAULTS,
    provider_labels,
    provider_type_defaults,
    provider_type_order,
)
from imago_fusion.services.scheduler import FALLBACK_CAPTION_SYSTEM  # noqa: E402


def _load_migrator():
    path = ROOT / "tools" / "migrate_v143.py"
    spec = importlib.util.spec_from_file_location("migrate_v143_for_schema_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


MIGRATE = _load_migrator()
SCHEMA = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))


def _provider(api_type: str = "openai_image", **overrides):
    node = {
        "id": f"node-{api_type}",
        "api_type": api_type,
        "base_url": "https://example.invalid/v1",
        "api_keys": ["KEY_TEST"],
    }
    if api_type == "astrbot_native":
        node = {
            "id": "node-native",
            "api_type": "astrbot_native",
            "base_url": "",
            "api_keys": [],
            "astrbot_provider_id": "provider-native-test",
        }
    node.update(overrides)
    return node


def _raw(**overrides):
    base = {
        "log_with_bot_id": True,
        "providers": [_provider()],
        "optimizer_config": {
            "enable_optimizer": True,
            "optimizer_provider_id": "",
            "vision_provider_id": "",
            "optimizer_prompt": "合成副脑提示词",
            "optimizer_style": "default(通用)",
            "optimize_plain_draw": False,
            "fallback_style_injection": False,
        },
        "quota_config": {"enable_quota": False},
        "task_config": {"generation_timeout": 300},
        "storage_config": {"max_upload_mb": 20},
        "reference_fallback_config": {"enable": False},
        "reference_compress_config": {"enable": True},
        "baidu_config": {"api_key": "", "secret_key": ""},
        "proxy_url": "",
        "template_override": False,
    }
    base.update(overrides)
    return base


class SchemaShapeTests(unittest.TestCase):
    def test_root_groups_match_current_contract(self):
        self.assertEqual(
            list(SCHEMA),
            [
                "log_with_bot_id",
                "providers",
                "optimizer_config",
                "reference_decision_config",
                "finished_library_config",
                "prompt_config",
                "image_review_config",
                "quota_config",
                "task_config",
                "persona_config",
                "storage_config",
                "reference_fallback_config",
                "reference_compress_config",
                "baidu_config",
                "proxy_url",
                "template_override",
            ],
        )
        self.assertNotIn("enhance_config", SCHEMA)
        self.assertNotIn("upscale_config", SCHEMA)

    def test_retired_keys_are_absent_from_schema(self):
        self.assertNotIn("reference_caption", SCHEMA["optimizer_config"]["items"])
        self.assertNotIn("llm_caption_cm_context", SCHEMA["task_config"]["items"])
        self.assertNotIn("vision_timeout_seconds", SCHEMA["reference_fallback_config"]["items"])
        self.assertNotIn("custom_params", SCHEMA["providers"]["templates"]["provider"]["items"])
        for key in ("target_kb", "min_bytes", "max_pixels"):
            self.assertNotIn(key, SCHEMA["reference_compress_config"]["items"])

    def test_baidu_group_has_exactly_one_pair_and_shared_settings(self):
        items = SCHEMA["baidu_config"]["items"]
        self.assertEqual(
            list(items),
            [
                "api_key",
                "secret_key",
                "enable_enhance",
                "enable_color_enhance",
                "enable_contrast_enhance",
                "enable_dehaze",
                "enable_upscale",
                "timeout_seconds",
                "enable_proxy",
                "max_image_mb",
            ],
        )
        expected = {
            "api_key": "",
            "secret_key": "",
            "enable_enhance": False,
            "enable_color_enhance": False,
            "enable_contrast_enhance": False,
            "enable_dehaze": False,
            "enable_upscale": False,
            "timeout_seconds": 20,
            "enable_proxy": False,
            "max_image_mb": 10,
        }
        self.assertEqual({key: item["default"] for key, item in items.items()}, expected)
        self.assertEqual(items["max_image_mb"]["type"], "int")
        self.assertEqual(items["timeout_seconds"]["type"], "int")

    def test_fallback_schema_matches_runtime_defaults(self):
        items = SCHEMA["reference_fallback_config"]["items"]
        self.assertEqual(
            list(items),
            [
                "enable",
                "max_retries_per_node",
                "caption_max_chars",
                "caption_prompt",
                "timeout_seconds",
                "notify_user",
            ],
        )
        self.assertEqual(items["caption_prompt"]["default"], DEFAULT_FALLBACK_CAPTION_PROMPT)
        self.assertEqual(items["caption_prompt"]["default"], FALLBACK_CAPTION_SYSTEM)
        self.assertEqual(items["timeout_seconds"]["default"], 0)
        fb = ReferenceFallbackConfig()
        for key, item in items.items():
            self.assertEqual(item["default"], getattr(fb, key), key)
        self.assertEqual(fb.caption_prompt, DEFAULT_FALLBACK_CAPTION_PROMPT)

    def test_compress_schema_uses_exact_mb_and_no_configurable_pixels(self):
        items = SCHEMA["reference_compress_config"]["items"]
        self.assertEqual(
            list(items),
            ["enable", "max_edge", "jpeg_quality", "keep_alpha", "target_mb", "min_mb"],
        )
        self.assertEqual(items["target_mb"]["type"], "float")
        self.assertEqual(items["target_mb"]["default"], 0.125)
        self.assertEqual(items["min_mb"]["type"], "float")
        self.assertEqual(items["min_mb"]["default"], 0.03125)
        cfg = ReferenceCompressConfig()
        self.assertEqual(cfg.target_bytes, 128 * 1024)
        self.assertEqual(cfg.min_bytes, 32 * 1024)
        self.assertEqual(cfg.max_pixels, COMPRESS_MAX_PIXELS)
        self.assertFalse(hasattr(cfg, "target_kb"))
        self.assertFalse(hasattr(cfg, "max_pixels_config"))

    def test_provider_template_has_seven_protocols_in_stable_order(self):
        template = SCHEMA["providers"]["templates"]["provider"]["items"]
        self.assertEqual(
            list(template),
            [
                "id",
                "api_type",
                "base_url",
                "api_keys",
                "astrbot_provider_id",
                "stream",
                "enable_proxy",
                "fallback_order",
                "model",
                "reference_image_limit",
                "available_models",
                "default_size",
                "timeout",
                "enabled",
                "thinking",
            ],
        )
        self.assertEqual(tuple(template["api_type"]["options"]), API_TYPE_ORDER)
        self.assertEqual(len(API_TYPE_ORDER), 7)


class BaiduSharedConfigTests(unittest.TestCase):
    def test_default_is_one_disabled_pair_and_never_bills(self):
        cfg = load_config(_raw(baidu_config={}))
        self.assertEqual(cfg.baidu.api_key, "")
        self.assertEqual(cfg.baidu.secret_key, "")
        self.assertFalse(cfg.baidu.enable_enhance)
        self.assertFalse(cfg.baidu.enable_upscale)
        self.assertFalse(cfg.baidu.configured)
        self.assertFalse(cfg.enhance.enabled)
        self.assertFalse(cfg.upscale.enabled)
        self.assertFalse(cfg.enhance.configured)
        self.assertFalse(cfg.upscale.configured)

    def test_one_pair_and_two_switches_share_credentials_but_not_billing(self):
        cfg = load_config(
            _raw(
                baidu_config={
                    "api_key": "AK_TEST",
                    "secret_key": "SK_TEST",
                    "enable_enhance": True,
                    "enable_upscale": False,
                    "timeout_seconds": 33,
                    "enable_proxy": True,
                    "max_image_mb": 7,
                }
            )
        )
        self.assertTrue(cfg.baidu.configured)
        self.assertEqual((cfg.enhance.api_key, cfg.upscale.api_key), ("AK_TEST", "AK_TEST"))
        self.assertEqual((cfg.enhance.secret_key, cfg.upscale.secret_key), ("SK_TEST", "SK_TEST"))
        self.assertTrue(cfg.enhance.enabled)
        self.assertFalse(cfg.upscale.enabled)
        self.assertTrue(cfg.enhance.configured)
        self.assertFalse(cfg.upscale.configured)
        self.assertEqual(cfg.enhance.timeout_seconds, 33)
        self.assertEqual(cfg.upscale.timeout_seconds, 33)
        self.assertTrue(cfg.enhance.enable_proxy)
        self.assertTrue(cfg.upscale.enable_proxy)
        self.assertEqual(cfg.enhance.max_image_mb, 7)
        self.assertEqual(cfg.upscale.max_image_mb, 4)

    def test_shared_capacity_never_relaxes_endpoint_hard_limits(self):
        wide = load_config(_raw(baidu_config={"max_image_mb": 10}))
        self.assertEqual(wide.enhance.max_image_mb, 10)
        self.assertEqual(wide.upscale.max_image_mb, 4)
        self.assertEqual(wide.enhance.max_edge, ENHANCE_MAX_EDGE_PX)
        self.assertEqual(wide.enhance.max_aspect, ENHANCE_MAX_ASPECT)
        self.assertEqual(wide.upscale.max_pixels, UPSCALE_MAX_PIXELS)
        self.assertEqual(wide.enhance.max_raw_bytes, 7_864_320)
        self.assertEqual(wide.upscale.max_raw_bytes, 3_145_728)

        tight = load_config(_raw(baidu_config={"max_image_mb": 1}))
        self.assertEqual(tight.enhance.max_image_mb, 1)
        self.assertEqual(tight.upscale.max_image_mb, 1)

        clamped = load_config(_raw(baidu_config={"max_image_mb": 99, "timeout_seconds": 999}))
        self.assertEqual(clamped.baidu.max_image_mb, 10)
        self.assertEqual(clamped.baidu.timeout_seconds, 60)

    def test_old_baidu_groups_are_ignored_by_runtime(self):
        raw = _raw(
            enhance_config={
                "enable": True,
                "api_key": "OLD_AK",
                "secret_key": "OLD_SK",
                "max_image_mb": 9,
            },
            upscale_config={
                "enable": True,
                "api_key": "OLD_AK",
                "secret_key": "OLD_SK",
                "max_pixels": 3_000_000,
            },
        )
        cfg = load_config(raw)
        self.assertFalse(cfg.baidu.configured)
        self.assertFalse(cfg.enhance.enabled)
        self.assertFalse(cfg.upscale.enabled)
        self.assertEqual(cfg.enhance.max_image_mb, 10)
        self.assertEqual(cfg.upscale.max_image_mb, 4)
        self.assertEqual(cfg.upscale.max_pixels, UPSCALE_MAX_PIXELS)
        self.assertEqual(cfg.enhance.api_key, "")

    def test_old_compress_keys_are_ignored_and_mb_is_exact(self):
        cfg = load_config(
            _raw(
                reference_compress_config={
                    "enable": False,
                    "target_kb": 999,
                    "min_bytes": 1,
                    "target_mb": 0.1,
                    "min_mb": 0.01,
                }
            )
        )
        self.assertFalse(cfg.reference_compress.enable)
        self.assertEqual(cfg.reference_compress.target_mb, 0.1)
        self.assertEqual(cfg.reference_compress.target_bytes, 104_858)
        self.assertEqual(cfg.reference_compress.min_mb, 0.01)
        self.assertEqual(cfg.reference_compress.min_bytes, 10_486)

    def test_retired_fallback_and_caption_keys_are_ignored(self):
        cfg = load_config(
            _raw(
                optimizer_config={"reference_caption": True},
                task_config={"llm_caption_cm_context": True},
                reference_fallback_config={
                    "enable": True,
                    "vision_timeout_seconds": 5,
                    "caption_prompt": "   ",
                    "timeout_seconds": 12,
                    "notify_user": False,
                },
            )
        )
        # 退役键只在迁移器里被识别；运行时连字段都没有，配置里出现也读不到。
        self.assertFalse(hasattr(cfg, "reference_caption"))
        self.assertFalse(hasattr(cfg, "llm_caption_cm_context"))
        self.assertTrue(cfg.reference_fallback.enable)
        self.assertEqual(cfg.reference_fallback.timeout_seconds, 12)
        # 旧「识图超时」已退役：降级阶段只有一个共享超时。
        self.assertFalse(hasattr(cfg.reference_fallback, "vision_timeout_seconds"))
        self.assertEqual(cfg.reference_fallback.caption_prompt, DEFAULT_FALLBACK_CAPTION_PROMPT)
        self.assertFalse(cfg.reference_fallback.notify_user)

    def test_nonblank_caption_prompt_is_preserved(self):
        cfg = load_config(
            _raw(reference_fallback_config={"caption_prompt": "自定义合成描述"})
        )
        self.assertEqual(cfg.reference_fallback.caption_prompt, "自定义合成描述")


class ProviderCatalogTests(unittest.TestCase):
    def test_catalog_covers_all_seven_protocols_with_exact_handoff(self):
        self.assertEqual(provider_type_order(), API_TYPE_ORDER)
        self.assertEqual(len(PROVIDER_TYPE_DEFAULTS), 7)
        self.assertEqual(
            provider_labels(),
            {
                "openai_image": "OpenAI 图像接口",
                "openai_chat": "OpenAI 对话接口",
                "gemini_official": "Gemini 官方接口",
                "dashscope_multimodal": "百炼多模态接口",
                "custom_endpoint": "自定义 JSON 接口",
                "astrbot_native": "AstrBot 原生服务",
                "xai_image": "xAI 图像接口",
            },
        )
        native = provider_type_defaults("astrbot_native")
        self.assertIsNotNone(native)
        assert native is not None
        self.assertFalse(native.requires_base_url)
        self.assertFalse(native.requires_api_keys)
        self.assertTrue(native.requires_provider_id)
        self.assertEqual(
            provider_type_defaults("gemini_official").default_base_url,
            "https://generativelanguage.googleapis.com/v1beta",
        )
        self.assertEqual(
            provider_type_defaults("dashscope_multimodal").default_base_url,
            "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
        )
        self.assertIsNone(provider_type_defaults("not_a_protocol"))

    def test_all_protocols_and_self_hosted_url_are_recognized(self):
        providers = [
            _provider(
                api_type,
                id=f"p-{api_type}",
                **(
                    {"base_url": "https://self-hosted.invalid/own/path"}
                    if api_type == "custom_endpoint"
                    else {}
                ),
            )
            for api_type in API_TYPE_ORDER
        ]
        cfg = load_config(_raw(providers=providers))
        self.assertEqual([p.api_type for p in cfg.providers], list(API_TYPE_ORDER))
        self.assertEqual([p.id for p in cfg.providers], [f"p-{t}" for t in API_TYPE_ORDER])
        custom = next(p for p in cfg.providers if p.api_type == "custom_endpoint")
        self.assertEqual(custom.base_url, "https://self-hosted.invalid/own/path")
        native = next(p for p in cfg.providers if p.api_type == "astrbot_native")
        self.assertEqual(native.astrbot_provider_id, "provider-native-test")
        self.assertEqual((native.base_url, native.api_keys), ("", ()))

    def test_old_custom_params_key_is_not_loaded(self):
        cfg = load_config(
            _raw(providers=[_provider(custom_params="quality=high\nsize=1:1")])
        )
        self.assertEqual(cfg.providers[0].custom_params, "")


class MigrationHandoffTests(unittest.TestCase):
    def test_migrated_baidu_shape_loads_with_same_pair_and_switches(self):
        plan = MIGRATE.build_plan(
            {
                "enhance_config": {
                    "enable": True,
                    "api_key": "AK_TEST",
                    "secret_key": "SK_TEST",
                    "max_image_mb": 8,
                    "max_edge": 5000,
                    "max_aspect": 4.0,
                    "timeout_seconds": 20,
                    "enable_proxy": False,
                },
                "upscale_config": {
                    "enable": False,
                    "api_key": "AK_TEST",
                    "secret_key": "SK_TEST",
                    "max_image_mb": 4,
                    "max_pixels": 4_000_000,
                    "timeout_seconds": 20,
                    "enable_proxy": False,
                },
                "reference_fallback_config": {"enable": False},
                "reference_compress_config": {"target_kb": 128, "min_bytes": 32768},
            }
        )
        self.assertEqual(plan.blocks, [])
        self.assertNotIn("enhance_config", plan.config)
        self.assertNotIn("upscale_config", plan.config)
        cfg = load_config(plan.config)
        self.assertEqual((cfg.baidu.api_key, cfg.baidu.secret_key), ("AK_TEST", "SK_TEST"))
        self.assertTrue(cfg.baidu.enable_enhance)
        self.assertFalse(cfg.baidu.enable_upscale)
        self.assertEqual(cfg.baidu.max_image_mb, 8)
        self.assertEqual(cfg.enhance.max_image_mb, 8)
        self.assertEqual(cfg.upscale.max_image_mb, 4)
        self.assertFalse(cfg.upscale.configured)
        self.assertEqual(cfg.enhance.max_edge, 5000)
        self.assertEqual(cfg.upscale.max_pixels, 4_000_000)

    def test_migrated_compress_mb_is_byte_exact_and_loads(self):
        plan = MIGRATE.build_plan(
            {"reference_compress_config": {"target_kb": 128, "min_bytes": 32768}}
        )
        self.assertEqual(plan.blocks, [])
        compressed = plan.config["reference_compress_config"]
        self.assertEqual(compressed["target_mb"], 0.125)
        self.assertEqual(compressed["min_mb"], 0.03125)
        cfg = load_config(plan.config)
        self.assertEqual(cfg.reference_compress.target_bytes, 131_072)
        self.assertEqual(cfg.reference_compress.min_bytes, 32_768)
        self.assertEqual(cfg.reference_compress.max_pixels, COMPRESS_MAX_PIXELS)
        self.assertEqual(COMPRESS_MAX_PIXELS, 16_777_216)

    def test_blank_caption_prompt_falls_back_to_schema_default(self):
        plan = MIGRATE.build_plan(
            {"reference_fallback_config": {"caption_prompt": "   "}}
        )
        self.assertEqual(plan.blocks, [])
        self.assertNotIn("caption_prompt", plan.config["reference_fallback_config"])
        cfg = load_config(plan.config)
        self.assertEqual(cfg.reference_fallback.caption_prompt, DEFAULT_FALLBACK_CAPTION_PROMPT)

    def test_schema_and_model_defaults_match_for_every_retained_group(self):
        cfg = load_config({})
        for group, obj in (
            ("baidu_config", cfg.baidu),
            ("reference_fallback_config", cfg.reference_fallback),
            ("reference_compress_config", cfg.reference_compress),
        ):
            for key, item in SCHEMA[group]["items"].items():
                self.assertEqual(item["default"], getattr(obj, key), f"{group}.{key}")


class CapacityConversionTests(unittest.TestCase):
    def test_mb_conversion_is_exact_for_old_thresholds(self):
        cases = {
            0.03125: 32_768,
            0.125: 131_072,
            0.1: 104_858,
            0.5: 524_288,
            1.0: 1_048_576,
            2.0: 2_097_152,
        }
        for mb, expected in cases.items():
            cfg = ReferenceCompressConfig(target_mb=mb, min_mb=mb)
            self.assertEqual(cfg.target_bytes, expected, mb)
            self.assertEqual(cfg.min_bytes, expected, mb)

    def test_clamps_keep_values_inside_schema_ranges(self):
        low = ReferenceCompressConfig(target_mb=0.0, min_mb=-1.0)
        self.assertEqual(low.target_mb, 0.0)
        self.assertEqual(low.min_mb, -1.0)
        high = ReferenceCompressConfig(target_mb=99.0, min_mb=99.0)
        self.assertEqual(high.target_mb, 99.0)
        self.assertEqual(high.min_mb, 99.0)
        # 配置层的 clamp 由 load_config 负责，模型本身保持精确浮点。
        cfg = load_config(_raw(reference_compress_config={"target_mb": 99, "min_mb": 99}))
        self.assertEqual(cfg.reference_compress.target_mb, 2.0)
        self.assertEqual(cfg.reference_compress.min_mb, 1.0)


if __name__ == "__main__":
    unittest.main()
