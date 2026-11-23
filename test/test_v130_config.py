"""v1.3.0：新配置组的默认值/钳制、节点新键与旧配置兼容。"""

import unittest

from imago_fusion.core.config import load_config, matches_template


def _node(**overrides):
    node = {
        "id": "node", "api_type": "openai_image",
        "base_url": "https://example.invalid/v1", "api_keys": ["key_demo"],
    }
    node.update(overrides)
    return node


class ReferenceFallbackDefaultsTests(unittest.TestCase):
    def test_missing_group_is_off_with_dictionary_defaults(self):
        cfg = load_config({"providers": [_node()]})
        fb = cfg.reference_fallback
        self.assertFalse(fb.enable)
        # v1.4.3：没有独立「识图超时」；降级阶段超时默认 0 = 继承节点超时。
        self.assertEqual(
            (fb.max_retries_per_node, fb.caption_max_chars, fb.timeout_seconds,
             fb.notify_user),
            (1, 200, 0, True),
        )
        self.assertFalse(hasattr(fb, "vision_timeout_seconds"))

    def test_group_is_clamped(self):
        cfg = load_config({
            "providers": [_node()],
            "reference_fallback_config": {
                "enable": True, "max_retries_per_node": 9, "caption_max_chars": 10,
                "timeout_seconds": 99999, "notify_user": False,
            },
        })
        self.assertEqual(cfg.reference_fallback.max_retries_per_node, 3)
        self.assertEqual(cfg.reference_fallback.caption_max_chars, 80)
        self.assertEqual(cfg.reference_fallback.timeout_seconds, 3600)
        self.assertFalse(cfg.reference_fallback.notify_user)

    def test_retries_clamp_bounds_and_strings(self):
        for raw, expected in ((-1, 0), (0, 0), ("2", 2), (4, 3), (None, 1)):
            cfg = load_config({
                "providers": [_node()],
                "reference_fallback_config": {"max_retries_per_node": raw},
            })
            self.assertEqual(cfg.reference_fallback.max_retries_per_node, expected, raw)


class ProviderNewKeyTests(unittest.TestCase):
    def test_enabled_and_thinking_are_loaded_but_node_params_are_retired(self):
        # v1.4.3：enabled/thinking 照读；节点级 custom_params 退役 —— 存量文本不再
        # 进入运行时（ProviderConfig 恒为空串），只能由迁移/人工删除。
        cfg = load_config({
            "providers": [_node(
                thinking="medium", custom_params="quality=low\nsize=3:4", enabled=False,
            )],
        })
        provider = cfg.providers[0]
        self.assertFalse(provider.enabled)
        self.assertEqual(provider.thinking, "medium")
        self.assertEqual(provider.custom_params, "")

    def test_invalid_thinking_falls_back_to_empty(self):
        cfg = load_config({"providers": [_node(thinking="turbo")]})
        self.assertEqual(cfg.providers[0].thinking, "")

    def test_disabled_native_still_needs_provider_id(self):
        cfg = load_config({"providers": [_node(
            api_type="astrbot_native", base_url="", api_keys=[], enabled=False,
        )]})
        self.assertEqual(cfg.providers, ())
        kept = load_config({"providers": [_node(
            api_type="astrbot_native", base_url="", api_keys=[],
            astrbot_provider_id="p", enabled=False,
        )]})
        self.assertFalse(kept.providers[0].enabled)

    def test_xai_type_is_accepted_and_old_types_are_kept(self):
        types = ["openai_image", "openai_chat", "gemini_official",
                 "dashscope_multimodal", "custom_endpoint", "xai_image"]
        nodes = [_node(id=f"n{index}", api_type=api_type) for index, api_type in enumerate(types)]
        cfg = load_config({"providers": nodes})
        self.assertEqual([item.api_type for item in cfg.providers], types)

    def test_incomplete_non_native_node_is_dropped(self):
        cfg = load_config({"providers": [
            _node(id="no_base", base_url=""), _node(id="no_key", api_keys=[]),
        ]})
        self.assertEqual(cfg.providers, ())

    def test_old_group_config_loads_with_retired_groups_ignored(self):
        # 老配置缺 v1.4.3 的新组也能加载；旧 enhance_config 不再点亮任何端点。
        cfg = load_config({
            "providers": [_node()],
            "enhance_config": {"enable": True},
            "task_config": {"inject_reference_note": False},
        })
        self.assertFalse(cfg.enhance.enabled)
        self.assertFalse(cfg.upscale.enabled)
        self.assertFalse(cfg.inject_reference_note)
        self.assertFalse(cfg.reference_fallback.enable)
        # 新组缺席时按默认（双关、Key 空、共享容量 10）。
        self.assertFalse(cfg.baidu.enable_enhance)
        self.assertEqual(cfg.baidu.max_image_mb, 10)


class TemplateMatchTests(unittest.TestCase):
    def test_disabled_template_node_is_ignored(self):
        cfg = load_config({"providers": [
            _node(id="tpl_node", api_type="openai_image", enabled=False),
            _node(id="other", api_type="openai_image"),
        ]})
        self.assertFalse(matches_template(cfg.providers, "tpl_node/model", enabled=True))
        self.assertTrue(matches_template(cfg.providers, "other/model", enabled=True))


if __name__ == "__main__":
    unittest.main()
