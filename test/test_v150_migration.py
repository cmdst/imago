"""Standalone migration compatibility with Fusion 1.5.0's persona settings."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))

from imago_fusion.core.config import load_config  # noqa: E402
from imago_fusion.tools.migrate_v143 import build_plan, migrate_file  # noqa: E402


class PersonaMigrationTests(unittest.TestCase):
    def test_explicit_persona_values_survive_legacy_migration_and_rerun(self):
        for persona in ({}, {"max_companions": 0}, {"max_companions": 2}, {"max_companions": 5}):
            with self.subTest(persona=persona):
                raw = {"persona_config": persona, "enhance_config": {}}
                plan = build_plan(raw)
                self.assertEqual(plan.blocks, [])
                self.assertIsNotNone(plan.config)
                self.assertIn("baidu_config", plan.config)
                self.assertEqual(plan.config["persona_config"], persona)
                self.assertIn("enhance_config", raw)
                self.assertNotIn("baidu_config", raw)
                retry = build_plan(plan.config)
                self.assertEqual(retry.blocks, [])
                self.assertEqual(retry.config, plan.config)
                self.assertEqual(retry.actions, [])

    def test_legacy_migration_has_no_new_billing_and_needs_no_rewrite(self):
        plan = build_plan({"enhance_config": {}})
        self.assertEqual(plan.blocks, [])
        for switch in ("enable_color_enhance", "enable_contrast_enhance", "enable_dehaze"):
            self.assertNotIn(switch, plan.config["baidu_config"])
            self.assertIs(getattr(load_config(plan.config).baidu, switch), False)
        retry = build_plan(plan.config)
        self.assertEqual(retry.actions, [])
        self.assertEqual(retry.config, plan.config)

    def test_missing_persona_group_is_not_materialized(self):
        plan = build_plan({"enhance_config": {}})
        self.assertEqual(plan.blocks, [])
        self.assertIsNotNone(plan.config)
        self.assertNotIn("persona_config", plan.config)

    def test_present_persona_group_requires_an_object(self):
        for value in (None, [], "", False, 0):
            with self.subTest(value=value):
                plan = build_plan({"persona_config": value})
                self.assertIsNone(plan.config)
                self.assertEqual(plan.blocks[0].path, "persona_config")
                self.assertEqual(plan.blocks[0].reason, "not_object")

    def test_max_companions_requires_an_integer_in_range(self):
        for value, reason in (
            (False, "type_invalid"), (True, "type_invalid"),
            ("2", "type_invalid"), (2.0, "type_invalid"), (None, "type_invalid"),
            (-1, "out_of_range"), (6, "out_of_range"),
        ):
            with self.subTest(value=value):
                plan = build_plan({"persona_config": {"max_companions": value}})
                self.assertIsNone(plan.config)
                self.assertEqual(plan.blocks[0].path, "persona_config.max_companions")
                self.assertEqual(plan.blocks[0].reason, reason)

    def test_unknown_persona_leaf_blocks_apply_without_writing_or_echoing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "imago_fusion_config.json"
            backup = path.with_suffix(".backup")
            raw = {
                "enhance_config": {},
                "persona_config": {"max_companions": 0, "QA_UNKNOWN": "QA_VALUE"},
            }
            original = json.dumps(raw).encode("utf-8")
            path.write_bytes(original)
            for apply in (False, True):
                with self.subTest(apply=apply):
                    report = migrate_file(path, apply=apply, backup_path=backup)
                    self.assertEqual(report.status, "blocked")
                    self.assertEqual(report.blocks[0].path, "persona_config")
                    self.assertEqual(report.blocks[0].reason, "unknown_target_key")
                    self.assertNotIn("QA_UNKNOWN", report.to_text())
                    self.assertNotIn("QA_VALUE", report.to_text())
                    self.assertEqual(path.read_bytes(), original)
                    self.assertFalse(backup.exists())

    def test_caption_media_type_is_internal_and_not_a_task_config_key(self):
        for media in ("animated", "still", ""):
            with self.subTest(media=media):
                plan = build_plan({"task_config": {"caption_media_type": media}})
                self.assertIsNone(plan.config)
                self.assertEqual(plan.blocks[0].path, "task_config")
                self.assertEqual(plan.blocks[0].reason, "unknown_target_key")
