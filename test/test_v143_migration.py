"""Synthetic, isolated tests for the v1.4.2 -> v1.4.3 config migrator.

The migrator is an operations artifact: it must not import plugin code, must
never read a real config, and must never print a credential.  Every fixture
here is synthetic (``AK_TEST`` / ``SK_TEST`` / ``.invalid``).
"""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))

from imago_fusion.tools.migrate_v143 import (  # noqa: E402
    BOM,
    DEFAULT_BACKUP_SUFFIX,
    Report,
    build_plan,
    migrate_file,
)

AK = "AK_TEST"
SK = "SK_TEST"


def _old_pair(api_key: str = AK, secret_key: str = SK) -> dict[str, str]:
    return {"api_key": api_key, "secret_key": secret_key}


def _provider(**overrides):
    item = {
        "id": "node_a",
        "api_type": "openai_image",
        "base_url": "https://example.invalid/v1",
        "api_keys": "key_test",
        "default_size": "",
    }
    item.update(overrides)
    return item


def _block_paths(plan) -> list[str]:
    return [block.path for block in plan.blocks]


def _baidu(plan) -> dict:
    assert plan.config is not None
    return plan.config["baidu_config"]


class BaiduMappingTests(unittest.TestCase):
    def test_defaults_only(self):
        plan = build_plan({"enhance_config": {}, "upscale_config": {}})
        self.assertEqual(plan.blocks, [])
        self.assertEqual(
            _baidu(plan),
            {
                "api_key": "",
                "secret_key": "",
                "enable_enhance": False,
                "enable_upscale": False,
                "timeout_seconds": 20,
                "enable_proxy": False,
                "max_image_mb": 10,
            },
        )
        self.assertNotIn("enhance_config", plan.config)
        self.assertNotIn("upscale_config", plan.config)

    def test_identical_pairs_merge_byte_for_byte(self):
        plan = build_plan(
            {
                "enhance_config": _old_pair("A/B:+?=&", "S e c"),
                "upscale_config": _old_pair("A/B:+?=&", "S e c"),
            }
        )
        self.assertEqual(plan.blocks, [])
        self.assertEqual(_baidu(plan)["api_key"], "A/B:+?=&")
        self.assertEqual(_baidu(plan)["secret_key"], "S e c")

    def test_half_pair_blocks(self):
        plan = build_plan({"enhance_config": {"api_key": AK}})
        self.assertEqual(_block_paths(plan), ["enhance_config.api_key"])
        self.assertEqual(plan.blocks[0].reason, "half_pair")
        self.assertIsNone(plan.config)

    def test_two_different_pairs_block(self):
        plan = build_plan(
            {
                "enhance_config": _old_pair(AK, SK),
                "upscale_config": _old_pair("AK_OTHER", "SK_OTHER"),
            }
        )
        self.assertEqual(_block_paths(plan), ["baidu_config.api_key"])
        self.assertEqual(plan.blocks[0].reason, "pair_conflict")

    def test_blank_and_ambiguous_credentials_block_without_echo(self):
        for value, reason in (("   ", "blank_credential"), (" a ", "ambiguous_whitespace")):
            plan = build_plan({"enhance_config": {"api_key": value, "secret_key": SK}})
            self.assertEqual(plan.blocks[0].reason, reason)
            self.assertNotIn(value, plan.blocks[0].render())

    def test_non_string_credential_blocks(self):
        plan = build_plan({"enhance_config": {"api_key": 5, "secret_key": SK}})
        self.assertEqual(plan.blocks[0].reason, "type_invalid")

    def test_billing_guard(self):
        plan = build_plan(
            {
                "enhance_config": {"enable": True},
                "upscale_config": _old_pair(),
            }
        )
        self.assertEqual(_block_paths(plan), ["baidu_config.api_key"])
        self.assertEqual(plan.blocks[0].reason, "would_activate_billing")

    def test_disabled_switch_without_pair_does_not_trigger_billing(self):
        plan = build_plan(
            {
                "enhance_config": {"enable": False},
                "upscale_config": _old_pair(),
            }
        )
        self.assertEqual(plan.blocks, [])
        self.assertEqual(_baidu(plan)["api_key"], AK)
        self.assertFalse(_baidu(plan)["enable_enhance"])

    def test_old_switch_is_mapped(self):
        plan = build_plan(
            {
                "enhance_config": {"enable": True, **_old_pair()},
                "upscale_config": {"enable": False, **_old_pair()},
            }
        )
        self.assertTrue(_baidu(plan)["enable_enhance"])
        self.assertFalse(_baidu(plan)["enable_upscale"])

    def test_unknown_key_in_retired_group_blocks_without_echo(self):
        plan = build_plan(
            {
                "enhance_config": {
                    **_old_pair(),
                    "mystery_key": "SECRET_VALUE",
                }
            }
        )
        self.assertEqual(_block_paths(plan), ["enhance_config"])
        self.assertEqual(plan.blocks[0].reason, "unknown_key")
        rendered = plan.blocks[0].render()
        self.assertNotIn("mystery", rendered)
        self.assertNotIn("SECRET_VALUE", rendered)

    def test_old_group_must_be_object(self):
        plan = build_plan({"enhance_config": []})
        self.assertEqual(plan.blocks[0].reason, "not_object")


class CapabilityTests(unittest.TestCase):
    def test_only_upscale_constrained_uses_ten(self):
        plan = build_plan(
            {"upscale_config": {"enable": True, "max_image_mb": 4, **_old_pair()}}
        )
        self.assertEqual(_baidu(plan)["max_image_mb"], 10)

    def test_enhance_eight_and_upscale_four_uses_eight(self):
        plan = build_plan(
            {
                "enhance_config": {"enable": True, "max_image_mb": 8, **_old_pair()},
                "upscale_config": {"enable": True, "max_image_mb": 4, **_old_pair()},
            }
        )
        self.assertEqual(_baidu(plan)["max_image_mb"], 8)

    def test_enhance_ten_and_upscale_three_blocks(self):
        plan = build_plan(
            {
                "enhance_config": {"enable": True, "max_image_mb": 10, **_old_pair()},
                "upscale_config": {"enable": True, "max_image_mb": 3, **_old_pair()},
            }
        )
        self.assertEqual(_block_paths(plan), ["baidu_config.max_image_mb"])
        self.assertEqual(plan.blocks[0].reason, "no_equivalent_capacity")

    def test_disabled_explicit_nondefault_constrains(self):
        plan = build_plan({"enhance_config": {"max_image_mb": 5}})
        self.assertEqual(_baidu(plan)["max_image_mb"], 5)

    def test_disabled_default_upscale_capacity_does_not_vote(self):
        plan = build_plan(
            {
                "baidu_config": {"max_image_mb": 3},
                "upscale_config": {"max_image_mb": 4},
            }
        )
        self.assertEqual(plan.blocks, [])
        self.assertEqual(_baidu(plan)["max_image_mb"], 3)

    def test_disabled_upscale_nondefault_capacity_constrains(self):
        plan = build_plan(
            {
                "baidu_config": {"max_image_mb": 4},
                "upscale_config": {"max_image_mb": 3},
            }
        )
        self.assertEqual(_block_paths(plan), ["baidu_config.max_image_mb"])
        self.assertEqual(plan.blocks[0].reason, "conflict_old_effective")

    def test_pair_alone_constrains_capacity(self):
        plan = build_plan(
            {
                "enhance_config": {"max_image_mb": 8, **_old_pair()},
                "upscale_config": {"max_image_mb": 4, **_old_pair()},
            }
        )
        self.assertEqual(_baidu(plan)["max_image_mb"], 8)

    def test_timeout_equal_and_conflict(self):
        plan = build_plan(
            {
                "enhance_config": {"timeout_seconds": 30, **_old_pair()},
                "upscale_config": {"timeout_seconds": 30, **_old_pair()},
            }
        )
        self.assertEqual(_baidu(plan)["timeout_seconds"], 30)

        plan = build_plan(
            {
                "enhance_config": {"timeout_seconds": 10, **_old_pair()},
                "upscale_config": {"timeout_seconds": 30, **_old_pair()},
            }
        )
        self.assertEqual(plan.blocks[0].reason, "no_equivalent_timeout")

    def test_proxy_true_and_conflict(self):
        plan = build_plan(
            {
                "enhance_config": {"enable_proxy": True, **_old_pair()},
                "upscale_config": {"enable_proxy": True, **_old_pair()},
            }
        )
        self.assertTrue(_baidu(plan)["enable_proxy"])

        plan = build_plan(
            {
                "enhance_config": {"enable_proxy": True, **_old_pair()},
                "upscale_config": {"enable_proxy": False, **_old_pair()},
            }
        )
        self.assertEqual(plan.blocks[0].reason, "no_equivalent_proxy")

    def test_new_explicit_values_without_old_constraints(self):
        plan = build_plan(
            {
                "baidu_config": {
                    "api_key": AK,
                    "secret_key": SK,
                    "timeout_seconds": 15,
                    "enable_proxy": True,
                    "max_image_mb": 9,
                    "enable_enhance": True,
                }
            }
        )
        self.assertEqual(plan.blocks, [])
        baidu = _baidu(plan)
        self.assertEqual(baidu["timeout_seconds"], 15)
        self.assertTrue(baidu["enable_proxy"])
        self.assertEqual(baidu["max_image_mb"], 9)
        self.assertTrue(baidu["enable_enhance"])

    def test_new_explicit_conflicts_with_old_effective(self):
        plan = build_plan(
            {
                "baidu_config": {"timeout_seconds": 15},
                "enhance_config": {"timeout_seconds": 10, **_old_pair()},
            }
        )
        self.assertEqual(plan.blocks[0].reason, "conflict_old_effective")

    def test_new_explicit_switch_must_not_disable_old_enabled(self):
        plan = build_plan(
            {
                "baidu_config": {"enable_enhance": False},
                "enhance_config": {"enable": True, **_old_pair()},
            }
        )
        self.assertEqual(plan.blocks[0].reason, "conflict_old_effective")

    def test_new_credentials(self):
        plan = build_plan({"baidu_config": _old_pair()})
        self.assertEqual(_baidu(plan)["api_key"], AK)

        plan = build_plan(
            {"enhance_config": _old_pair(), "baidu_config": _old_pair("NEW_AK", "NEW_SK")}
        )
        self.assertEqual(plan.blocks[0].reason, "pair_conflict")

        plan = build_plan(
            {"enhance_config": _old_pair(), "baidu_config": {"api_key": "", "secret_key": ""}}
        )
        self.assertEqual(plan.blocks[0].reason, "explicit_empty_conflicts_old")

        plan = build_plan({"baidu_config": {"api_key": AK}})
        self.assertEqual(plan.blocks[0].reason, "half_pair")

        plan = build_plan({"baidu_config": {"api_key": None, "secret_key": None}})
        self.assertEqual(plan.blocks[0].reason, "type_invalid")

    def test_unknown_new_key_blocks(self):
        plan = build_plan({"baidu_config": {"future_key": {"a": 1}}})
        self.assertIsNone(plan.config)
        self.assertEqual(_block_paths(plan), ["baidu_config"])
        self.assertEqual(plan.blocks[0].reason, "unknown_target_key")

    def test_old_enabled_without_credentials_is_migratable(self):
        for group, flag in (
            ("enhance_config", "enable_enhance"),
            ("upscale_config", "enable_upscale"),
        ):
            plan = build_plan({group: {"enable": True}})
            self.assertEqual(plan.blocks, [], group)
            baidu = _baidu(plan)
            self.assertTrue(baidu[flag], group)
            self.assertEqual((baidu["api_key"], baidu["secret_key"]), ("", ""), group)

    def test_old_dormant_pair_does_not_authorize_new_flag(self):
        plan = build_plan(
            {
                "enhance_config": _old_pair(),
                "upscale_config": {"enable": False},
                "baidu_config": {"enable_upscale": True},
            }
        )
        self.assertIsNone(plan.config)
        self.assertEqual(_block_paths(plan), ["baidu_config.api_key"])
        self.assertEqual(plan.blocks[0].reason, "would_activate_billing")

    def test_old_enabled_without_pair_does_not_gain_new_pair(self):
        plan = build_plan(
            {
                "enhance_config": {"enable": True},
                "baidu_config": _old_pair(),
            }
        )
        self.assertIsNone(plan.config)
        self.assertEqual(plan.blocks[0].reason, "would_activate_billing")

    def test_old_enabled_without_pair_plus_new_other_endpoint_is_not_billable(self):
        # No complete pair exists after migration, so neither endpoint can bill;
        # preserving both switches must not be rejected as a billing escalation.
        plan = build_plan(
            {
                "enhance_config": {"enable": True},
                "upscale_config": {"enable": False},
                "baidu_config": {"enable_upscale": True},
            }
        )
        self.assertEqual(plan.blocks, [])
        baidu = _baidu(plan)
        self.assertTrue(baidu["enable_enhance"])
        self.assertTrue(baidu["enable_upscale"])
        self.assertEqual((baidu["api_key"], baidu["secret_key"]), ("", ""))

    def test_old_configured_endpoint_stays_legal(self):
        plan = build_plan(
            {
                "enhance_config": {"enable": True, **_old_pair()},
                "upscale_config": {"enable": False},
            }
        )
        self.assertEqual(plan.blocks, [])
        self.assertTrue(_baidu(plan)["enable_enhance"])
        self.assertFalse(_baidu(plan)["enable_upscale"])

    def test_mixed_new_switch_cannot_inherit_billing_pair(self):
        plan = build_plan(
            {
                "enhance_config": {"enable": True, **_old_pair()},
                "upscale_config": {"enable": False},
                "baidu_config": {"enable_upscale": True},
            }
        )
        self.assertIsNone(plan.config)
        self.assertEqual(_block_paths(plan), ["baidu_config.api_key"])
        self.assertEqual(plan.blocks[0].reason, "would_activate_billing")

    def test_explicit_new_pair_can_activate_both_endpoints(self):
        plan = build_plan(
            {
                "baidu_config": {
                    **_old_pair(),
                    "enable_enhance": True,
                    "enable_upscale": True,
                }
            }
        )
        self.assertEqual(plan.blocks, [])
        self.assertTrue(_baidu(plan)["enable_enhance"])
        self.assertTrue(_baidu(plan)["enable_upscale"])

    def test_fresh_both_off_remains_off(self):
        plan = build_plan({"enhance_config": {}, "upscale_config": {}})
        self.assertEqual(plan.blocks, [])
        self.assertFalse(_baidu(plan)["enable_enhance"])
        self.assertFalse(_baidu(plan)["enable_upscale"])

    def test_unknown_target_group_leaf_blocks(self):
        plan = build_plan({"task_config": {"future": {"active": 1}}})
        self.assertIsNone(plan.config)
        self.assertEqual(_block_paths(plan), ["task_config"])
        self.assertEqual(plan.blocks[0].reason, "unknown_target_key")
        self.assertNotIn("future", plan.blocks[0].render())

    def test_top_level_unknown_group_blocks_when_valued(self):
        plan = build_plan({"future_top": {"active": 1}, "task_config": {"llm_retry": 2}})
        self.assertIsNone(plan.config)
        self.assertEqual(plan.blocks[0].path, "<root>")
        self.assertEqual(plan.blocks[0].reason, "unknown_root_value")
        self.assertNotIn("future_top", plan.blocks[0].render())

    def test_empty_top_level_unknown_group_is_preserved(self):
        plan = build_plan({"future_top": {}, "task_config": {"llm_retry": 2}})
        self.assertEqual(plan.blocks, [])
        self.assertEqual(plan.config["future_top"], {})


class FixedLimitTests(unittest.TestCase):
    def test_enhance_edge_uses_old_effective_value(self):
        self.assertEqual(build_plan({"enhance_config": {"max_edge": 6000}}).blocks, [])
        plan = build_plan({"enhance_config": {"max_edge": 4000}})
        self.assertEqual(plan.blocks[0].reason, "fixed_limit_stricter")

    def test_enhance_aspect_uses_old_effective_value(self):
        self.assertEqual(build_plan({"enhance_config": {"max_aspect": 5.0}}).blocks, [])
        plan = build_plan({"enhance_config": {"max_aspect": 3.0}})
        self.assertEqual(plan.blocks[0].reason, "fixed_limit_stricter")

    def test_upscale_pixels_uses_old_effective_value(self):
        self.assertEqual(build_plan({"upscale_config": {"max_pixels": 5_000_000}}).blocks, [])
        plan = build_plan({"upscale_config": {"max_pixels": 3_000_000}})
        self.assertEqual(plan.blocks[0].reason, "fixed_limit_stricter")

    def test_numeric_structures_are_not_treated_as_defaults(self):
        plan = build_plan({"enhance_config": {"max_edge": [5000]}})
        self.assertEqual(plan.blocks[0].reason, "type_invalid")
        plan = build_plan({"enhance_config": {"max_aspect": float("inf")}})
        self.assertEqual(plan.blocks[0].reason, "type_invalid")


class FallbackTests(unittest.TestCase):
    def test_alias_migrates_legal_historical_values(self):
        for value in (0, 1, 0.0, "1"):
            plan = build_plan({"reference_fallback_config": {"max_extra_attempts": value}})
            self.assertEqual(plan.blocks, [])
            fallback = plan.config["reference_fallback_config"]
            self.assertEqual(int(fallback["max_retries_per_node"]), int(value))
            self.assertNotIn("max_extra_attempts", fallback)

    def test_alias_new_key_wins(self):
        plan = build_plan(
            {
                "reference_fallback_config": {
                    "max_extra_attempts": 1,
                    "max_retries_per_node": 0,
                }
            }
        )
        self.assertEqual(plan.config["reference_fallback_config"]["max_retries_per_node"], 0)
        self.assertNotIn("max_extra_attempts", plan.config["reference_fallback_config"])

    def test_alias_ambiguous_values_block(self):
        for value in (2, 3, -1):
            plan = build_plan({"reference_fallback_config": {"max_extra_attempts": value}})
            self.assertEqual(plan.blocks[0].reason, "ambiguous_legacy_semantics")
        for value in (True, "many"):
            plan = build_plan({"reference_fallback_config": {"max_extra_attempts": value}})
            self.assertEqual(plan.blocks[0].reason, "type_invalid")

    def test_new_retries_range_validated(self):
        for value in (4, -1, "4"):
            plan = build_plan({"reference_fallback_config": {"max_retries_per_node": value}})
            self.assertEqual(plan.blocks[0].path, "reference_fallback_config.max_retries_per_node")
            self.assertEqual(plan.blocks[0].reason, "out_of_range")
        plan = build_plan(
            {
                "reference_fallback_config": {
                    "max_extra_attempts": 1,
                    "max_retries_per_node": 4,
                }
            }
        )
        self.assertEqual(plan.blocks[0].reason, "out_of_range")
        for value in (True, 1.5, None, []):
            plan = build_plan({"reference_fallback_config": {"max_retries_per_node": value}})
            self.assertEqual(plan.blocks[0].reason, "type_invalid")
        plan = build_plan({"reference_fallback_config": {"max_retries_per_node": "2"}})
        self.assertEqual(plan.blocks, [])
        self.assertEqual(plan.config["reference_fallback_config"]["max_retries_per_node"], "2")

    def test_vision_timeout_default_removed_nondefault_blocks(self):
        plan = build_plan({"reference_fallback_config": {"vision_timeout_seconds": 20}})
        self.assertNotIn("vision_timeout_seconds", plan.config["reference_fallback_config"])
        plan = build_plan({"reference_fallback_config": {"vision_timeout_seconds": 5}})
        self.assertEqual(plan.blocks[0].reason, "nondefault_vision_timeout")

    def test_caption_prompt_blank_removed_and_nonblank_preserved(self):
        plan = build_plan(
            {
                "reference_fallback_config": {
                    "caption_prompt": "   ",
                    "notify_user": False,
                }
            }
        )
        fallback = plan.config["reference_fallback_config"]
        self.assertNotIn("caption_prompt", fallback)
        self.assertFalse(fallback["notify_user"])

        plan = build_plan({"reference_fallback_config": {"caption_prompt": "自定义描述"}})
        self.assertEqual(
            plan.config["reference_fallback_config"]["caption_prompt"], "自定义描述"
        )

    def test_new_fallback_timeout_type_is_validated(self):
        plan = build_plan({"reference_fallback_config": {"timeout_seconds": 0}})
        self.assertEqual(plan.config["reference_fallback_config"]["timeout_seconds"], 0)
        for value in (-1, 1.5, True, "5"):
            plan = build_plan({"reference_fallback_config": {"timeout_seconds": value}})
            self.assertEqual(plan.blocks[0].reason, "type_invalid")

    def test_experimental_group_removed_without_disclosure(self):
        plan = build_plan(
            {
                "experimental_reference_config": {"secret": "DO_NOT_DISCLOSE"},
                "task_config": {"llm_caption": True},
            }
        )
        self.assertEqual(plan.blocks, [])
        self.assertNotIn("experimental_reference_config", plan.config)
        self.assertEqual(plan.config["task_config"], {"llm_caption": True})
        self.assertTrue(any("experimental_reference_config" in a for a in plan.actions))
        self.assertNotIn("DO_NOT_DISCLOSE", " ".join(plan.actions))

    def test_valued_unknown_group_blocks(self):
        plan = build_plan({"some_future_group": {"a": 1}})
        self.assertIsNone(plan.config)
        self.assertEqual(plan.blocks[0].path, "<root>")
        self.assertEqual(plan.blocks[0].reason, "unknown_root_value")

    def test_empty_unknown_group_is_preserved(self):
        plan = build_plan({"some_future_group": {}})
        self.assertEqual(plan.blocks, [])
        self.assertEqual(plan.config["some_future_group"], {})

    def test_retired_caption_keys_removed(self):
        plan = build_plan(
            {
                "optimizer_config": {"reference_caption": True, "enable_optimizer": True},
                "task_config": {
                    "llm_caption_cm_context": True,
                    "llm_caption": False,
                },
            }
        )
        self.assertNotIn("reference_caption", plan.config["optimizer_config"])
        self.assertNotIn("llm_caption_cm_context", plan.config["task_config"])
        self.assertTrue(plan.config["optimizer_config"]["enable_optimizer"])
        self.assertFalse(plan.config["task_config"]["llm_caption"])
        # A retired paid switch must not leak into the new Baidu group.
        self.assertFalse(plan.config.get("baidu_config", {}).get("enable_enhance", False))


class CompressTests(unittest.TestCase):
    def test_kb_and_bytes_convert_exactly(self):
        plan = build_plan(
            {"reference_compress_config": {"target_kb": 100, "min_bytes": 12_345}}
        )
        compress = plan.config["reference_compress_config"]
        self.assertEqual(compress["target_mb"], 100 / 1024)
        self.assertEqual(compress["min_mb"], 12_345 / 1_048_576)
        self.assertNotIn("target_kb", compress)
        self.assertNotIn("min_bytes", compress)

    def test_byte_exact_not_rounded(self):
        plan = build_plan({"reference_compress_config": {"min_bytes": 1}})
        self.assertEqual(
            plan.config["reference_compress_config"]["min_mb"], 1 / 1_048_576
        )

    def test_existing_new_key_must_equal_conversion(self):
        plan = build_plan(
            {"reference_compress_config": {"target_kb": 128, "target_mb": 0.125}}
        )
        self.assertEqual(plan.blocks, [])
        self.assertEqual(plan.config["reference_compress_config"]["target_mb"], 0.125)
        self.assertNotIn("target_kb", plan.config["reference_compress_config"])

        plan = build_plan(
            {"reference_compress_config": {"target_kb": 100, "target_mb": 0.1}}
        )
        self.assertEqual(plan.blocks[0].reason, "conflict_old_effective")

    def test_new_compress_value_wins_over_old_default(self):
        plan = build_plan(
            {
                "reference_compress_config": {
                    "target_kb": 128,
                    "target_mb": 0.1,
                    "min_bytes": 32768,
                    "min_mb": 0.01,
                }
            }
        )
        self.assertEqual(plan.blocks, [])
        compress = plan.config["reference_compress_config"]
        self.assertEqual(compress["target_mb"], 0.1)
        self.assertEqual(compress["min_mb"], 0.01)
        self.assertNotIn("target_kb", compress)
        self.assertNotIn("min_bytes", compress)

    def test_compress_max_pixels(self):
        for value in (40_000_000, 16_777_216):
            plan = build_plan({"reference_compress_config": {"max_pixels": value}})
            self.assertEqual(plan.blocks, [])
            self.assertNotIn("max_pixels", plan.config["reference_compress_config"])

        for value in (20_000_000, 5_000_000, 3_000_000):
            plan = build_plan({"reference_compress_config": {"max_pixels": value}})
            self.assertEqual(plan.blocks[0].reason, "fixed_limit_stricter")

    def test_preexisting_new_compress_keys_are_validated(self):
        self.assertEqual(
            build_plan({"reference_compress_config": {"target_mb": 0.5}}).blocks, []
        )
        self.assertEqual(
            build_plan({"reference_compress_config": {"min_mb": 0}}).blocks, []
        )
        for raw, path in (
            ({"target_mb": 0.0}, "reference_compress_config.target_mb"),
            ({"target_mb": "0.5"}, "reference_compress_config.target_mb"),
            ({"min_mb": 2}, "reference_compress_config.min_mb"),
            ({"min_mb": -0.1}, "reference_compress_config.min_mb"),
        ):
            plan = build_plan({"reference_compress_config": raw})
            self.assertEqual(_block_paths(plan), [path])

    def test_retained_compress_fields_preserved(self):
        plan = build_plan(
            {
                "reference_compress_config": {
                    "enable": False,
                    "max_edge": 2048,
                    "jpeg_quality": 90,
                    "keep_alpha": True,
                }
            }
        )
        compress = plan.config["reference_compress_config"]
        self.assertFalse(compress["enable"])
        self.assertEqual(compress["max_edge"], 2048)
        self.assertEqual(compress["jpeg_quality"], 90)
        self.assertTrue(compress["keep_alpha"])

    def test_unknown_compress_key_blocks(self):
        plan = build_plan(
            {"reference_compress_config": {"unrelated": "kept"}}
        )
        self.assertIsNone(plan.config)
        self.assertEqual(_block_paths(plan), ["reference_compress_config"])
        self.assertEqual(plan.blocks[0].reason, "unknown_target_key")


class ProviderTests(unittest.TestCase):
    def test_rows_ids_order_addresses_and_keys_are_preserved(self):
        providers = [
            _provider(id="openai_image", api_type="openai_image"),
            _provider(
                id="custom_endpoint",
                api_type="custom_endpoint",
                base_url="https://example.invalid/custom",
                api_keys=["k1", "k2"],
                fallback_order=2,
                unknown_field={"x": 1},
            ),
            _provider(
                id="astrbot_native",
                api_type="astrbot_native",
                base_url="",
                api_keys=[],
                astrbot_provider_id="provider_x",
                stream=True,
            ),
        ]
        plan = build_plan({"providers": providers})
        self.assertEqual(plan.blocks, [])
        self.assertEqual([p["id"] for p in plan.config["providers"]], [
            "openai_image",
            "custom_endpoint",
            "astrbot_native",
        ])
        self.assertEqual(plan.config["providers"][1]["api_keys"], ["k1", "k2"])
        self.assertEqual(plan.config["providers"][1]["base_url"], "https://example.invalid/custom")
        self.assertEqual(plan.config["providers"][1]["unknown_field"], {"x": 1})
        self.assertEqual(plan.config["providers"][2]["astrbot_provider_id"], "provider_x")

    def test_invalid_provider_shapes_block(self):
        for providers, path in (
            ([{}], "providers[0].id"),
            ([_provider(id="a"), _provider(id=" a ")], "providers[1].id"),
            ([_provider(api_type="nope")], "providers[0].api_type"),
            ([_provider(api_keys=None)], "providers[0].api_keys"),
            ([_provider(api_keys=[1])], "providers[0].api_keys"),
            ("not-a-list", "providers"),
            (["not-an-object"], "providers[0]"),
        ):
            plan = build_plan({"providers": providers})
            self.assertEqual(_block_paths(plan), [path])

    def test_default_size_blank_is_preserved(self):
        plan = build_plan({"providers": [_provider(default_size="")]})
        self.assertEqual(plan.config["providers"][0]["default_size"], "")


class CustomParamsTests(unittest.TestCase):
    def test_native_custom_params_retire_with_backup(self):
        plan = build_plan(
            {
                "providers": [
                    _provider(
                        id="native",
                        api_type="astrbot_native",
                        base_url="",
                        api_keys=[],
                        astrbot_provider_id="p",
                        custom_params="model=x\nweird=1",
                    )
                ]
            }
        )
        self.assertEqual(plan.blocks, [])
        self.assertNotIn("custom_params", plan.config["providers"][0])
        self.assertTrue(any("native" in action for action in plan.actions))

    def test_reserved_invalid_empty_and_comment_lines_are_behaviourless(self):
        for raw in (
            "model=x\nurl=https://example.invalid\n# note\n",
            "no-separator\n",
            "foo=\nbar=   \n",
        ):
            plan = build_plan({"providers": [_provider(custom_params=raw)]})
            self.assertEqual(plan.blocks, [], raw)
            self.assertNotIn("custom_params", plan.config["providers"][0])

    def test_typed_unknown_and_effective_declared_values_block(self):
        for raw in ("quality=high", "foo=bar", "seed=0", "prompt_extend=false"):
            plan = build_plan(
                {"providers": [_provider(api_type="dashscope_multimodal", custom_params=raw)]}
            )
            self.assertEqual(plan.blocks[0].reason, "effective_params_require_review", raw)
            self.assertEqual(plan.blocks[0].path, "providers[0].custom_params")

    def test_block_reports_lines_but_not_key_names_or_values(self):
        plan = build_plan({"providers": [_provider(custom_params="secret_key_name=SECRET_VALUE")]})
        block = plan.blocks[0]
        self.assertEqual(block.lines, (1,))
        self.assertNotIn("secret_key_name", block.render())
        self.assertNotIn("SECRET_VALUE", block.render())

    def test_duplicate_first_effective_value(self):
        plan = build_plan({"providers": [_provider(custom_params="quality=high\nquality=low")]})
        self.assertEqual(plan.blocks[0].lines, (1,))

        plan = build_plan(
            {"providers": [_provider(custom_params="quality=bogus\nquality=high")]}
        )
        self.assertEqual(plan.blocks[0].lines, (2,))

    def test_xai_edit_mode(self):
        plan = build_plan(
            {"providers": [_provider(api_type="xai_image", custom_params="edit_mode=json")]}
        )
        self.assertEqual(plan.blocks, [])
        self.assertNotIn("custom_params", plan.config["providers"][0])

        plan = build_plan(
            {"providers": [_provider(api_type="xai_image", custom_params="edit_mode=multipart")]}
        )
        self.assertEqual(plan.blocks[0].reason, "effective_params_require_review")

    def test_xai_resolution_is_effective(self):
        plan = build_plan(
            {"providers": [_provider(api_type="xai_image", custom_params="resolution=1k")]}
        )
        self.assertEqual(plan.blocks[0].reason, "effective_params_require_review")

    def test_openai_chat_size_is_unused(self):
        plan = build_plan(
            {"providers": [_provider(api_type="openai_chat", custom_params="size=1x1")]}
        )
        self.assertEqual(plan.blocks, [])
        self.assertNotIn("custom_params", plan.config["providers"][0])

    def test_pure_size_moves_to_empty_default_size(self):
        plan = build_plan(
            {"providers": [_provider(custom_params="size=1024x1024")]}
        )
        self.assertEqual(plan.blocks, [])
        self.assertEqual(plan.config["providers"][0]["default_size"], "1024x1024")
        self.assertNotIn("custom_params", plan.config["providers"][0])

    def test_pure_size_conflicts_with_existing_default_size(self):
        plan = build_plan(
            {"providers": [_provider(default_size="2x2", custom_params="size=1x1")]}
        )
        self.assertEqual(plan.blocks[0].reason, "size_conflicts_default_size")

    def test_pure_size_with_equal_default_size_is_deduped(self):
        plan = build_plan(
            {"providers": [_provider(default_size=" 1x1 ", custom_params="size=1x1")]}
        )
        self.assertEqual(plan.blocks, [])
        self.assertNotIn("custom_params", plan.config["providers"][0])

    def test_xai_pure_size_requires_wire_equivalence(self):
        provider = _provider(
            api_type="xai_image",
            custom_params="size=not-an-aspect",
        )
        provider.pop("default_size")
        plan = build_plan({"providers": [provider]})
        self.assertEqual(plan.blocks[0].path, "providers[0].custom_params")
        self.assertEqual(plan.blocks[0].reason, "size_wire_not_equivalent")

        plan = build_plan(
            {
                "providers": [
                    _provider(
                        api_type="xai_image",
                        custom_params="size=1216x832",
                    )
                ]
            }
        )
        self.assertEqual(plan.blocks, [])
        self.assertEqual(plan.config["providers"][0]["default_size"], "1216x832")
        self.assertNotIn("custom_params", plan.config["providers"][0])

    def test_xai_invalid_size_with_explicit_empty_default_is_behaviourless(self):
        plan = build_plan(
            {
                "providers": [
                    _provider(
                        api_type="xai_image",
                        default_size="",
                        custom_params="size=not-an-aspect",
                    )
                ]
            }
        )
        self.assertEqual(plan.blocks, [])
        self.assertNotIn("custom_params", plan.config["providers"][0])

    def test_gemini_pure_size_requires_wire_equivalence(self):
        provider = _provider(
            api_type="gemini_official",
            custom_params="size=auto",
        )
        provider.pop("default_size")
        plan = build_plan({"providers": [provider]})
        self.assertEqual(plan.blocks[0].reason, "size_wire_not_equivalent")

        plan = build_plan(
            {
                "providers": [
                    _provider(
                        api_type="gemini_official",
                        custom_params="size=1600x900",
                    )
                ]
            }
        )
        self.assertEqual(plan.blocks, [])
        self.assertEqual(plan.config["providers"][0]["default_size"], "1600x900")

    def test_pure_size_replaces_whitespace_only_default_size(self):
        plan = build_plan(
            {"providers": [_provider(default_size="   ", custom_params="size=1x1")]}
        )
        self.assertEqual(plan.blocks, [])
        self.assertEqual(plan.config["providers"][0]["default_size"], "1x1")
        self.assertNotIn("custom_params", plan.config["providers"][0])


class StrictInputTests(unittest.TestCase):
    def _raw(self, directory: str, text: str) -> Path:
        path = Path(directory) / "imago_fusion_config.json"
        path.write_bytes(text.encode("utf-8"))
        os.chmod(path, 0o640)
        return path

    def test_duplicate_fields_block_without_echo_or_write(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._raw(
                directory,
                '{"enhance_config":{"api_key":"QA_FIRST","api_key":"QA_LAST",'
                '"secret_key":"QA_SECRET"}}',
            )
            before = path.read_bytes()
            report = migrate_file(path, apply=True)
            self.assertEqual(report.status, "blocked")
            self.assertEqual(report.blocks[0].path, "enhance_config")
            self.assertEqual(report.blocks[0].reason, "duplicate_key")
            rendered = report.to_text()
            self.assertNotIn("QA_FIRST", rendered)
            self.assertNotIn("QA_LAST", rendered)
            self.assertNotIn("api_key", rendered)
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse(
                (Path(directory) / (path.name + DEFAULT_BACKUP_SUFFIX)).exists()
            )

    def test_duplicate_nested_object_fields_block(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._raw(
                directory,
                '{"providers":[{"id":"n","id":"m"}],"task_config":{}}',
            )
            report = migrate_file(path, apply=True)
            self.assertEqual(report.status, "blocked")
            self.assertEqual(report.blocks[0].reason, "duplicate_key")
            self.assertEqual(report.blocks[0].path, "providers[0]")

    def test_nonfinite_values_block_without_write(self):
        for value in ("NaN", "Infinity", "-Infinity", "1e999"):
            with tempfile.TemporaryDirectory() as directory:
                path = self._raw(
                    directory,
                    '{"task_config":{"max_concurrent_tasks":' + value + "}}",
                )
                before = path.read_bytes()
                report = migrate_file(path, apply=True)
                self.assertEqual(report.status, "blocked", value)
                self.assertEqual(report.blocks[0].reason, "non_finite", value)
                self.assertEqual(path.read_bytes(), before, value)

    def test_nonfinite_unknown_retained_group_blocks(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._raw(
                directory,
                '{"task_config":{"future":{"active":NaN}}}',
            )
            report = migrate_file(path, apply=True)
            self.assertEqual(report.status, "blocked")
            self.assertEqual(report.blocks[0].reason, "non_finite")

    def test_error_paths_redact_unknown_keys_in_text_and_json(self):
        from imago_fusion.tools.migrate_v143 import main

        cases = (
            (
                '{"unknown_root":{"credential_sentinel":"QA_ONE",'
                '"credential_sentinel":"QA_TWO"}}',
                "duplicate_key",
                ("credential_sentinel", "QA_ONE", "QA_TWO"),
            ),
            (
                '{"task_config":{"future_sentinel":{"v":NaN}}}',
                "non_finite",
                ("future_sentinel",),
            ),
            (
                '{"providers":[{"id":"n","api_type":"openai_image",'
                '"base_url":"https://example.invalid/v1","api_keys":["k"],'
                '"future_sentinel":1e999}]}',
                "non_finite",
                ("future_sentinel",),
            ),
            (
                '{"experimental_reference_config":{"secret_sentinel":1,'
                '"secret_sentinel":2}}',
                "duplicate_key",
                ("secret_sentinel",),
            ),
        )
        for text, reason, sentinels in cases:
            with tempfile.TemporaryDirectory() as directory:
                path = self._raw(directory, text)
                before = path.read_bytes()
                for extra in ((), ("--json",)):
                    output = io.StringIO()
                    with mock.patch("sys.stdout", output):
                        code = main(["--config", str(path), *extra])
                    self.assertEqual(code, 1, text)
                    rendered = output.getvalue()
                    self.assertIn(reason, rendered, text)
                    for sentinel in sentinels:
                        self.assertNotIn(sentinel, rendered, text)
                self.assertEqual(path.read_bytes(), before, text)

    def test_escaped_surrogate_is_rejected_in_dry_run_and_apply(self):
        text = '{"enhance_config":{"api_key":"AK_TEST","secret_key":"\\ud800"}}'
        for apply in (False, True):
            with tempfile.TemporaryDirectory() as directory:
                path = self._raw(directory, text)
                before = path.read_bytes()
                report = migrate_file(path, apply=apply)
                self.assertEqual(report.status, "blocked")
                self.assertEqual(report.blocks[0].path, "<root>")
                self.assertEqual(report.blocks[0].reason, "invalid_unicode")
                self.assertNotIn("ud800", report.to_text())
                self.assertEqual(path.read_bytes(), before)
                self.assertFalse(
                    (Path(directory) / (path.name + DEFAULT_BACKUP_SUFFIX)).exists()
                )

    def test_valid_unicode_escape_applies(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._raw(
                directory,
                '{"enhance_config":{"api_key":"AK_TEST",'
                '"secret_key":"SK\\u4f60"}}',
            )
            report = migrate_file(path, apply=True)
            self.assertEqual(report.status, "applied", report.to_text())
            migrated = json.loads(path.read_text(encoding="utf-8-sig"))
            self.assertEqual(migrated["baidu_config"]["secret_key"], "SK你")

    def test_non_ascii_digits_are_json_syntax_errors(self):
        from imago_fusion.tools.migrate_v143 import main

        arabic_one = "\u0661"
        arabic_two = "\u0662"
        bodies = (
            f'{{"task_config":{{"llm_retry":{arabic_one}}}}}',
            f'{{"task_config":{{"llm_retry":1{arabic_two}}}}}',
            f'{{"task_config":{{"llm_retry":1.{arabic_two}}}}}',
            f'{{"task_config":{{"llm_retry":1e{arabic_two}}}}}',
            f'{{"task_config":{{"llm_retry":-{arabic_one}}}}}',
        )
        for body in bodies:
            with tempfile.TemporaryDirectory() as directory:
                path = self._raw(directory, body)
                before = path.read_bytes()
                for apply in (False, True):
                    output = io.StringIO()
                    with mock.patch("sys.stdout", output):
                        code = main(
                            ["--config", str(path)]
                            + ([] if not apply else ["--apply"])
                        )
                    self.assertEqual(code, 1, body)
                    self.assertNotIn(arabic_one, output.getvalue(), body)
                    self.assertNotIn(arabic_two, output.getvalue(), body)
                    self.assertEqual(path.read_bytes(), before, body)
                    self.assertFalse(
                        (Path(directory) / (path.name + DEFAULT_BACKUP_SUFFIX)).exists()
                    )

    def test_ascii_numbers_and_non_ascii_strings_are_accepted(self):
        plan = build_plan(
            {
                "task_config": {"llm_retry": 2, "generation_timeout": 300},
                "proxy_url": "\u0661\u0662\u4f60\u597d",
            }
        )
        self.assertEqual(plan.blocks, [])
        self.assertEqual(plan.config["task_config"]["llm_retry"], 2)
        self.assertEqual(plan.config["proxy_url"], "\u0661\u0662\u4f60\u597d")

    def test_unserializable_plan_output_blocks_before_io(self):
        plan = build_plan({"task_config": {"future": float("nan")}})
        self.assertIsNone(plan.config)
        self.assertEqual(plan.blocks[0].path, "<root>")
        self.assertEqual(plan.blocks[0].reason, "not_serializable")


class FileIoTests(unittest.TestCase):
    def _write(self, directory: str, payload: dict, *, bom: bool = False, mode: int = 0o640) -> Path:
        path = Path(directory) / "imago_fusion_config.json"
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        path.write_bytes((BOM if bom else b"") + data)
        os.chmod(path, mode)
        return path

    def test_precheck_writes_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(
                directory,
                {"enhance_config": {"enable": True, **_old_pair()}, "task_config": {}},
            )
            before = path.read_bytes()
            report = migrate_file(path)
            self.assertEqual(report.status, "precheck")
            self.assertTrue(report.changed)
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse((Path(directory) / (path.name + DEFAULT_BACKUP_SUFFIX)).exists())

    def test_old_enabled_without_credentials_applies(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(
                directory,
                {
                    "enhance_config": {"enable": True},
                    "upscale_config": {"enable": True},
                },
            )
            report = migrate_file(path, apply=True)
            self.assertEqual(report.status, "applied", report.to_text())
            migrated = json.loads(path.read_text(encoding="utf-8-sig"))
            self.assertEqual(migrated["baidu_config"]["api_key"], "")
            self.assertEqual(migrated["baidu_config"]["secret_key"], "")
            self.assertTrue(migrated["baidu_config"]["enable_enhance"])
            self.assertTrue(migrated["baidu_config"]["enable_upscale"])

    def test_apply_backs_up_preserves_bom_mode_and_retires_groups(self):
        with tempfile.TemporaryDirectory() as directory:
            payload = {
                "enhance_config": {"enable": True, **_old_pair(), "max_image_mb": 8},
                "upscale_config": {"enable": False, **_old_pair(), "max_image_mb": 4},
                "reference_compress_config": {"target_kb": 128, "min_bytes": 32768},
                "unrelated": {},
            }
            path = self._write(directory, payload, bom=True, mode=0o640)
            report = migrate_file(path, apply=True)
            self.assertEqual(report.status, "applied", report.to_text())
            self.assertTrue(report.backup_path)
            backup = Path(report.backup_path)
            self.assertTrue(backup.exists())
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
            self.assertTrue(path.read_bytes().startswith(BOM))
            migrated = json.loads(path.read_text(encoding="utf-8-sig"))
            self.assertNotIn("enhance_config", migrated)
            self.assertNotIn("upscale_config", migrated)
            self.assertEqual(migrated["unrelated"], {})
            self.assertEqual(migrated["baidu_config"]["api_key"], AK)
            self.assertEqual(
                migrated["reference_compress_config"],
                {"target_mb": 0.125, "min_mb": 0.03125},
            )
            self.assertEqual(
                json.loads(backup.read_text(encoding="utf-8-sig")),
                payload,
            )

    def test_second_run_is_noop_and_does_not_touch_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(directory, {"enhance_config": _old_pair()})
            first = migrate_file(path, apply=True)
            self.assertEqual(first.status, "applied")
            backup = Path(first.backup_path)
            backup_bytes = backup.read_bytes()
            migrated_bytes = path.read_bytes()
            second = migrate_file(path, apply=True)
            self.assertEqual(second.status, "noop")
            self.assertFalse(second.changed)
            self.assertEqual(path.read_bytes(), migrated_bytes)
            self.assertEqual(backup.read_bytes(), backup_bytes)

    def test_blocked_apply_leaves_original_and_no_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(directory, {"enhance_config": {"api_key": AK}})
            before = path.read_bytes()
            report = migrate_file(path, apply=True)
            self.assertEqual(report.status, "blocked")
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse((Path(directory) / (path.name + DEFAULT_BACKUP_SUFFIX)).exists())

    def test_dangling_backup_symlink_blocks_precheck_and_apply(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(directory, {"enhance_config": _old_pair()})
            before = path.read_bytes()
            target = Path(directory) / "dangling-target"
            backup = Path(directory) / "explicit-backup.json"
            backup.symlink_to(target)
            for apply in (False, True):
                report = migrate_file(path, apply=apply, backup_path=backup)
                self.assertEqual(report.status, "blocked", (apply, report.to_text()))
                self.assertEqual(report.blocks[0].reason, "backup_exists")
                self.assertEqual(path.read_bytes(), before)
                self.assertTrue(backup.is_symlink())
                self.assertFalse(target.exists())
            self.assertFalse(target.exists())

    def test_unoccupied_explicit_backup_still_works(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(directory, {"enhance_config": _old_pair()})
            backup = Path(directory) / "explicit-backup.json"
            precheck = migrate_file(path, backup_path=backup)
            self.assertEqual(precheck.status, "precheck")
            report = migrate_file(path, apply=True, backup_path=backup)
            self.assertEqual(report.status, "applied", report.to_text())
            self.assertTrue(backup.is_file())
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)

    def test_existing_backup_blocks_apply(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(directory, {"enhance_config": _old_pair()})
            before = path.read_bytes()
            backup = Path(directory) / (path.name + DEFAULT_BACKUP_SUFFIX)
            backup.write_bytes(b"previous")
            report = migrate_file(path, apply=True)
            self.assertEqual(report.status, "blocked")
            self.assertEqual(report.blocks[0].reason, "backup_exists")
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(backup.read_bytes(), b"previous")

    def test_precheck_reports_existing_backup_without_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(directory, {"enhance_config": _old_pair()})
            before = path.read_bytes()
            backup = Path(directory) / (path.name + DEFAULT_BACKUP_SUFFIX)
            backup.write_bytes(b"previous")
            report = migrate_file(path)
            self.assertEqual(report.status, "blocked")
            self.assertEqual(report.blocks[0].reason, "backup_exists")
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(backup.read_bytes(), b"previous")

    def test_symlink_blocks(self):
        with tempfile.TemporaryDirectory() as directory:
            real = self._write(directory, {"enhance_config": _old_pair()})
            link = Path(directory) / "link.json"
            link.symlink_to(real)
            before = real.read_bytes()
            report = migrate_file(link, apply=True)
            self.assertEqual(report.status, "blocked")
            self.assertEqual(report.blocks[0].reason, "config_is_symlink")
            self.assertEqual(real.read_bytes(), before)

    def test_atomic_failure_keeps_original_and_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(directory, {"enhance_config": _old_pair()})
            before = path.read_bytes()
            with mock.patch(
                "imago_fusion.tools.migrate_v143.os.replace", side_effect=OSError("boom")
            ):
                report = migrate_file(path, apply=True)
            self.assertEqual(report.status, "error")
            self.assertFalse(report.changed)
            self.assertEqual(path.read_bytes(), before)
            self.assertTrue(Path(report.backup_path).exists())
            self.assertEqual(Path(report.backup_path).read_bytes(), before)

    def test_backup_path_cannot_be_config(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(directory, {"enhance_config": _old_pair()})
            before = path.read_bytes()
            report = migrate_file(path, apply=True, backup_path=path)
            self.assertEqual(report.status, "blocked")
            self.assertEqual(report.blocks[0].reason, "backup_path_is_config")
            self.assertEqual(path.read_bytes(), before)

    def test_backup_directory_fsync_failure_prevents_replace(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(directory, {"enhance_config": _old_pair()})
            before = path.read_bytes()
            with mock.patch(
                "imago_fusion.tools.migrate_v143._fsync_dir",
                side_effect=OSError("dir fsync failed"),
            ):
                report = migrate_file(path, apply=True)
            self.assertEqual(report.status, "error")
            self.assertFalse(report.changed)
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse(
                (Path(directory) / (path.name + DEFAULT_BACKUP_SUFFIX)).exists()
            )

    def test_post_replace_directory_fsync_failure_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(directory, {"enhance_config": _old_pair()})
            with mock.patch(
                "imago_fusion.tools.migrate_v143._fsync_dir",
                side_effect=[None, OSError("dir fsync failed")],
            ):
                report = migrate_file(path, apply=True)
            self.assertEqual(report.status, "error")
            self.assertTrue(report.changed)
            self.assertIn("replaced", report.message)
            self.assertIn("backup retained", report.message)
            self.assertTrue(Path(report.backup_path).exists())
            migrated = json.loads(path.read_text(encoding="utf-8-sig"))
            self.assertIn("baidu_config", migrated)

    def test_owner_failure_leaves_original_and_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(directory, {"enhance_config": _old_pair()})
            before = path.read_bytes()
            before_stat = os.stat(path)
            with mock.patch(
                "imago_fusion.tools.migrate_v143.os.fchown",
                side_effect=PermissionError("chown denied"),
            ):
                report = migrate_file(path, apply=True)
            after_stat = os.stat(path)
            self.assertEqual(report.status, "error")
            self.assertFalse(report.changed)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(after_stat.st_uid, before_stat.st_uid)
            self.assertEqual(after_stat.st_gid, before_stat.st_gid)
            self.assertEqual(
                stat.S_IMODE(after_stat.st_mode), stat.S_IMODE(before_stat.st_mode)
            )
            self.assertTrue(Path(report.backup_path).exists())

    @unittest.skipUnless(os.geteuid() == 0, "requires root to change ownership")
    def test_different_owner_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(directory, {"enhance_config": _old_pair()})
            os.chown(path, 65534, 65534)
            report = migrate_file(path, apply=True)
            self.assertEqual(report.status, "applied", report.to_text())
            after_stat = os.stat(path)
            self.assertEqual(after_stat.st_uid, 65534)
            self.assertEqual(after_stat.st_gid, 65534)
            self.assertEqual(stat.S_IMODE(after_stat.st_mode), 0o640)

    def test_final_metadata_is_set_before_temp_fsync(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(directory, {"enhance_config": _old_pair()}, mode=0o640)
            original = os.stat(path)
            observed: list[tuple[int, int, int, int]] = []
            real_fsync = os.fsync

            def capture(fd):
                current = os.fstat(fd)
                if stat.S_ISREG(current.st_mode):
                    observed.append(
                        (
                            stat.S_IMODE(current.st_mode),
                            current.st_uid,
                            current.st_gid,
                            current.st_size,
                        )
                    )
                return real_fsync(fd)

            with mock.patch(
                "imago_fusion.tools.migrate_v143.os.fsync", side_effect=capture
            ):
                report = migrate_file(path, apply=True)
            self.assertEqual(report.status, "applied", report.to_text())
            self.assertIn((0o600, original.st_uid, original.st_gid, original.st_size), observed)
            self.assertTrue(
                any(
                    mode == 0o640
                    and uid == original.st_uid
                    and gid == original.st_gid
                    and size > 0
                    for mode, uid, gid, size in observed
                ),
                observed,
            )

    def test_final_temp_fsync_failure_preserves_original_and_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(directory, {"enhance_config": _old_pair()}, mode=0o640)
            before = path.read_bytes()
            real_fsync = os.fsync

            def fail_at_final_temp(fd):
                current = os.fstat(fd)
                if (
                    stat.S_ISREG(current.st_mode)
                    and stat.S_IMODE(current.st_mode) == 0o640
                ):
                    raise OSError("final inode fsync failed")
                return real_fsync(fd)

            with mock.patch(
                "imago_fusion.tools.migrate_v143.os.fsync",
                side_effect=fail_at_final_temp,
            ):
                report = migrate_file(path, apply=True)
            self.assertEqual(report.status, "error")
            self.assertFalse(report.changed)
            self.assertIn("original unchanged", report.message)
            self.assertEqual(path.read_bytes(), before)
            backup = Path(report.backup_path)
            self.assertTrue(backup.exists())
            self.assertEqual(backup.read_bytes(), before)
            self.assertEqual(
                list(Path(directory).glob(".migrate_v143.*.tmp")), []
            )

    def test_stale_content_before_replace_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(directory, {"enhance_config": _old_pair()})
            newer = json.dumps(
                {"enhance_config": {"api_key": "NEWER_AK", "secret_key": "NEWER_SK"}}
            ).encode("utf-8")
            real_mkstemp = tempfile.mkstemp

            def change_before_replace(*args, **kwargs):
                path.write_bytes(newer)
                return real_mkstemp(*args, **kwargs)

            with mock.patch(
                "imago_fusion.tools.migrate_v143.tempfile.mkstemp",
                side_effect=change_before_replace,
            ):
                report = migrate_file(path, apply=True)
            self.assertEqual(report.status, "error")
            self.assertFalse(report.changed)
            self.assertIn("changed before replace", report.message)
            self.assertEqual(path.read_bytes(), newer)

    def test_stale_inode_before_replace_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(directory, {"enhance_config": _old_pair()})
            replacement = Path(directory) / "replacement.json"
            replacement.write_bytes(path.read_bytes())
            real_mkstemp = tempfile.mkstemp

            def swap_inode(*args, **kwargs):
                os.replace(replacement, path)
                return real_mkstemp(*args, **kwargs)

            with mock.patch(
                "imago_fusion.tools.migrate_v143.tempfile.mkstemp",
                side_effect=swap_inode,
            ):
                report = migrate_file(path, apply=True)
            self.assertEqual(report.status, "error")
            self.assertFalse(report.changed)
            self.assertIn("changed before replace", report.message)

    def test_reports_never_contain_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(
                directory,
                {
                    "enhance_config": {"enable": True, **_old_pair()},
                    "providers": [
                        _provider(
                            custom_params="xai_unknown=SECRET_LINE",
                        )
                    ],
                },
            )
            report = migrate_file(path, apply=True)
            text = report.to_text()
            payload = json.dumps(report.to_json(), ensure_ascii=False)
            self.assertNotIn(AK, text)
            self.assertNotIn(SK, text)
            self.assertNotIn(AK, payload)
            self.assertNotIn(SK, payload)

    def test_invalid_json_and_missing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.json"
            path.write_text("{not json", encoding="utf-8")
            report = migrate_file(path, apply=True)
            self.assertEqual(report.status, "error")
            self.assertEqual(path.read_text(encoding="utf-8"), "{not json")

            report = migrate_file(Path(directory) / "missing.json")
            self.assertEqual(report.status, "error")
            self.assertEqual(report.message, "config not found")

    def test_cli_returns_nonzero_for_blocked(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(directory, {"enhance_config": {"api_key": AK}})
            from imago_fusion.tools.migrate_v143 import main

            with mock.patch("sys.stdout"):
                self.assertEqual(main(["--config", str(path)]), 1)
            self.assertEqual(path.read_text(encoding="utf-8").count("api_key"), 1)


class ReportShapeTests(unittest.TestCase):
    def test_report_json_has_stable_fields(self):
        report = Report(status="blocked", changed=False)
        payload = report.to_json()
        self.assertEqual(
            set(payload),
            {"status", "changed", "actions", "blocks", "backup_path", "message"},
        )


if __name__ == "__main__":
    unittest.main()
