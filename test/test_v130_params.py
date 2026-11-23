"""v1.3.0：节点参数目录（catalog）、custom_params 解析与思考控制映射。"""

import unittest

from imago_fusion.core import params
from imago_fusion.core.config import API_TYPES
from imago_fusion.providers import ADAPTERS


class ProtocolStabilityTests(unittest.TestCase):
    """v1.4.3：节点级参数退役后，``core.params`` 只保留**协议与思考**的稳定契约。"""

    def test_seven_api_types_share_one_order(self):
        self.assertEqual(len(API_TYPES), 7)
        self.assertEqual(set(params.API_TYPE_ORDER), set(API_TYPES))
        self.assertEqual(set(ADAPTERS), set(params.API_TYPE_ORDER))
        # 稳定英文协议 ID：只改显示名，取值一个都不许翻译/改名。
        self.assertEqual(
            params.API_TYPE_ORDER,
            (
                "openai_image", "openai_chat", "gemini_official",
                "dashscope_multimodal", "custom_endpoint", "astrbot_native",
                "xai_image",
            ),
        )

    def test_thinking_carriers_cover_exactly_three_protocols(self):
        self.assertEqual(
            params.THINKING_CARRIERS,
            {
                "openai_image": "complexity",
                "openai_chat": "reasoning_effort",
                "gemini_official": "thinking_level",
            },
        )
        for api_type in params.API_TYPE_ORDER:
            expected = params.THINKING_CARRIERS.get(api_type, "")
            self.assertEqual(params.thinking_carrier(api_type), expected, api_type)
        self.assertEqual(params.thinking_carrier("unknown_type"), "")

    def test_thinking_values_and_labels_are_in_sync(self):
        self.assertEqual(tuple(params.THINKING_LABELS), params.THINKING_VALUES)
        self.assertEqual(params.THINKING_VALUES[0], "")
        self.assertTrue(params.THINKING_LABELS[""])
        for value in params.THINKING_VALUES[1:]:
            self.assertTrue(params.THINKING_LABELS[value], value)

    def test_node_level_param_surface_is_gone(self):
        # 退役面：旧目录/解析/合并 API 一个都不许留（否则就是运行时后门）。
        for name in (
            "PARAM_FIELDS", "API_TYPE_META", "CUSTOM_KEY", "RESERVED_PARAM_KEYS",
            "capabilities", "param_mode", "build_catalog", "parse_custom_params",
            "effective_params",
        ):
            self.assertFalse(hasattr(params, name), name)
        # 保留面：调用级参数仍是唯一入口。
        self.assertTrue(callable(params.request_params))
        self.assertIn("thinking", params.RESERVED_REQUEST_KEYS)


class RequestParamsTests(unittest.TestCase):
    """调用级 ``extra_params`` 的整理规则（节点级参数已退役，不再参与合并）。"""

    def test_unknown_keys_are_kept_verbatim(self):
        self.assertEqual(
            params.request_params({"quality": "low", "seed": "7", "providerOptions": '{"a":1}'}),
            {"quality": "low", "seed": "7", "providerOptions": '{"a":1}'},
        )

    def test_reserved_keys_never_leak_into_the_body(self):
        merged = params.request_params(
            {
                "url": "https://evil.invalid", "api_key": "AK", "token": "T",
                "references": "x", "thinking": "high", "model": "m",
                "size": "1:1", "quality": "low",
            },
            reserved={"size"},
        )
        self.assertEqual(merged, {"quality": "low"})

    def test_empty_values_are_dropped_only_when_asked(self):
        self.assertEqual(params.request_params({"quality": "", "seed": None}), {})
        self.assertEqual(
            params.request_params({"quality": "", "seed": None}, drop_empty=False),
            {"quality": "", "seed": None},
        )

    def test_false_and_zero_are_real_values(self):
        self.assertEqual(
            params.request_params({"prompt_extend": False, "seed": 0, "watermark": True}),
            {"prompt_extend": False, "seed": 0, "watermark": True},
        )

    def test_none_mapping_is_empty(self):
        self.assertEqual(params.request_params(None), {})

    def test_format_param_renders_scalars_for_wire(self):
        self.assertEqual(params.format_param(True), "true")
        self.assertEqual(params.format_param(False), "false")
        self.assertEqual(params.format_param(7), "7")
        self.assertEqual(params.format_param("x"), "x")


class ThinkingTests(unittest.TestCase):
    def test_empty_sends_nothing(self):
        self.assertEqual(params.resolve_thinking("openai_image", "m", "").carrier, "")

    def test_off_maps_per_openai_protocol(self):
        images = params.resolve_thinking("openai_image", "m", "off")
        self.assertEqual((images.carrier, images.value), ("complexity", "low"))
        chat = params.resolve_thinking("openai_chat", "m", "off")
        self.assertEqual((chat.carrier, chat.value), ("reasoning_effort", "none"))

    def test_gemini_off_warns_and_sends_nothing(self):
        decision = params.resolve_thinking("gemini_official", "gemini-3.1-flash-lite-image", "off")
        self.assertEqual(decision.carrier, "")
        self.assertIn("gemini_thinking_cannot_disable", decision.warnings)

    def test_gemini_only_declared_models_send(self):
        lite = params.resolve_thinking("gemini_official", "gemini-3.1-flash-lite-image", "medium")
        self.assertEqual((lite.carrier, lite.value), ("thinking_level", "HIGH"))
        pro = params.resolve_thinking("gemini_official", "gemini-3-pro-image", "high")
        self.assertEqual(pro.carrier, "")
        self.assertTrue(any("model_capability_undeclared" in line for line in pro.debug))

    def test_gemini_low_level_maps_minimal(self):
        decision = params.resolve_thinking("gemini_official", "gemini-3.1-flash-lite-image", "low")
        self.assertEqual(decision.value, "MINIMAL")

    def test_max_maps_to_strongest_supported(self):
        images = params.resolve_thinking("openai_image", "m", "max")
        chat = params.resolve_thinking("openai_chat", "m", "max")
        self.assertEqual(images.value, "high")
        self.assertEqual(chat.value, "xhigh")

    def test_unsupported_protocols_never_send(self):
        for api_type in ("xai_image", "dashscope_multimodal", "astrbot_native", "custom_endpoint"):
            decision = params.resolve_thinking(api_type, "m", "high")
            self.assertEqual(decision.carrier, "", api_type)
            self.assertTrue(decision.debug, api_type)

    def test_invalid_value_is_ignored(self):
        decision = params.resolve_thinking("openai_image", "m", "turbo")
        self.assertEqual(decision.carrier, "")
        self.assertTrue(any("invalid_value" in line for line in decision.debug))

    def test_ratio_helpers(self):
        self.assertEqual(params.gemini_aspect_ratio("1024x1536"), "2:3")
        self.assertEqual(params.gemini_aspect_ratio("16:9"), "16:9")
        self.assertEqual(params.gemini_aspect_ratio("auto"), "")
        self.assertEqual(params.xai_aspect_ratio("1280x720"), "16:9")
        self.assertEqual(params.xai_aspect_ratio("2048x2048"), "1:1")
        self.assertEqual(params.xai_aspect_ratio("auto"), "auto")
        self.assertEqual(params.format_param(True), "true")


if __name__ == "__main__":
    unittest.main()
