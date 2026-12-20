"""v1.4.0 契约 §10.1：`reference_fallback_config` 新键、schema 与迁移。

覆盖 T-C1..T-C9：
- schema 只剩 11 组 / 降级组 5 键 / 默认值 1；
- ``load_config`` 的钳制（缺省、4、-1、"2"、None）；
- 类型面彻底删掉实验遮挡配置与旧次数键；
- 迁移的新键优先、幂等、无键不捏造、组缺失/非 dict 不改写、BOM 与其余组不动、
  落盘失败只 warning。
"""

from __future__ import annotations

import copy
import hashlib
import json
import unittest
from pathlib import Path
from unittest import mock

from imago_fusion.core.config import load_config
from imago_fusion.core.models import (
    DEFAULT_FALLBACK_CAPTION_PROMPT,
    ReferenceFallbackConfig,
    RuntimeConfig,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = REPO_ROOT / "_conf_schema.json"
GROUP = "reference_fallback_config"
NEW_KEY = "max_retries_per_node"
OLD_KEY = "max_extra_attempts"
EXPERIMENTAL = "experimental_reference_config"


class _RawConfig(dict):
    """模拟 AstrBot 的配置对象：dict + save_config()（真实落盘，utf-8-sig 保 BOM）。"""

    def __init__(self, data, path=None):
        super().__init__(copy.deepcopy(data))
        self.path = Path(path) if path else None
        self.saved = 0
        self.fail = False

    def save_config(self):
        if self.fail:
            raise RuntimeError("disk full")
        if self.path is not None:
            self.path.write_text(
                json.dumps(dict(self), ensure_ascii=False, indent=2), encoding="utf-8-sig",
            )
        self.saved += 1


def _plugin(raw):
    from imago_fusion.main import ImagoFusion

    plugin = object.__new__(ImagoFusion)
    plugin.raw_config = raw
    return plugin


class SchemaShapeTests(unittest.TestCase):
    def test_c1_schema_groups_match_the_fusion_surface(self):
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        # v1.4.3：百度两能力合成 ``baidu_config``（共用凭据/超时/代理/容量），
        # v1.5.0 新增 persona_config，保留既有组序。
        self.assertEqual(list(schema), [
            "log_with_bot_id", "providers", "optimizer_config", "reference_decision_config",
            "finished_library_config", "prompt_config", "image_review_config", "quota_config",
            "task_config", "persona_config", "storage_config", GROUP, "reference_compress_config",
            "baidu_config", "proxy_url", "template_override",
        ])
        compress_items = schema["reference_compress_config"]["items"]
        self.assertEqual(set(compress_items), {
            "enable", "max_edge", "jpeg_quality", "keep_alpha", "target_mb", "min_mb",
        })
        self.assertEqual(compress_items["enable"]["default"], True)
        self.assertEqual(compress_items["max_edge"]["default"], 1536)
        self.assertEqual(compress_items["jpeg_quality"]["default"], 85)
        # 容量统一按 MB（1 MB = 1,048,576 B），不再暴露 KB/字节/像素旋钮。
        self.assertEqual(compress_items["target_mb"]["default"], 0.125)
        self.assertEqual(compress_items["min_mb"]["default"], 0.03125)
        self.assertEqual(compress_items["keep_alpha"]["default"], False)
        self.assertEqual(set(compress_items) & {"target_kb", "min_bytes", "max_pixels"}, set())
        for field in compress_items.values():
            self.assertEqual(set(field) & {"min", "max"}, set())
        items = schema[GROUP]["items"]
        self.assertEqual(set(items), {
            "enable", NEW_KEY, "caption_max_chars", "caption_prompt",
            "timeout_seconds", "notify_user",
        })
        self.assertEqual(items[NEW_KEY]["default"], 1)
        self.assertEqual(items["caption_prompt"]["default"], DEFAULT_FALLBACK_CAPTION_PROMPT)
        self.assertEqual(items["timeout_seconds"]["default"], 0)
        # schema 只登记类型与默认值；边界在 core/config.py 与 web_api 各钳一次。
        for field in items.values():
            self.assertEqual(set(field) & {"min", "max"}, set())
        hint = schema[GROUP]["hint"]
        self.assertIn("安全", hint)
        self.assertIn("内容合规", hint)
        self.assertIn("默认关闭", hint)
        baidu = schema["baidu_config"]["items"]
        self.assertEqual(set(baidu), {
            "api_key", "secret_key", "enable_enhance", "enable_upscale",
            "enable_color_enhance", "enable_contrast_enhance", "enable_dehaze",
            "timeout_seconds", "enable_proxy", "max_image_mb",
        })
        self.assertEqual(baidu["enable_enhance"]["default"], False)
        self.assertEqual(baidu["enable_upscale"]["default"], False)
        self.assertEqual(baidu["max_image_mb"]["default"], 10)
        self.assertNotIn("遮挡", json.dumps(schema, ensure_ascii=False))

    def test_c3_type_surface_has_no_experimental_knobs(self):
        self.assertFalse(hasattr(RuntimeConfig, "experimental_reference"))
        names = set(ReferenceFallbackConfig.__dataclass_fields__)
        self.assertEqual(names, {
            "enable", NEW_KEY, "caption_max_chars", "caption_prompt",
            "timeout_seconds", "notify_user",
        })
        self.assertNotIn(OLD_KEY, names)


class ClampTests(unittest.TestCase):
    @staticmethod
    def _value(raw_value, *, present=True):
        group = {"enable": True}
        if present:
            group[NEW_KEY] = raw_value
        cfg = load_config({"reference_fallback_config": group})
        return cfg.reference_fallback.max_retries_per_node

    def test_c2_default_when_absent(self):
        self.assertEqual(self._value(None, present=False), 1)

    def test_c2_bounds(self):
        self.assertEqual(self._value(4), 3)
        self.assertEqual(self._value(-1), 0)
        self.assertEqual(self._value(3), 3)
        self.assertEqual(self._value(0), 0)

    def test_c2_string_digits_are_read(self):
        self.assertEqual(self._value("2"), 2)

    def test_c2_none_value_falls_back_to_default(self):
        self.assertEqual(self._value(None), 1)

    def test_c2_garbage_falls_back_to_default(self):
        self.assertEqual(self._value("many"), 1)

    def test_c9_disabled_by_default(self):
        cfg = load_config({"reference_fallback_config": {}})
        self.assertFalse(cfg.reference_fallback.enable)


class RetiredRuntimeMigrationTests(unittest.TestCase):
    """v1.4.3：运行时**没有**旧键写入口，迁移只属于部署前工具。

    历史实现（v1.4.0 的 ``_migrate_reference_fallback_keys``）会在 ``initialize()``
    里把 ``max_extra_attempts`` 转成 ``max_retries_per_node``、删掉
    ``experimental_reference_config`` 并 ``save_config()``。那等于让退役键在运行时
    仍然可写，是退役功能的暗门，已整体删除；旧键只由 ``tools/migrate_v143.py``
    在换代码**之前**识别。这里守住"删干净 + 旧值被忽略"两件事。
    """

    def _base(self):
        return {
            "log_with_bot_id": True,
            "providers": [{"id": "main", "api_type": "openai_image",
                           "base_url": "https://api.invalid/v1", "api_keys": ["k"]}],
            "task_config": {"generation_timeout": 300},
            "enhance_config": {"enable": True, "api_key": "a", "secret_key": "b"},
            GROUP: {OLD_KEY: 2, "enable": True, "caption_max_chars": 180,
                    "vision_timeout_seconds": 15, "notify_user": False},
            EXPERIMENTAL: {
                "enable": False, "occluder_provider_id": "main",
                "occlusion_prompt": "x" * 12, "max_images": 1,
                "timeout_seconds": 20, "caption_max_chars": 200,
            },
        }

    def test_r1_runtime_has_no_legacy_key_write_entry(self):
        from imago_fusion.main import ImagoFusion

        self.assertFalse(hasattr(ImagoFusion, "_migrate_reference_fallback_keys"))
        import inspect

        source = inspect.getsource(ImagoFusion.initialize)
        # 只扫描**代码**行：注释里出现历史方法名是说明，不是写入口。
        code = [
            line for line in source.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        code_text = "\n".join(code)
        self.assertNotIn("_migrate_reference_fallback_keys", code_text)
        self.assertNotIn("experimental_reference_config", code_text)
        # initialize() 不落盘：只有交付前的迁移工具能改配置文件。
        self.assertNotIn("save_config(", code_text)

    def test_r2_legacy_values_survive_initialization_helpers_untouched(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "imago_fusion_config.json"
            path.write_text(json.dumps(self._base(), ensure_ascii=False, indent=2),
                            encoding="utf-8-sig")
            raw = _RawConfig(json.loads(path.read_text(encoding="utf-8-sig")), path)
            before = copy.deepcopy(dict(raw))
            plugin = _plugin(raw)
            # 仍保留的模板键兼容（``__template_key``）不得顺手改写退役键。
            plugin._migrate_provider_template_keys()
            # 只允许出现"现行节点模板标识"这一个允许的差异：退役键与实验组原样保留。
            after = copy.deepcopy(dict(raw))
            before_with_template = copy.deepcopy(before)
            for provider in before_with_template.get("providers", []):
                provider.setdefault("__template_key", "provider")
            self.assertEqual(after, before_with_template)
            # 现行模板键兼容**允许**写一次（只补 `__template_key`），但它不得顺手
            # 改写任何退役键/实验组——上面的 `after` 比较已把差异钉死在这一处。
            self.assertEqual(raw.saved, 1)
            self.assertEqual(raw[GROUP][OLD_KEY], 2)
            self.assertNotIn(NEW_KEY, raw[GROUP])
            self.assertIn(EXPERIMENTAL, raw)
            self.assertEqual(path.read_bytes()[:3], b"\xef\xbb\xbf")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8-sig")), before_with_template)

    def test_r3_loader_ignores_legacy_values_instead_of_honouring_them(self):
        cfg = load_config(self._base())
        # 旧键不参与读取：没有新键就用默认 1，绝不采用旧值 2。
        self.assertEqual(cfg.reference_fallback.max_retries_per_node, 1)
        self.assertTrue(cfg.reference_fallback.enable)
        self.assertEqual(cfg.reference_fallback.caption_max_chars, 180)
        self.assertFalse(cfg.reference_fallback.notify_user)
        # 退役键/退役组不产生任何运行期属性（旧页面写回来的值也不会生效）。
        self.assertFalse(hasattr(cfg.reference_fallback, "vision_timeout_seconds"))
        self.assertFalse(hasattr(cfg.reference_fallback, "max_extra_attempts"))
        self.assertFalse(hasattr(cfg, "experimental_reference_config"))
        self.assertFalse(hasattr(cfg, "reference_caption"))
        # 老 ``enhance_config`` 同样不点亮新百度能力。
        self.assertFalse(cfg.baidu.enable_enhance)
        self.assertFalse(cfg.baidu.enable_upscale)

    def test_r4_legacy_aliases_are_not_part_of_the_provider_surface(self):
        from imago_fusion.core import params as core_params

        for retired in (
            "parse_custom_params", "effective_params", "PARAM_FIELDS",
            "API_TYPE_META", "build_catalog", "capabilities", "param_mode",
        ):
            self.assertFalse(hasattr(core_params, retired), retired)
        cfg = load_config(self._base())
        self.assertEqual([p.custom_params for p in cfg.providers], [""])
