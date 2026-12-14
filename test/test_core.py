import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from imago_fusion.core.config import (
    load_config,
    optimizer_in_use,
    persona_provider_settings,
    style_arg_consumed,
)
from imago_fusion.core.dedup import DEDUPE_WINDOW_SECONDS, is_duplicate_request
from imago_fusion.core.errors import (
    DuplicateImage,
    NoOutputError,
    ProviderError,
    UnsupportedResponse,
    safe_creation_error_message,
)
from imago_fusion.core.models import GenerationRequest, ImageInput, ProviderConfig, QuotaConfig, TaskState
from imago_fusion.providers.base import ProviderAdapter
from imago_fusion.providers.dashscope import DashScopeMultimodalAdapter
from imago_fusion.providers.openai_chat import OpenAIChatAdapter
from imago_fusion.providers.openai_image import OpenAIImageAdapter
from imago_fusion.core.prompting import (
    DEFAULT_OPTIMIZER_SYSTEM,
    optimizer_system,
)
from imago_fusion.core.security import ensure_child, parse_extra_params, redact, redact_debug, safe_component
from imago_fusion.services.persona_store import PersonaStore
from imago_fusion.services.quota_store import QuotaStore, terminal_refund_amount

ROOT = Path(__file__).resolve().parents[1]


class ConfigTests(unittest.TestCase):

    def test_reference_limit_and_blank_size_bounds(self):
        # 参考图数量被夹到合法区间（错值会静默改变参考图张数）；default_size 留空是
        # 1.2.1 的回归点：不能被兜成 1024x1024，否则请求会悄悄带上尺寸
        limited = load_config({"providers": [{
            "id": "node", "api_type": "openai_image", "base_url": "https://example.invalid/v1",
            "api_keys": "key_demo", "reference_image_limit": -5,
        }]})
        self.assertEqual(limited.providers[0].reference_image_limit, 0)
        # default_size 留空是合法配置（不指定 → 请求不发送 size），不能被兜成 1024x1024
        blank = load_config({"providers": [{
            "id": "node", "api_type": "openai_image", "base_url": "https://example.invalid/v1",
            "api_keys": "key_demo", "default_size": "   ",
        }]})
        self.assertEqual(blank.providers[0].default_size, "")

    def test_persona_provider_settings_uses_umo_config(self):
        # 会话命中配置优先（与主链 _decorate_llm_request 同源），未取到才回退默认；
        # 会话命中配置存在但缺 provider_settings 时返回空 dict，不吞回全局默认。
        umo = {"provider_settings": {"default_personality": "gpt_demo"}}
        default = {"provider_settings": {"default_personality": "persona_demo"}}
        self.assertEqual(persona_provider_settings(umo, default), {"default_personality": "gpt_demo"})
        self.assertEqual(persona_provider_settings(None, default), {"default_personality": "persona_demo"})
        self.assertEqual(persona_provider_settings({"other": 1}, default), {})

    def test_style_labels_map_to_internal_keys_and_legacy_values_fall_back(self):
        for label, internal in (
            ("realistic(真人实拍)", "realistic"),
            ("illustration(手绘插画)", "illustration"),
            ("pixel(像素阵列)", "pixel"),
            ("logo(LOGO 设计)", "logo"),
            ("real3d(照片级三维渲染)", "real3d"),
            ("cg3d(风格化三维渲染)", "cg3d"),
            ("auto(自动)", "auto"),
            ("illustration", "illustration"),
            # 有意不做旧值兼容：1.1.6 之前的标签一律回退 default(通用)，升级后需重新
            # 在 WebUI 选一次（用户量小，口头通知即可）。别把它"修"成别名表。
            ("realistic(写实)", "default"),
            ("anime(动漫)", "default"),
            ("3d(3D渲染)", "default"),
            ("cinematic(电影感)", "default"),
            ("figurine(手办化)", "default"),
            ("cyberpunk(赛博朋克)", "default"),
            ("anime", "default"),
            ("3d", "default"),
            ("不存在的风格", "default"),
        ):
            with self.subTest(label=label):
                cfg = load_config({"optimizer_config": {"optimizer_style": label}})
                self.assertEqual(cfg.optimizer_style, internal)

    def test_switch_values_are_honored(self):
        # 显式写进配置的开关必须被采纳：配置键被默默忽略属静默失效，看不到报错
        cfg = load_config({
            "optimizer_config": {"optimize_plain_draw": True},
            "task_config": {"at_trigger_user": False},
        })
        self.assertTrue(cfg.optimize_plain_draw)
        self.assertFalse(cfg.at_trigger_user)

    def test_optimizer_in_use_is_independent_of_style_linkage(self):
        # 「是否走副脑」只由总开关 + 任务来源决定，与成像基准的联动无关。
        cfg = load_config({"optimizer_config": {"optimize_plain_draw": True}})
        self.assertTrue(optimizer_in_use(cfg, persona=True, plain_draw_tool=False))
        self.assertTrue(optimizer_in_use(cfg, persona=False, plain_draw_tool=True))
        # /画 等指令路径（plain_draw_tool=False）即使开关开启也不经副脑。
        self.assertFalse(optimizer_in_use(cfg, persona=False, plain_draw_tool=False))
        off = load_config({"optimizer_config": {"optimize_plain_draw": False}})
        self.assertTrue(optimizer_in_use(off, persona=True, plain_draw_tool=False))
        self.assertFalse(optimizer_in_use(off, persona=False, plain_draw_tool=True))
        # 总开关关闭：任何路径都不调用副脑。
        disabled = load_config({"optimizer_config": {"enable_optimizer": False, "optimize_plain_draw": True}})
        self.assertFalse(optimizer_in_use(disabled, persona=True, plain_draw_tool=True))
        self.assertFalse(optimizer_in_use(disabled, persona=False, plain_draw_tool=True))

    def test_style_arg_consumed_only_with_optimizer_or_fallback_suffix(self):
        # 主 LLM 的基准参数只在两种情形被消费：本轮副脑参与，或降级后缀注入开启；
        # 其余情形丢弃（没有消费方）。这是规格边界，改动前请先改这里。
        auto = load_config({"optimizer_config": {"optimizer_style": "auto(自动)"}})
        with_fallback = load_config({"optimizer_config": {
            "optimizer_style": "auto(自动)", "fallback_style_injection": True,
        }})
        self.assertTrue(style_arg_consumed(auto, use_optimizer=True))
        self.assertFalse(style_arg_consumed(auto, use_optimizer=False))
        self.assertTrue(style_arg_consumed(with_fallback, use_optimizer=False))
        self.assertTrue(style_arg_consumed(with_fallback, use_optimizer=True))
        # 配置写死基准时，配置优先与是否消费无关（resolve_style 保证）
        fixed = load_config({"optimizer_config": {"optimizer_style": "realistic(真人实拍)"}})
        self.assertTrue(style_arg_consumed(fixed, use_optimizer=True))

    def test_invalid_and_duplicate_providers_are_removed(self):
        raw = {"providers": [
            {"id":"a","api_type":"openai_image","base_url":"https://example.invalid/v1","api_keys":"x","timeout":1},
            {"id":"a","api_type":"openai_chat","base_url":"https://example.invalid/v1","api_keys":"y"},
            {"id":"b","api_type":"bad","base_url":"x","api_keys":"y"},
        ]}
        cfg = load_config(raw)
        self.assertEqual([p.id for p in cfg.providers], ["a"])
        self.assertEqual(cfg.providers[0].timeout, 10)

    def test_quota_id_lists_are_line_items_only(self):
        # 名单按行解析；解析错了只会静默改变谁被限流，不会报错
        ids = load_config({"quota_config": {"blacklist_ids": "10001\n10002"}})
        self.assertEqual(ids.quota.blacklist_ids, frozenset({"10001", "10002"}))
        comma = load_config({"quota_config": {"blacklist_ids": "10001,10002"}})
        self.assertEqual(comma.quota.blacklist_ids, frozenset({"10001,10002"}))

    def test_quota_config_bounds_and_id_sets(self):
        cfg = load_config({"quota_config": {
            "enable_quota": True,
            "blacklist_ids": ["10001", "10002"],
            "unlimited_whitelist_ids": "10003\n10004",
            "daily_quota_target": -2,
            "daily_checkin_quota_min": 5,
            "daily_checkin_quota_max": 2,
        }})
        self.assertTrue(cfg.quota.enabled)
        self.assertEqual(cfg.quota.blacklist_ids, frozenset({"10001", "10002"}))
        self.assertEqual(cfg.quota.unlimited_whitelist_ids, frozenset({"10003", "10004"}))
        self.assertEqual(cfg.quota.daily_quota_target, 0)
        self.assertEqual((cfg.quota.checkin_quota_min, cfg.quota.checkin_quota_max), (5, 5))

    # C-1..C-4：百度「图像清晰度增强」配置解析（spec 变更令 v2.7）。
    def test_enhance_config_defaults_are_off_and_empty(self):
        # C-1：默认关闭 + key 为空 ⇒ 不可能有任何百度网络调用；8 键默认值与官方限值一致。
        enhance = load_config({}).enhance
        self.assertFalse(enhance.enabled)
        self.assertEqual(enhance.api_key, "")
        self.assertEqual(enhance.secret_key, "")
        self.assertEqual(enhance.max_image_mb, 10)
        self.assertEqual(enhance.max_edge, 5000)
        self.assertEqual(enhance.max_aspect, 4.0)
        self.assertEqual(enhance.timeout_seconds, 20)
        self.assertFalse(enhance.enable_proxy)
        self.assertFalse(enhance.configured)

    def test_baidu_config_strips_keys_and_requires_the_pair(self):
        # v1.4.3：增强与放大共用**一整对**凭据；去空白，任一为空即未配置（零请求）。
        cfg = load_config({"baidu_config": {
            "api_key": " K ", "secret_key": " S ",
        }}).baidu
        self.assertEqual(cfg.api_key, "K")
        self.assertEqual(cfg.secret_key, "S")
        self.assertTrue(cfg.configured)
        self.assertFalse(load_config({"baidu_config": {"api_key": "K"}}).baidu.configured)
        # 旧组（enhance_config / upscale_config）退役后**不是**运行时后门：填了也不读。
        legacy = load_config({"enhance_config": {
            "enable": True, "api_key": "K", "secret_key": "S",
        }}).baidu
        self.assertFalse(legacy.configured)
        self.assertFalse(legacy.enable_enhance)
        self.assertFalse(legacy.enable_upscale)

    def test_baidu_config_clamps_shared_limits_once_for_both_endpoints(self):
        # v1.4.3：共享容量 1-10 MB、共享超时 5-60 s，错值不许崩也不许越界；
        # 端点有效值另按各自官方硬限夹断（增强 ≤10、放大 ≤4）。
        cfg = load_config({"baidu_config": {
            "max_image_mb": 99, "timeout_seconds": 999,
        }}).baidu
        self.assertEqual((cfg.max_image_mb, cfg.timeout_seconds), (10, 60))
        self.assertEqual((cfg.enhance_image_mb, cfg.upscale_image_mb), (10, 4))
        low = load_config({"baidu_config": {
            "max_image_mb": 0, "timeout_seconds": 1,
        }}).baidu
        self.assertEqual((low.max_image_mb, low.timeout_seconds), (1, 5))
        self.assertEqual((low.enhance_image_mb, low.upscale_image_mb), (1, 1))
        bad = load_config({"baidu_config": {
            "max_image_mb": "abc", "timeout_seconds": None,
        }}).baidu
        self.assertEqual((bad.max_image_mb, bad.timeout_seconds), (10, 20))
        shared = load_config({"baidu_config": {"max_image_mb": 7}}).baidu
        self.assertEqual((shared.enhance_image_mb, shared.upscale_image_mb), (7, 4))

    def test_compress_mb_fields_stay_floats_and_old_int_units_are_not_read(self):
        # v1.4.3：容量只按 MB 暴露且是小数；旧的 KB/字节键退役，不再参与解析。
        schema = json.loads((ROOT / "_conf_schema.json").read_text("utf-8"))
        items = schema["reference_compress_config"]["items"]
        self.assertEqual(items["target_mb"]["type"], "float")
        self.assertEqual(items["min_mb"]["type"], "float")
        self.assertNotIn("target_kb", items)
        self.assertNotIn("min_bytes", items)

        cfg = load_config({"reference_compress_config": {
            "target_mb": 0.0625, "min_mb": 0.0,
        }}).reference_compress
        self.assertIsInstance(cfg.target_mb, float)
        self.assertEqual(cfg.target_mb, 0.0625)
        self.assertEqual(cfg.target_bytes, 65_536)
        self.assertEqual(cfg.min_bytes, 0)

        legacy = load_config({"reference_compress_config": {
            "target_kb": 64, "min_bytes": 0,
        }}).reference_compress
        self.assertEqual(legacy.target_mb, items["target_mb"]["default"])
        self.assertEqual(legacy.min_mb, items["min_mb"]["default"])

    def test_enhance_raw_byte_limit_matches_the_base64_limit(self):
        # C-4：原图字节上限 = 10 MiB × 3/4 = 7 864 320 B，其 base64 恰好不超过 10 MiB。
        import base64

        enhance = load_config({}).enhance
        self.assertEqual(enhance.max_raw_bytes, 7_864_320)
        self.assertEqual(enhance.max_raw_bytes, 10 * 1024 * 1024 * 3 // 4)
        encoded = base64.b64encode(b"x" * enhance.max_raw_bytes)
        self.assertLessEqual(len(encoded), 10 * 1024 * 1024)

    def test_api_types_keep_chat_and_dashscope(self):
        # 上游 imago v1.3.0 删了这两个 api_type；融合版必须保留（团队目标 + DESIGN §5.1）。
        # 三处断言互相独立，任一处被上游「顺手删掉」都会红。
        from imago_fusion.core.config import API_TYPES
        from imago_fusion.providers import ADAPTERS

        self.assertIn("openai_chat", API_TYPES)
        self.assertIn("dashscope_multimodal", API_TYPES)
        # ADAPTERS 必须覆盖 API_TYPES（providers/__init__.py 的既有约定）
        self.assertEqual(set(ADAPTERS), set(API_TYPES))
        # schema 的 api_type.options 在 v1.3.0 恰 7 项：旧六型原顺序 + xai_image 末尾
        # （契约 C1；旧六型一个都不能少）；含 chat/dashscope 这两个上游删掉的类型。
        schema = json.loads((ROOT / "_conf_schema.json").read_text("utf-8"))
        options = schema["providers"]["templates"]["provider"]["items"]["api_type"]["options"]
        self.assertEqual(
            options,
            [
                "openai_image", "openai_chat", "gemini_official",
                "dashscope_multimodal", "custom_endpoint", "astrbot_native", "xai_image",
            ],
        )
        self.assertLessEqual({"openai_chat", "dashscope_multimodal"}, set(options))

    def test_baidu_schema_group_matches_the_parser(self):
        # schema 的 baidu_config 组与 core.config 的读取点一一对应：10 键、五项默认关闭、
        # 解析结果与声明一致（schema 改了但解析没跟着改会红）。
        schema = json.loads((ROOT / "_conf_schema.json").read_text("utf-8"))
        self.assertNotIn("enhance_config", schema)
        self.assertNotIn("upscale_config", schema)
        items = schema["baidu_config"]["items"]
        self.assertEqual(
            set(items),
            {
                "api_key", "secret_key", "enable_enhance", "enable_upscale",
                "enable_color_enhance", "enable_contrast_enhance", "enable_dehaze",
                "timeout_seconds", "enable_proxy", "max_image_mb",
            },
        )
        for key in ("enable_enhance", "enable_upscale", "enable_color_enhance", "enable_contrast_enhance", "enable_dehaze"):
            self.assertEqual(items[key]["type"], "bool")
            self.assertIs(items[key]["default"], False)
        self.assertEqual(items["api_key"]["default"], "")
        self.assertEqual(items["secret_key"]["default"], "")
        defaults = load_config({}).baidu
        for attr, key in (
            ("api_key", "api_key"),
            ("secret_key", "secret_key"),
            ("enable_enhance", "enable_enhance"),
            ("enable_upscale", "enable_upscale"),
            ("enable_color_enhance", "enable_color_enhance"),
            ("enable_contrast_enhance", "enable_contrast_enhance"),
            ("enable_dehaze", "enable_dehaze"),
            ("timeout_seconds", "timeout_seconds"),
            ("enable_proxy", "enable_proxy"),
            ("max_image_mb", "max_image_mb"),
        ):
            with self.subTest(key=key):
                self.assertEqual(defaults.__getattribute__(attr), items[key]["default"])

    def test_baidu_endpoint_views_keep_their_own_hard_limits(self):
        """共享凭据/容量，但两个端点的硬限与开关各自独立。"""
        cfg = load_config({"baidu_config": {
            "enable_enhance": True, "enable_upscale": True, "max_image_mb": 10,
        }}).baidu
        enhance = cfg.enhance_view()
        upscale = cfg.upscale_view()
        self.assertTrue(enhance.enabled)
        self.assertTrue(upscale.enabled)
        self.assertEqual(enhance.max_image_mb, 10)
        self.assertEqual(upscale.max_image_mb, 4)
        # 官方硬限派生量：增强 base64 ≤10M ⇒ 原图 7 864 320 B；放大 ≤4M ⇒ 3 145 728 B。
        self.assertEqual(enhance.max_raw_bytes, 7_864_320)
        self.assertEqual(upscale.max_raw_bytes, 3_145_728)
        # 像素乘积上限是放大侧的**固定内控**（2000×2000），不是配置键。
        self.assertEqual(upscale.max_pixels, 4_000_000)
        # 开关互不串读：只开增强不会点亮放大，反之亦然。
        only_enhance = load_config({"baidu_config": {"enable_enhance": True}}).baidu
        self.assertTrue(only_enhance.enhance_view().enabled)
        self.assertFalse(only_enhance.upscale_view().enabled)
        only_upscale = load_config({"baidu_config": {"enable_upscale": True}}).baidu
        self.assertFalse(only_upscale.enhance_view().enabled)
        self.assertTrue(only_upscale.upscale_view().enabled)
        # 两把 Key 必须同一应用：缺一即两端点都视为未配置。
        half = load_config({"baidu_config": {"api_key": "K"}}).baidu
        self.assertFalse(half.enhance_view().configured)
        self.assertFalse(half.upscale_view().configured)

    def test_inject_reference_note_defaults_agree_everywhere(self):
        """U18：开关默认值三方一致（schema == load_config == RuntimeConfig 默认）。"""
        from imago_fusion.core.models import RuntimeConfig

        schema = json.loads((ROOT / "_conf_schema.json").read_text("utf-8"))
        item = schema["task_config"]["items"]["inject_reference_note"]
        self.assertEqual(item["type"], "bool")
        self.assertIs(item["default"], True)
        self.assertIs(load_config({}).inject_reference_note, True)
        self.assertIs(RuntimeConfig(providers=()).inject_reference_note, True)
        # 显式关闭要真的落地（不是「schema 有、解析不转发」的静默丢键）
        self.assertIs(
            load_config({"task_config": {"inject_reference_note": False}}).inject_reference_note,
            False,
        )
        self.assertEqual(
            set(schema["task_config"]["items"]),
            {
                "generation_timeout", "llm_retry", "max_concurrent_tasks", "llm_caption",
                "llm_caption_pregen", "at_trigger_user", "inject_reference_note", "inject_identity_summary", "debug_mode",
            },
        )

    def test_identity_summary_defaults_on_without_migration(self):
        from imago_fusion.core.models import RuntimeConfig

        item = json.loads((ROOT / "_conf_schema.json").read_text("utf-8"))["task_config"]["items"]["inject_identity_summary"]
        self.assertEqual(item["type"], "bool")
        self.assertIs(item["default"], True)
        self.assertIs(RuntimeConfig(providers=()).inject_identity_summary, True)
        self.assertIs(load_config({}).inject_identity_summary, True)
        for value in (True, False):
            self.assertIs(load_config({"task_config": {"inject_identity_summary": value}}).inject_identity_summary, value)

    def test_debug_mode_defaults_off_without_migration(self):
        from imago_fusion.core.models import RuntimeConfig

        item = json.loads((ROOT / "_conf_schema.json").read_text("utf-8"))["task_config"]["items"]["debug_mode"]
        self.assertEqual(item["type"], "bool")
        self.assertIs(item["default"], False)
        self.assertIs(RuntimeConfig(providers=()).debug_mode, False)
        self.assertIs(load_config({"task_config": {"llm_caption": True}}).debug_mode, False)
        self.assertIs(load_config({"task_config": {"debug_mode": True}}).debug_mode, True)
        self.assertIs(load_config({"task_config": {"debug_mode": "false"}}).debug_mode, False)


class SecurityTests(unittest.TestCase):

    def test_extra_params(self):
        self.assertEqual(parse_extra_params('--quality high --seed "12"'), {"quality": "high", "seed": "12"})
        with self.assertRaises(ValueError):
            parse_extra_params("--timeout 2")
        # 保留键必须报错拒绝：防止覆盖 n/model/size/prompt/messages 放大成本或改配置。
        for key in ("n", "model", "size", "prompt", "count", "messages"):
            with self.subTest(key=key):
                with self.assertRaises(ValueError) as ctx:
                    parse_extra_params(f"--{key} value")
                self.assertIn(f"不允许的附加参数: {key}", str(ctx.exception))

    def test_redaction(self):
        text = redact("api_key=secret data:image/png;base64,AAAA")
        self.assertNotIn("secret", text); self.assertNotIn("AAAA", text)
        debug = redact_debug("token=secret https://example.invalid/image?id=123456789 /tmp/private/a.png")
        self.assertNotIn("secret", debug)
        self.assertNotIn("example.invalid", debug)
        self.assertNotIn("123456789", debug)
        self.assertNotIn("/tmp/private", debug)
        long_text = "完整调试内容" * 5000
        self.assertEqual(redact_debug(long_text), long_text)

    def test_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(ensure_child(root, root / "a").parent, root.resolve())
            with self.assertRaises(ValueError): ensure_child(root, root / ".." / "escape")
        self.assertNotIn("/", safe_component("../persona"))


class PersonaStoreTests(unittest.TestCase):

    def test_summary_persists_until_explicit_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PersonaStore(Path(tmp), 1024)
            store.set_summary("p", "old", "black hair", manual=False)
            # Prompt 变化不再让摘要失效（摘要只认用户显式重建/保存）。
            self.assertEqual(store.get_summary("p", "new")["summary"], "black hair")
            store.set_summary("p", "old", "manual", manual=True)
            self.assertEqual(store.get_summary("p", "new")["summary"], "manual")
            store.add_reference("p", b"image", "image/png")
            with self.assertRaises(DuplicateImage): store.add_reference("p", b"image", "image/png")

    def test_summary_survives_reference_deletion(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PersonaStore(Path(tmp), 1024)
            reference = store.add_reference("p", b"new-image", "image/png")
            store.set_summary("p", "prompt", "summary", manual=False, reference_names=[reference["name"]])
            store.delete_reference("p", reference["name"])
            self.assertEqual(store.get_summary("p", "prompt")["summary"], "summary")

    def test_task_inputs_outputs_and_manifest_are_persisted_without_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PersonaStore(Path(tmp), 1024)
            task_id = "a" * 32
            inputs = store.persist_task_inputs(task_id, [ImageInput(b"reference", "image/png")])
            output = store.task_output_dir(task_id) / "result.png"
            output.write_bytes(b"result")
            outputs = store.record_task_outputs(task_id, [output])
            store.update_task_manifest(task_id, kind="draw", state="succeeded")
            manifest = json.loads((store.task_dir(task_id) / "task.json").read_text("utf-8"))
            self.assertEqual(inputs[0]["size"], len(b"reference"))
            self.assertEqual(outputs[0]["file"], "result.png")
            self.assertEqual(manifest["input_count"], 1)
            self.assertEqual(manifest["output_count"], 1)
            self.assertFalse(any(key in manifest for key in ("user_id", "bot_id", "umo", "persona_id", "url")))


class QuotaStoreTests(unittest.TestCase):

    def test_failed_and_cancelled_states_are_refundable(self):
        for state in TaskState:
            expected = 3 if state in (TaskState.FAILED, TaskState.CANCELLED) else 0
            self.assertEqual(terminal_refund_amount(state, 3), expected, state.value)
        self.assertEqual(terminal_refund_amount(TaskState.FAILED, 0), 0)
        with tempfile.TemporaryDirectory() as tmp:
            policy = QuotaConfig(enabled=True, daily_refresh_enabled=True, daily_quota_target=5)
            store = QuotaStore(Path(tmp), lambda: "2026-07-22")
            self.assertEqual(store.consume("10001", 2, policy).snapshot.quota, 3)
            self.assertEqual(store.refund("10001", 2, policy).quota, 5)

    def test_daily_refresh_resets_low_and_high_balances_to_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            today = ["2026-07-22"]
            policy = QuotaConfig(enabled=True, daily_refresh_enabled=True, daily_quota_target=2)
            store = QuotaStore(Path(tmp), lambda: today[0])
            self.assertEqual(store.inspect("10001", policy).quota, 2)
            decision = store.consume("10001", 1, policy)
            self.assertTrue(decision.allowed)
            self.assertEqual(decision.snapshot.quota, 1)
            store.adjust("10001", "add", 5, policy)
            today[0] = "2026-07-23"
            self.assertEqual(store.inspect("10001", policy).quota, 2)
            store.adjust("10001", "set", 0, policy)
            self.assertEqual(store.inspect("10001", policy).quota, 0)
            today[0] = "2026-07-24"
            self.assertEqual(store.inspect("10001", policy).quota, 2)

    def test_blacklist_precedes_unlimited_whitelist(self):
        # 黑名单用户即使是白名单也要被拒；断言必须区分"黑名单拦下"与"额度不足"，
        # 否则把黑名单逻辑整段架空、只靠 0 额度拒绝也能让 .allowed 为 False（变异验证抓到过）。
        with tempfile.TemporaryDirectory() as tmp:
            policy = QuotaConfig(
                enabled=True,
                daily_quota_target=50,
                blacklist_ids=frozenset({"10001"}),
                unlimited_whitelist_ids=frozenset({"10001", "10002"}),
            )
            store = QuotaStore(Path(tmp), lambda: "2026-07-22")
            check = store.can_consume("10001", 1, policy)
            self.assertFalse(check.allowed)
            self.assertIn("无法使用绘图功能", check.reason)
            # 扣费路径同样要拦：不能只在查询接口里生效
            charged = store.consume("10001", 1, policy)
            self.assertFalse(charged.allowed)
            self.assertEqual(charged.charged, 0)
            self.assertEqual(store.inspect("10001", policy).quota, 50)
            # 白名单用户不受影响且不扣额度
            decision = store.consume("10002", 4, policy)
            self.assertTrue(decision.allowed)
            self.assertEqual(decision.charged, 0)

    def test_checkin_once_per_day_and_bulk_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = QuotaConfig(
                enabled=True,
                daily_refresh_enabled=False,
                checkin_enabled=True,
                checkin_quota_min=2,
                checkin_quota_max=4,
            )
            store = QuotaStore(Path(tmp), lambda: "2026-07-22", randint=lambda low, high: 3)
            first = store.checkin("10001", policy)
            second = store.checkin("10001", policy)
            self.assertTrue(first.success)
            self.assertEqual((first.reward, first.snapshot.quota), (3, 3))
            self.assertFalse(second.success)
            rows = store.set_many([{"user_id": "10001", "quota": 8}, {"user_id": "10002", "quota": 1}], policy)
            self.assertEqual({row["user_id"]: row["quota"] for row in rows}, {"10001": 8, "10002": 1})


class ProviderTests(unittest.TestCase):

    def test_common_response_formats(self):
        adapter = OpenAIImageAdapter(ProviderConfig("a","openai_image","https://example.invalid",("k",)))
        values = adapter.parse_common({"data":[{"url":"https://example.invalid/a.png"},{"b64_json":"aW1hZ2U="}]})
        self.assertEqual(len(values), 2)
        self.assertEqual(values[1].data, b"image")

    def test_gemini_file_uri_appends_key_when_missing(self):
        # 1.1.0：第三个参数是节点 base_url 的 netloc（同域才补 key，见 DESIGN §4 B1 / F1）。
        from imago_fusion.providers.gemini import _file_uri_with_key
        host = "example.invalid"
        self.assertEqual(
            _file_uri_with_key("https://example.invalid/v1beta/files/abc", "k1", host),
            "https://example.invalid/v1beta/files/abc?key=k1",
        )
        self.assertEqual(
            _file_uri_with_key("https://example.invalid/v1beta/files/abc?alt=media", "k1", host),
            "https://example.invalid/v1beta/files/abc?alt=media&key=k1",
        )
        # 已带 key 或 api_key 为空时原样返回
        self.assertEqual(
            _file_uri_with_key("https://example.invalid/v1beta/files/abc?key=old", "k1", host),
            "https://example.invalid/v1beta/files/abc?key=old",
        )
        self.assertEqual(
            _file_uri_with_key("https://example.invalid/v1beta/files/abc", "", host),
            "https://example.invalid/v1beta/files/abc",
        )
        # 跨域（中转/第三方对象存储）一律不补 key
        self.assertEqual(
            _file_uri_with_key("https://cdn.third-party.invalid/v1beta/files/abc", "k1", host),
            "https://cdn.third-party.invalid/v1beta/files/abc",
        )

    def test_valid_responses_without_images_are_no_output(self):
        with self.assertRaises(NoOutputError):
            OpenAIImageAdapter.parse_common({"data": []})
        with self.assertRaises(NoOutputError):
            DashScopeMultimodalAdapter.parse_response({"output": {"choices": []}})

    def test_dashscope_qwen_request_and_response(self):
        adapter = DashScopeMultimodalAdapter(ProviderConfig(
            "qwen", "dashscope_multimodal", "https://example.invalid/generation", ("k",),
            model="qwen-image-3.0-pro",
        ))
        request = GenerationRequest(
            "画一张测试图",
            count=2,
            size="1024x1536",
            references=[ImageInput(b"image", "image/png")],
            extra_params={
                "prompt_extend": "false",
                "negative_prompt": "模糊",
                "seed": "7",
                "watermark": "true",
            },
        )
        body = adapter.build_body(request)
        self.assertEqual(body["model"], "qwen-image-3.0-pro")
        content = body["input"]["messages"][0]["content"]
        self.assertTrue(content[0]["image"].startswith("data:image/png;base64,"))
        self.assertEqual(content[1], {"text": "画一张测试图"})
        # size 原样透传：插件不再把 x 换成 *
        self.assertEqual(body["parameters"]["size"], "1024x1536")
        self.assertEqual(body["parameters"]["n"], 2)
        self.assertIs(body["parameters"]["prompt_extend"], False)
        self.assertEqual(body["parameters"]["seed"], 7)
        self.assertIs(body["parameters"]["watermark"], True)
        values = adapter.parse_response({
            "output": {"choices": [{"message": {"content": [{"image": "https://example.invalid/result.png"}]}}]},
        })
        self.assertEqual(values[0].url, "https://example.invalid/result.png")

    def test_malformed_chat_payload_is_diagnostic_provider_error(self):
        class Response:
            status = 200

            async def json(self, content_type=None):
                return []

        class RequestContext:
            async def __aenter__(self):
                return Response()

            async def __aexit__(self, *_args):
                return False

        class Session:
            def post(self, *_args, **_kwargs):
                return RequestContext()

        adapter = OpenAIChatAdapter(ProviderConfig(
            "a", "openai_chat", "https://example.invalid/v1", ("k",), model="m"
        ))
        with self.assertRaisesRegex(UnsupportedResponse, "响应格式无效"):
            asyncio.run(adapter.generate(Session(), GenerationRequest("draw"), "key"))


class PromptingTests(unittest.TestCase):

    def test_optimizer_falls_back_to_safe_default_and_keeps_fixed_protocol(self):
        # 自定义提示词为空时回落到内置安全默认（接线，不校验默认文案内容）
        prompt = optimizer_system("", "illustration", persona=True)
        self.assertIn(DEFAULT_OPTIMIZER_SYSTEM, prompt)


class SafeCreationErrorTests(unittest.TestCase):

    def test_whitelist_messages_pass_through(self):
        for text in (
            "提示词不能为空",
            "未配置有效图片节点",
            "Persona 不存在或 prompt 为空",
            "引用消息图片无法获取",
            "插件正在关闭",
            "外观摘要不能为空",
            "请在同一条消息中附带图片",
        ):
            with self.subTest(text=text):
                self.assertEqual(safe_creation_error_message(ValueError(text)), text)
        # 冒号结尾的前缀允许后跟参数
        self.assertEqual(safe_creation_error_message(ValueError("绘图额度不足: 3")), "绘图额度不足: 3")
        self.assertEqual(safe_creation_error_message(ValueError("不允许的附加参数: n")), "不允许的附加参数: n")

    def test_reference_messages_exact_only_and_http_status(self):
        for text in ("参考图过大", "远程响应不是图片", "不允许访问私网或本地地址", "图片格式或大小不符合要求"):
            with self.subTest(text=text):
                self.assertEqual(safe_creation_error_message(ValueError(text)), text)
        # 拼接变体与三位数以外的状态码不放行
        self.assertEqual(safe_creation_error_message(ValueError("参考图过大 extra junk")), "任务参数无效")
        self.assertEqual(safe_creation_error_message(ValueError("参考图 HTTP 502")), "参考图 HTTP 502")
        self.assertEqual(safe_creation_error_message(ValueError("参考图 HTTP 5020")), "任务参数无效")

    def test_unknown_errors_are_generic_and_redacted(self):
        self.assertEqual(safe_creation_error_message(RuntimeError("boom")), "插件暂时无法创建任务")
        message = safe_creation_error_message(RuntimeError("api_key=sk-verysecret"))
        self.assertNotIn("sk-verysecret", message)


class ProviderErrorDetailTests(unittest.IsolatedAsyncioTestCase):
    class _FakeResponse:
        def __init__(self, status=200, payload=None, text=None):
            self.status = status
            self._payload = payload
            self._text = text

        async def json(self, content_type=None):
            if self._payload is None:
                raise ValueError("响应体不是 JSON")
            return self._payload

        async def text(self):
            return self._text or ""

    async def test_nested_openai_error_is_surfaced(self):
        payload = {
            "error": {
                "message": "图片尺寸超限",
                "type": "invalid_request_error",
                "code": "invalid_request",
            }
        }
        with self.assertRaises(ProviderError) as ctx:
            await ProviderAdapter.response_json(self._FakeResponse(status=400, payload=payload))
        message = str(ctx.exception)
        self.assertIn("图片尺寸超限", message)
        self.assertIn("code=invalid_request", message)
        self.assertIn("type=invalid_request_error", message)

    async def test_top_level_code_message_is_surfaced(self):
        payload = {"code": "InvalidParameter", "message": "参数错误"}
        with self.assertRaises(ProviderError) as ctx:
            await ProviderAdapter.response_json(self._FakeResponse(status=400, payload=payload))
        message = str(ctx.exception)
        self.assertIn("code=InvalidParameter", message)
        self.assertIn("参数错误", message)

    async def test_non_json_body_falls_back_to_raw_text(self):
        with self.assertRaises(ProviderError) as ctx:
            await ProviderAdapter.response_json(self._FakeResponse(status=502, text="Gateway Timeout (relay)"))
        message = str(ctx.exception)
        self.assertIn("HTTP 502", message)
        self.assertIn("Gateway Timeout (relay)", message)


class DuplicateRequestTests(unittest.TestCase):

    def test_same_trigger_message_is_duplicate_regardless_of_wording(self):
        records = [{"dedupe_key": "A", "trigger_message_id": "m1", "created_at": 100.0}]
        # 同一条触发消息：措辞不同（指纹不同）也判重复——一条消息只建一个任务。
        self.assertTrue(is_duplicate_request(records, dedupe_key="B", trigger_message_id="m1", now=101.0))
        # 用户新发一条消息（ID 不同）：允许再生成同一画面。
        self.assertFalse(is_duplicate_request(records, dedupe_key="A", trigger_message_id="m2", now=101.0))
        # 缺少触发消息 ID：退化为「同内容 + 时间窗」。
        self.assertTrue(is_duplicate_request(records, dedupe_key="A", trigger_message_id="", now=101.0))
        self.assertFalse(is_duplicate_request(records, dedupe_key="B", trigger_message_id="", now=101.0))
        self.assertFalse(
            is_duplicate_request(
                records, dedupe_key="A", trigger_message_id="",
                now=100.0 + DEDUPE_WINDOW_SECONDS + 1,
            )
        )

    def test_in_flight_task_blocks_without_message_id_beyond_window(self):
        # 退化路径：在途任务不受窗口限制（出图可能远超窗口），超窗仍算重复；
        # 已结束任务超过窗口后放行。
        in_flight = [{
            "dedupe_key": "A", "trigger_message_id": "", "created_at": 100.0, "pending": True,
        }]
        self.assertTrue(
            is_duplicate_request(
                in_flight, dedupe_key="A", trigger_message_id="",
                now=100.0 + DEDUPE_WINDOW_SECONDS + 1,
            )
        )
        finished = [{**in_flight[0], "pending": False}]
        self.assertFalse(
            is_duplicate_request(
                finished, dedupe_key="A", trigger_message_id="",
                now=100.0 + DEDUPE_WINDOW_SECONDS + 1,
            )
        )
        # 双方都有消息 ID 时仍只比 ID：在途标记不参与判定。
        self.assertFalse(
            is_duplicate_request(
                [{**in_flight[0], "trigger_message_id": "m1"}],
                dedupe_key="A", trigger_message_id="m2", now=100.0,
            )
        )


class ReleaseVersionGuardTests(unittest.TestCase):
    """Star 自动登记后，版本只在元数据、包和说明中声明。"""

    PLACES = ("metadata.yaml", "__init__.py", "README.md")

    @staticmethod
    def _versions() -> dict[str, str]:
        import re

        metadata = (ROOT / "metadata.yaml").read_text("utf-8")
        package = (ROOT / "__init__.py").read_text("utf-8")
        readme = (ROOT / "README.md").read_text("utf-8")
        return {
            "metadata.yaml": re.search(r"^version:\s*(\S+)\s*$", metadata, re.MULTILINE).group(1),
            "__init__.py": re.search(r"__version__\s*=\s*[\"']([^\"']+)[\"']", package).group(1),
            "README.md": re.search(r"^- 版本：`([^`]+)`", readme, re.MULTILINE).group(1),
        }

    def test_release_version_is_synced_across_three_places(self):
        versions = self._versions()
        self.assertEqual(
            set(versions),
            set(self.PLACES),
            f"版本号取材点变了：{sorted(versions)}",
        )
        for place, version in versions.items():
            self.assertRegex(version, r"^\d+\.\d+\.\d+$", f"{place} 的版本号不是 x.y.z：{version!r}")
        # 三处必须完全相同（不只各自合法）——这就是 bump 时最容易漏的地方。
        self.assertEqual(
            len(set(versions.values())),
            1,
            "三处版本号不一致（bump 时漏改）：" + "、".join(f"{k}={v}" for k, v in versions.items()),
        )
        # 当前发布线：CHANGELOG 顶部小节必须与三处版本同号（文档指针不脱钩）。
        changelog = (ROOT / "CHANGELOG.md").read_text("utf-8")
        heading = next(line for line in changelog.splitlines() if line.startswith("## "))
        current = versions["metadata.yaml"]
        self.assertIn(
            current,
            heading,
            f"CHANGELOG 顶部标题 {heading!r} 与当前版本 {current} 不同步",
        )


if __name__ == "__main__": unittest.main()
