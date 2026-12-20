"""v1.4.3：A/B 单腿参考图文字降级、纯文字请求形状、配文退役与像素守卫。

这些用例的执行入口就是真实代码路径：``_generate`` / ``_text_stage`` /
``_fallback_caption`` / ``_pregen_caption`` / ``_build_caption``。假适配器记录每一次
真实出站请求（节点、模型、参考图张数、prompt），假 captioner 记录每一次识图调用。
因此"纯文字腿没有附图""降级阶段视觉调用为 0"这类断言落点是**实际出站形状与调用
次数**，不是某个内部标志位。

覆盖的四条验收：
1. A 用专用提示（``caption_prompt`` + 不可覆盖的安全规约）而不是副脑/提前识图；纯 B
   没有视觉 provider 也能降级，且视觉调用严格 0；缺字节/错 Persona 不猜。
2. 每节点共享 ``text_quota`` 与同一个单调 deadline；0 次、预算不足、取消都可解释；
   纯文字请求附图/关系声明为 0，正常带图仍保留。
3. 退役配文 ChatMemory（适配器文件、提示、两时点 ``contexts=`` 全部消失），普通
   配文与人设语气保留；压缩像素守卫只有一个来源。
4. 指令说明见 ``test_v143_commands.py``（读宿主 ``star_handlers_registry``）。
"""

import asyncio
import pathlib
import time
import types
import unittest
from unittest import mock

from imago_fusion.core import compress as reference_compress
from imago_fusion.core import models as models_module
from imago_fusion.core import prompting
from imago_fusion.core.errors import ProviderError, ProviderTimeout
from imago_fusion.core.models import (
    COMPRESS_MAX_PIXELS,
    DEFAULT_FALLBACK_CAPTION_PROMPT,
    DrawTask,
    GenerationRequest,
    ImageInput,
    ImageResult,
    ProviderConfig,
    ReferenceFallbackConfig,
    RuntimeConfig,
    TaskState,
)
from imago_fusion.core.prompting import REFERENCE_RELATION_SUFFIX, reference_caption_user_prompt
from imago_fusion.core.references import RejectionVerdict
from imago_fusion.services import persona_store
from imago_fusion.services import scheduler as scheduler_module
from imago_fusion.services.scheduler import TaskScheduler

IMAGE = b"\x89PNG\r\n\x1a\n-fake-bytes"
PACKAGE_ROOT = pathlib.Path(__file__).resolve().parents[1]
CAPTION_TEXT = "一名短发女性站在窗边，白色上衣，侧光。"
IDENTITY_TEXT = "白发红瞳的剑士。"


def _source(relative: str) -> str:
    return (PACKAGE_ROOT / relative).read_text(encoding="utf-8")


def _convertible(verdict_kind: str = "image_unsupported"):
    """把判定器固定成"可归因到附件、允许转文字"的结果。

    判定器自身的分类逻辑另有测试；这里只验调度层对 ``convertible`` 的处置。
    """
    verdict = RejectionVerdict(
        kind=verdict_kind,
        convertible=True,
        evidence=f"{verdict_kind}: image input rejected",
        detail="image input rejected",
    )
    return mock.patch.object(scheduler_module, "classify_rejection", return_value=verdict)


class DummySession:
    pass


def _provider(provider_id="node_a", *, enabled=True, models=(), limit=2):
    chain = tuple(models) or ("model",)
    return ProviderConfig(
        provider_id,
        "custom_endpoint",
        "https://example.invalid/v1",
        ("key",),
        model=chain[0],
        available_models=chain[1:],
        reference_image_limit=limit,
        enabled=enabled,
    )


def _runtime(**kwargs):
    options = {
        "providers": (),
        "generation_timeout": 120,
        "vision_provider_id": "vision",
        "reference_fallback": ReferenceFallbackConfig(enable=True, max_retries_per_node=1),
    }
    options.update(kwargs)
    return RuntimeConfig(**options)


class _Adapter:
    """记录 ``(node, model, 参考图张数)`` 与原始请求的假适配器。"""

    calls: list = []
    requests: list = []
    behaviour = None

    def __init__(self, config):
        self.config = config

    async def generate(self, session, request, key):
        type(self).calls.append((self.config.id, self.config.model, len(request.references)))
        type(self).requests.append(request)
        handler = type(self).behaviour
        if handler is not None:
            return handler(self.config, request, key, len(type(self).calls) - 1)
        return [ImageResult(data=b"image")]


class _Captioner:
    """假识图：记录每次调用的输入，可注入异常。"""

    def __init__(self, text=CAPTION_TEXT, *, error=None):
        self.text = text
        self.error = error
        self.calls = []

    async def __call__(self, task, config, prompt_text, images, *, timeout, max_chars):
        self.calls.append(
            {
                "task": task,
                "prompt": prompt_text,
                "images": list(images),
                "timeout": timeout,
                "max_chars": max_chars,
            }
        )
        if self.error is not None:
            raise self.error
        return self.text


class _SchedulerCase(unittest.IsolatedAsyncioTestCase):
    """调度层公共夹具：替换 ``custom_endpoint`` 适配器，用完还原。"""

    def setUp(self):
        self._old = scheduler_module.ADAPTERS.get("custom_endpoint")
        scheduler_module.ADAPTERS["custom_endpoint"] = _Adapter
        _Adapter.calls = []
        _Adapter.requests = []
        _Adapter.behaviour = None
        self.captioner = _Captioner()

    def tearDown(self):
        if self._old is None:
            scheduler_module.ADAPTERS.pop("custom_endpoint", None)
        else:
            scheduler_module.ADAPTERS["custom_endpoint"] = self._old

    def _scheduler(self, runtime, captioner=None):
        return TaskScheduler(
            lambda: runtime,
            DummySession(),
            lambda *_: True,
            lambda *_: None,
            captioner=self.captioner if captioner is None else captioner,
        )

    def _task(self, prompt="原文画面", *, persona=False, references=2):
        refs = [ImageInput(IMAGE, "image/png") for _ in range(references)]
        task = DrawTask(
            "task-0007",
            "umo",
            GenerationRequest(prompt, references=refs),
            persona_id="p1" if persona else "",
            persona_prompt=IDENTITY_TEXT if persona else "",
        )
        # ``_prepare`` 的写入点：降级只从这里重建用户原文。
        task.runtime["original_user_prompt"] = prompt
        return task

    @staticmethod
    def _identity(task, text=IDENTITY_TEXT):
        return persona_store.character_identity(
            task_id=task.id,
            persona_id=task.persona_id,
            persona_prompt=task.persona_prompt,
            summary=text,
            source=persona_store.IDENTITY_SOURCE_GENERATED,
            verified=True,
        )

    @staticmethod
    def _convertible_error():
        # 判定器被 mock 成 convertible，异常本身只需要是"附件相关"的供应商拒绝。
        return ProviderError("image input not supported", status=400)

    @staticmethod
    def _safety_error():
        return ProviderError("blocked", status=400, block_reason="SAFETY")


class FallbackLegTests(_SchedulerCase):
    """验收 1/2：A/B 单腿、共享额度与时钟、纯文字请求形状。"""

    async def test_convertible_rejection_sends_one_pure_text_leg(self):
        """A+B 混合：整组只发一次纯文字请求，附图与关系声明都为 0。"""

        def behaviour(config, request, key, index):
            if index == 0:
                raise self._convertible_error()
            return [ImageResult(data=b"image")]

        _Adapter.behaviour = behaviour
        runtime = _runtime(providers=(_provider(limit=3),))
        scheduler = self._scheduler(runtime)
        task = self._task(persona=True)
        # B 腿的前提：人设图**真的**随本轮请求发出去（显式 2 张 + 人设 1 张）。
        task.runtime["persona_references"] = [ImageInput(IMAGE, "image/png")]
        task.runtime["character_identity"] = self._identity(task)
        try:
            with _convertible():
                results = await scheduler._generate(task)
        finally:
            await scheduler.close()

        self.assertTrue(results)
        # 第一次带图（2 显式 + 1 人设），第二次纯文字：整组只多一次调用。
        self.assertEqual([call[2] for call in _Adapter.calls], [3, 0])
        image_request, text_request = _Adapter.requests
        self.assertEqual(len(image_request.references), 3)
        self.assertEqual(text_request.references, ())
        # 文字 prompt 由"用户原文 + A + B"各一次拼成，且没有关系声明。
        self.assertTrue(text_request.prompt.startswith("原文画面"))
        self.assertIn(prompting.FALLBACK_TEXT_HEADER.strip(), text_request.prompt)
        self.assertIn(CAPTION_TEXT, text_request.prompt)
        self.assertIn(prompting.FALLBACK_IDENTITY_HEADER.strip(), text_request.prompt)
        self.assertIn(IDENTITY_TEXT, text_request.prompt)
        self.assertNotIn(REFERENCE_RELATION_SUFFIX, text_request.prompt)
        # A 腿：一次识图、只拿到本轮实际提交的两张用户图、走专用提示。
        self.assertEqual(len(self.captioner.calls), 1)
        caption_call = self.captioner.calls[0]
        self.assertEqual(len(caption_call["images"]), 2)
        self.assertEqual(caption_call["prompt"], reference_caption_user_prompt("原文画面"))
        self.assertGreater(caption_call["timeout"], 0)
        self.assertEqual(caption_call["max_chars"], 200)
        info = task.runtime["reference_fallback"]
        self.assertTrue(info["attempted"])
        self.assertEqual(info["vision_calls"], 1)
        self.assertEqual(info["text_attempts"], 1)
        self.assertEqual(info["extra_attempts"], 1)
        self.assertEqual(info["mode"], "text")
        self.assertEqual(info["reason"], "succeeded")
        self.assertFalse(info["b_used"])
        self.assertTrue(info["notice"])
        self.assertNotIn("内容安全策略", info["notice"])
        # 纯文字成功快照：交给回吐闸的比较集为空，并标明"本轮按文字交付"。
        self.assertEqual(task.runtime["delivered_references"], [])
        self.assertEqual(task.runtime["delivered_reference_files"], [])
        self.assertEqual(task.runtime["delivered_reference_digests"], [])
        self.assertTrue(task.runtime["delivered_references_text"])
        # 逐腿清单：文字腿显式 0/0，kind 可解释。
        text_record = task.runtime["reference_plans"][-1]
        self.assertEqual(text_record["kind"], "text_fallback")
        self.assertEqual(text_record["explicit_sent"], 0)
        self.assertEqual(text_record["persona_sent"], 0)
        self.assertEqual(text_record["reason"], "text_fallback")

    async def test_safety_rejection_never_converts_to_text(self):
        """明确的内容/政策拒绝不借文字绕开：不降级、不识别图、不花额度。"""

        _Adapter.behaviour = lambda *_: (_ for _ in ()).throw(self._safety_error())
        runtime = _runtime(providers=(_provider(models=("m1", "m2")),))
        scheduler = self._scheduler(runtime)
        task = self._task(persona=True)
        task.runtime["character_identity"] = self._identity(task)
        try:
            with self.assertRaises(ProviderError):
                await scheduler._generate(task)
        finally:
            await scheduler.close()

        self.assertEqual([call[2] for call in _Adapter.calls], [2, 2])
        self.assertEqual(self.captioner.calls, [])
        self.assertNotIn("reference_fallback", task.runtime)

    async def test_transport_failure_never_converts_to_text(self):
        """不可归因的网络/传输故障不猜"是某张图被拒"。"""

        _Adapter.behaviour = lambda *_: (_ for _ in ()).throw(
            ProviderError("boom", source="transport")
        )
        runtime = _runtime(providers=(_provider(models=("m1", "m2")),))
        scheduler = self._scheduler(runtime)
        task = self._task(persona=True)
        task.runtime["character_identity"] = self._identity(task)
        try:
            with self.assertRaises(ProviderError):
                await scheduler._generate(task)
        finally:
            await scheduler.close()

        self.assertEqual([call[2] for call in _Adapter.calls], [2, 2])
        self.assertEqual(self.captioner.calls, [])

    async def test_mixed_leg_without_vision_provider_uses_identity_only(self):
        """用户图 + 人设图混合、又没有视觉 provider：A 跳过、B 照常降级，视觉 0。"""

        def behaviour(config, request, key, index):
            if index == 0:
                raise self._convertible_error()
            return [ImageResult(data=b"image")]

        _Adapter.behaviour = behaviour
        runtime = _runtime(providers=(_provider(limit=3),), vision_provider_id="")
        scheduler = self._scheduler(runtime)
        task = self._task(persona=True)
        task.runtime["persona_references"] = [ImageInput(IMAGE, "image/png")]
        task.runtime["character_identity"] = self._identity(task)
        try:
            with _convertible():
                results = await scheduler._generate(task)
        finally:
            await scheduler.close()

        self.assertTrue(results)
        self.assertEqual(self.captioner.calls, [])
        text_request = _Adapter.requests[1]
        self.assertEqual(text_request.references, ())
        self.assertIn(prompting.FALLBACK_IDENTITY_HEADER.strip(), text_request.prompt)
        self.assertNotIn(prompting.FALLBACK_TEXT_HEADER.strip(), text_request.prompt)
        info = task.runtime["reference_fallback"]
        self.assertEqual(info["vision_calls"], 0)
        self.assertTrue(info["b_used"])
        self.assertEqual(info["a_reason"], "no_vision_provider")

    async def test_persona_only_rejection_degrades_with_static_identity(self):
        """只实发人设图的 B 腿：可达、零视觉调用、人设图绝不送去识图（复核 ①）。"""

        def behaviour(config, request, key, index):
            if index == 0:
                raise self._convertible_error()
            return [ImageResult(data=b"image")]

        _Adapter.behaviour = behaviour
        runtime = _runtime(providers=(_provider(),), vision_provider_id="vision")
        scheduler = self._scheduler(runtime)
        # 用户本轮 0 张图，只有人设图真的进了请求：计划里 explicit=0 / persona=1。
        task = self._task(persona=True, references=0)
        task.runtime["persona_references"] = [ImageInput(IMAGE, "image/png")]
        task.runtime["character_identity"] = self._identity(task)
        try:
            with _convertible():
                results = await scheduler._generate(task)
        finally:
            await scheduler.close()

        self.assertTrue(results)
        # 带图腿实发 1 张（人设图），纯文字腿 0 张：整组只多一次调用。
        self.assertEqual([call[2] for call in _Adapter.calls], [1, 0])
        image_request, text_request = _Adapter.requests
        self.assertEqual(len(image_request.references), 1)
        # 没有显式用户图 ⇒ 不追加关系声明（关系声明只按实发显式图数量判断）。
        self.assertNotIn(REFERENCE_RELATION_SUFFIX, image_request.prompt)
        self.assertEqual(text_request.references, ())
        self.assertIn(prompting.FALLBACK_IDENTITY_HEADER.strip(), text_request.prompt)
        self.assertNotIn(prompting.FALLBACK_TEXT_HEADER.strip(), text_request.prompt)
        # 人设图 **不** 进识图：视觉调用严格 0，A 腿如实记"没有显式用户图"。
        self.assertEqual(self.captioner.calls, [])
        info = task.runtime["reference_fallback"]
        self.assertTrue(info["attempted"])
        self.assertTrue(info["b_used"])
        self.assertEqual(info["vision_calls"], 0)
        self.assertEqual(info["a_reason"], "no_explicit_references")
        self.assertEqual(info["text_attempts"], 1)

    async def test_persona_sent_without_identity_text_does_not_degrade(self):
        """人设图发了但身份文本不可用：不猜、不降级、也不花一次文字调用。"""

        _Adapter.behaviour = lambda *_: (_ for _ in ()).throw(self._convertible_error())
        runtime = _runtime(providers=(_provider(),), vision_provider_id="vision")
        scheduler = self._scheduler(runtime)
        task = self._task(persona=True, references=0)
        task.runtime["persona_references"] = [ImageInput(IMAGE, "image/png")]
        # 故意不写 ``character_identity``：B 腿没有可用来源。
        try:
            with _convertible():
                with self.assertRaises(ProviderError):
                    await scheduler._generate(task)
        finally:
            await scheduler.close()

        self.assertEqual([call[2] for call in _Adapter.calls], [1])
        self.assertEqual(self.captioner.calls, [])
        info = task.runtime["reference_fallback"]
        self.assertEqual(info["reason"], "no_identity_text")
        self.assertFalse(info["attempted"])
        self.assertEqual(info["text_attempts"], 0)

    async def test_no_explicit_reference_does_not_degrade(self):
        """本轮根本没提交用户图（节点上限 0）：不降级、不猜。"""

        _Adapter.behaviour = lambda *_: (_ for _ in ()).throw(self._convertible_error())
        runtime = _runtime(providers=(_provider(),))
        scheduler = self._scheduler(runtime)
        # 本轮用户没带图：这次拒绝无法归因到"我们的附件"，不转文字。
        task = self._task(persona=True, references=0)
        task.runtime["character_identity"] = self._identity(task)
        try:
            with _convertible():
                with self.assertRaises(ProviderError):
                    await scheduler._generate(task)
        finally:
            await scheduler.close()

        self.assertEqual([call[2] for call in _Adapter.calls], [0])
        self.assertEqual(self.captioner.calls, [])
        info = task.runtime["reference_fallback"]
        self.assertEqual(info["reason"], "no_explicit_references")
        self.assertFalse(info["attempted"])
        self.assertEqual(info["nodes"][-1]["outcome"], "skipped")
        self.assertEqual(info["nodes"][-1]["kind"], "image_unsupported")

    async def test_missing_image_bytes_never_calls_the_captioner(self):
        """用户图缺字节：没有可用证据，不读、不猜、不发视觉请求。"""

        runtime = _runtime(providers=(_provider(),))
        scheduler = self._scheduler(runtime)
        task = self._task()
        task.runtime["character_identity"] = self._identity(task)
        attempt = _provider()
        hollow = GenerationRequest(
            "原文画面", references=[ImageInput(b"", "image/png")]
        )
        verdict = RejectionVerdict(kind="image_invalid", convertible=True, evidence="empty")
        try:
            outcome = await scheduler._text_stage(
                task,
                runtime,
                attempt,
                hollow,
                verdict,
                status=400,
                deadline=time.monotonic() + 120,
                text_quota=1,
                explicit_count=1,
            )
        finally:
            await scheduler.close()

        self.assertIsNone(outcome.results)
        self.assertIsNone(outcome.error)
        self.assertEqual(self.captioner.calls, [])
        info = task.runtime["reference_fallback"]
        self.assertEqual(info["reason"], "no_image_bytes")
        self.assertEqual(info["vision_calls"], 0)
        self.assertFalse(info["attempted"])

    async def test_identity_for_another_persona_is_not_used(self):
        """错 Persona 的身份文本不参与降级（B 恒空 ⇒ A 也不可用 ⇒ 不降级）。"""

        runtime = _runtime(providers=(_provider(),), vision_provider_id="")
        scheduler = self._scheduler(runtime)
        task = self._task(persona=True)
        other = self._task(persona=True)
        other.persona_id = "p2"
        task.runtime["character_identity"] = self._identity(other)
        attempt = _provider()
        verdict = RejectionVerdict(kind="image_unsupported", convertible=True, evidence="x")
        try:
            outcome = await scheduler._text_stage(
                task,
                runtime,
                attempt,
                task.request,
                verdict,
                status=400,
                deadline=time.monotonic() + 120,
                text_quota=1,
                explicit_count=2,
            )
        finally:
            await scheduler.close()

        self.assertIsNone(outcome.results)
        self.assertEqual(self.captioner.calls, [])
        self.assertEqual(task.runtime["reference_fallback"]["reason"], "no_vision_provider")

    async def test_stale_or_missing_identity_is_not_guessed(self):
        """身份文本过期（Persona 提示改过）或缺失：不猜、不重新识图、不降级。"""

        for mutate in ("stale", "missing"):
            with self.subTest(mutate=mutate):
                runtime = _runtime(providers=(_provider(),), vision_provider_id="")
                scheduler = self._scheduler(runtime)
                task = self._task(persona=True)
                if mutate == "stale":
                    task.runtime["character_identity"] = self._identity(task)
                    task.persona_prompt = IDENTITY_TEXT + "（改过的设定）"
                attempt = _provider()
                verdict = RejectionVerdict(
                    kind="image_unsupported", convertible=True, evidence="x"
                )
                try:
                    outcome = await scheduler._text_stage(
                        task,
                        runtime,
                        attempt,
                        task.request,
                        verdict,
                        status=400,
                        deadline=time.monotonic() + 120,
                        text_quota=1,
                        explicit_count=2,
                    )
                finally:
                    await scheduler.close()
                self.assertIsNone(outcome.results)
                self.assertEqual(self.captioner.calls, [])
                info = task.runtime["reference_fallback"]
                self.assertEqual(info["reason"], "no_vision_provider")
                self.assertEqual(info["vision_calls"], 0)

    async def test_zero_quota_disables_the_whole_stage(self):
        """N=0：连视觉/文字都不启动（零费用、零台账）。"""

        _Adapter.behaviour = lambda *_: (_ for _ in ()).throw(self._convertible_error())
        runtime = _runtime(
            providers=(_provider(models=("m1", "m2")),),
            reference_fallback=ReferenceFallbackConfig(enable=True, max_retries_per_node=0),
        )
        scheduler = self._scheduler(runtime)
        task = self._task(persona=True)
        task.runtime["character_identity"] = self._identity(task)
        try:
            with _convertible():
                with self.assertRaises(ProviderError):
                    await scheduler._generate(task)
        finally:
            await scheduler.close()

        self.assertEqual([call[2] for call in _Adapter.calls], [2, 2])
        self.assertEqual(self.captioner.calls, [])
        self.assertNotIn("reference_fallback", task.runtime)

    async def test_caption_reused_across_nodes(self):
        """同一批用户图在换节点后复用识图结果：视觉调用不重复花钱。"""

        def behaviour(config, request, key, index):
            if request.references:
                raise self._convertible_error()
            if config.id == "node_a":
                # 不可重试的文字失败：结束本节点，下一个节点继续带图尝试。
                raise ProviderError("text rejected", status=400)
            return [ImageResult(data=b"image")]

        _Adapter.behaviour = behaviour
        runtime = _runtime(providers=(_provider("node_a"), _provider("node_b")))
        scheduler = self._scheduler(runtime)
        task = self._task(persona=True)
        task.runtime["character_identity"] = self._identity(task)
        try:
            with _convertible():
                results = await scheduler._generate(task)
        finally:
            await scheduler.close()

        self.assertTrue(results)
        self.assertEqual(
            _Adapter.calls,
            [("node_a", "model", 2), ("node_a", "model", 0),
             ("node_b", "model", 2), ("node_b", "model", 0)],
        )
        self.assertEqual(len(self.captioner.calls), 1)
        info = task.runtime["reference_fallback"]
        self.assertEqual(info["vision_calls"], 1)
        self.assertEqual(info["caption_reused"], 1)
        self.assertEqual(info["text_attempts"], 2)

    async def test_short_stage_allows_vision_but_no_text(self):
        """阶段只剩 10s：识图照发（它是这段里唯一能产出证据的调用），文字不发。"""

        _Adapter.behaviour = lambda *_: (_ for _ in ()).throw(self._convertible_error())
        runtime = _runtime(providers=(_provider(),))
        scheduler = self._scheduler(runtime)
        task = self._task(persona=True)
        task.runtime["character_identity"] = self._identity(task)
        try:
            with _convertible():
                with self.assertRaises(ProviderError):
                    await scheduler._generate(task, remaining=10)
        finally:
            await scheduler.close()

        self.assertEqual([call[2] for call in _Adapter.calls], [2])
        self.assertEqual(len(self.captioner.calls), 1)
        self.assertLessEqual(self.captioner.calls[0]["timeout"], 10.0)
        info = task.runtime["reference_fallback"]
        self.assertEqual(info["reason"], "budget")
        self.assertEqual(info["text_attempts"], 0)

    async def test_vision_budget_is_clamped_to_the_remaining_clock(self):
        """配置给了 40s 识图预算但只剩 45s：真正发出的预算被夹到余量内（≤30s）。"""

        def behaviour(config, request, key, index):
            if index == 0:
                raise self._convertible_error()
            return [ImageResult(data=b"image")]

        _Adapter.behaviour = behaviour
        runtime = _runtime(
            providers=(_provider(),),
            reference_fallback=ReferenceFallbackConfig(
                enable=True, max_retries_per_node=1, timeout_seconds=40
            ),
        )
        scheduler = self._scheduler(runtime)
        task = self._task(persona=True)
        task.runtime["character_identity"] = self._identity(task)
        try:
            with _convertible():
                results = await scheduler._generate(task, remaining=45)
        finally:
            await scheduler.close()

        self.assertTrue(results)
        # A 腿照跑，但预算不许超过"剩余 45s − 15s 守卫"。
        self.assertEqual(len(self.captioner.calls), 1)
        self.assertLessEqual(self.captioner.calls[0]["timeout"], 30.0)
        self.assertGreater(self.captioner.calls[0]["timeout"], 0.0)
        self.assertNotEqual(task.runtime["reference_fallback"].get("a_reason"), "budget")

    async def test_cancelled_task_propagates_from_the_text_stage(self):
        """取消必须立刻传播，不吞成普通失败。"""

        _Adapter.behaviour = lambda *_: (_ for _ in ()).throw(self._convertible_error())
        runtime = _runtime(providers=(_provider(),))
        scheduler = self._scheduler(runtime)
        task = self._task(persona=True)
        task.runtime["character_identity"] = self._identity(task)
        task.state = TaskState.CANCELLED
        try:
            with _convertible():
                with self.assertRaises(asyncio.CancelledError):
                    await scheduler._generate(task)
        finally:
            await scheduler.close()

        self.assertEqual(self.captioner.calls, [])

    async def test_notice_follows_notify_user_and_reason(self):
        """告知文案按可归因原因取；关掉 notify_user 就一个字都不发。"""

        def behaviour(config, request, key, index):
            if index == 0:
                raise self._convertible_error()
            return [ImageResult(data=b"image")]

        _Adapter.behaviour = behaviour
        runtime = _runtime(
            providers=(_provider(),),
            reference_fallback=ReferenceFallbackConfig(
                enable=True, max_retries_per_node=1, notify_user=False
            ),
        )
        scheduler = self._scheduler(runtime)
        task = self._task(persona=True)
        task.runtime["character_identity"] = self._identity(task)
        try:
            with _convertible("image_invalid"):
                await scheduler._generate(task)
        finally:
            await scheduler.close()

        info = task.runtime["reference_fallback"]
        self.assertEqual(info["notice"], "")
        self.assertIsNotNone(task.runtime["succeeded_reference_plan_seq"])


class CaptionRetirementTests(unittest.IsolatedAsyncioTestCase):
    """验收 3：退役 ChatMemory 后，配文两时点都不再带任何对话记忆上下文。"""

    def setUp(self):
        from imago_fusion.main import ImagoFusion

        self.llm = _StubLLM()
        self.plugin = _PluginStub(ImagoFusion, {"task_config": {"llm_retry": 1}}, self.llm)
        self.task = DrawTask(
            "task-0009",
            "umo",
            GenerationRequest("原文画面"),
            persona_id="p1",
            persona_prompt=IDENTITY_TEXT,
        )
        self.task.created_at = time.monotonic()

    async def test_pregen_caption_sends_no_memory_contexts(self):
        await self.plugin._pregen_caption(self.task)
        self.assertEqual(len(self.llm.calls), 1)
        kwargs = self.llm.calls[0]
        self.assertNotIn("contexts", kwargs)
        self.assertIn(IDENTITY_TEXT, kwargs["system_prompt"])
        self.assertNotIn("<cm_", kwargs["system_prompt"])

    async def test_build_caption_sends_no_memory_contexts(self):
        caption = await self.plugin._build_caption(self.task, True, 1)
        self.assertEqual(caption, "配文文本")
        kwargs = self.llm.calls[0]
        self.assertNotIn("contexts", kwargs)
        self.assertIn(IDENTITY_TEXT, kwargs["system_prompt"])

    async def test_caption_system_text_has_no_memory_metadata(self):
        system_prompt, prompt = await self.plugin._caption_messages(self.task)
        self.assertEqual(prompt.count("原文画面"), 1)
        self.assertIn(IDENTITY_TEXT, system_prompt)
        self.assertNotIn("cm_", system_prompt)


class _StubLLM:
    def __init__(self):
        self.calls = []

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return types.SimpleNamespace(completion_text="配文文本")


class _StubContext:
    def __init__(self, llm):
        self.llm_generate = llm
        self.persona_manager = None

    async def get_current_chat_provider_id(self, umo):  # noqa: ARG002 - 宿主签名
        return "chat-provider"


class _PluginStub:
    """只装配文/A 腿相关方法的插件替身（不构造 Star，不连宿主）。"""

    _caption_messages = None
    _caption_provider_id = None
    _session_persona_prompt = None
    _pregen_caption = None
    _build_caption = None
    _fallback_caption = None
    _log_prefix = None
    _debug = None
    _FALLBACK_GUARD_SECONDS = 15.0

    def __init__(self, plugin_class, raw_config, llm):
        self.raw_config = raw_config
        self.context = _StubContext(llm)
        # 绑定真方法（未绑定函数挂在实例上，调用时不会多传 self）。
        self._caption_messages = plugin_class._caption_messages.__get__(self)
        self._caption_provider_id = plugin_class._caption_provider_id.__get__(self)
        self._session_persona_prompt = plugin_class._session_persona_prompt.__get__(self)
        self._pregen_caption = plugin_class._pregen_caption.__get__(self)
        self._build_caption = plugin_class._build_caption.__get__(self)
        self._fallback_caption = plugin_class._fallback_caption.__get__(self)
        self._log_prefix = plugin_class._log_prefix.__get__(self)
        self._debug = plugin_class._debug.__get__(self)
        # 静态方法：直接当普通函数用（instance 属性不参与描述符绑定）。
        self._remaining_seconds = plugin_class._remaining_seconds
        self._data_url = plugin_class._data_url


class CaptionPromptTests(unittest.IsolatedAsyncioTestCase):
    """A 腿用的是专用提示 + 不可覆盖的安全规约，与副脑提示互不影响。"""

    def setUp(self):
        from imago_fusion.main import ImagoFusion

        self.llm = _StubLLM()
        self.plugin = _PluginStub(ImagoFusion, {}, self.llm)
        self.task = DrawTask("task-0011", "umo", GenerationRequest("原文画面"))
        self.task.created_at = time.monotonic()

    def test_custom_caption_prompt_cannot_drop_the_safety_clause(self):
        custom = "你是一个专门描述动漫插画的助手。"
        text = prompting.fallback_caption_system(custom)
        self.assertTrue(text.startswith(custom))
        self.assertIn(prompting.FALLBACK_CAPTION_SAFETY_CLAUSE, text)
        # 已经带规约的文本不再重复追加。
        self.assertEqual(text, prompting.fallback_caption_system(text))
        # 空白 ⇒ 专用默认，而不是空提示。
        self.assertEqual(prompting.fallback_caption_system("  "), prompting.fallback_caption_system(""))
        self.assertIn(prompting.FALLBACK_CAPTION_SAFETY_CLAUSE, prompting.fallback_caption_system(""))

    async def test_fallback_caption_uses_the_configured_prompt_and_data_urls(self):
        config = _runtime(
            reference_fallback=ReferenceFallbackConfig(
                enable=True,
                max_retries_per_node=1,
                caption_prompt="只描述人物服装与发色。",
                caption_max_chars=120,
                timeout_seconds=17,
            )
        )
        caption = await self.plugin._fallback_caption(
            self.task,
            config,
            "描述焦点",
            [ImageInput(IMAGE, "image/png")],
            timeout=config.reference_fallback.timeout_seconds,
            max_chars=config.reference_fallback.caption_max_chars,
        )
        self.assertEqual(caption, "配文文本")
        kwargs = self.llm.calls[0]
        self.assertTrue(kwargs["system_prompt"].startswith("只描述人物服装与发色。"))
        self.assertIn(prompting.FALLBACK_CAPTION_SAFETY_CLAUSE, kwargs["system_prompt"])
        self.assertTrue(kwargs["image_urls"][0].startswith("data:image/png;base64,"))
        self.assertEqual(kwargs["request_max_retries"], 0)

    def test_optimizer_prompt_does_not_drive_the_vision_leg(self):
        """改副脑提示不改变 A：A 只吃 ``reference_fallback.caption_prompt``。"""

        custom = "副脑提示：把用户的话改写成画面。"
        config = _runtime(
            optimizer_prompt=custom,
            reference_fallback=ReferenceFallbackConfig(
                enable=True, max_retries_per_node=1, caption_prompt=""
            ),
        )
        text = prompting.fallback_caption_system(config.reference_fallback.caption_prompt)
        self.assertNotIn(custom, text)
        self.assertIn(prompting.FALLBACK_CAPTION_SAFETY_CLAUSE, text)


class RetirementTests(unittest.TestCase):
    """退役面与像素守卫的源码级守门（行为面由上面的用例覆盖）。"""

    def test_pre_vision_helper_and_injected_caption_are_gone(self):
        source = _source("main.py")
        for marker in (
            "_describe_references",
            "REFERENCE_CAPTION_SYSTEM",
            "auto_caption_injected",
            "_caption_contexts",
            "cm_contexts",
            "contexts=",
            "llm_caption_cm_context",
        ):
            self.assertNotIn(marker, source)
        # 替代物必须在位。
        self.assertIn("rules.fallback_messages(", source)
        self.assertIn("fallback_caption_system(", _source("core/prompt_rules.py"))
        self.assertIn("character_identity(", source)

    def test_chat_memory_integration_is_removed(self):
        self.assertFalse((PACKAGE_ROOT / "integrations" / "chat_memory_context.py").exists())
        for relative in ("main.py", "services/scheduler.py"):
            self.assertNotIn("chat_memory", _source(relative))
        self.assertNotIn("build_takeover_contexts", _source("main.py"))

    def test_scheduler_constants_alias_the_single_prompting_source(self):
        self.assertEqual(
            scheduler_module.FALLBACK_CAPTION_SYSTEM, DEFAULT_FALLBACK_CAPTION_PROMPT
        )
        self.assertEqual(scheduler_module.FALLBACK_TEXT_HEADER, prompting.FALLBACK_TEXT_HEADER)
        self.assertEqual(
            scheduler_module.FALLBACK_IDENTITY_HEADER, prompting.FALLBACK_IDENTITY_HEADER
        )

    def test_compress_pixel_guard_has_one_source_and_a_fixed_value(self):
        self.assertEqual(COMPRESS_MAX_PIXELS, 16_777_216)
        self.assertEqual(models_module.COMPRESS_MAX_PIXELS, 16_777_216)
        source = _source("core/compress.py")
        self.assertIn("COMPRESS_MAX_PIXELS", source)
        # 不再从配置读像素旋钮（两页/API 无此字段）。
        self.assertNotIn("config.max_pixels", source)
        package = "\n".join(
            path.read_text(encoding="utf-8")
            for path in PACKAGE_ROOT.rglob("*.py")
            if "test" not in path.relative_to(PACKAGE_ROOT).parts
        )
        self.assertEqual(package.count("COMPRESS_MAX_PIXELS ="), 1)
        # 语义：超限只是"不解码压缩、原字节直发"，不是供应商拒传阈值。
        self.assertIn(reference_compress.SKIP_TOO_MANY_PIXELS, source)


class _FakeClock:
    """可控的单调时钟：只替换 ``scheduler.time.monotonic``，不动 asyncio 的循环时钟。"""

    def __init__(self, start: float) -> None:
        self.value = float(start)

    def monotonic(self) -> float:
        return self.value


class StageClockTests(_SchedulerCase):
    """复核 ②：节点内降级只建一个截止，视觉与文字共享；任务超时仍单独判定。"""

    async def test_vision_time_is_deducted_from_the_shared_stage_clock(self):
        """识图吃掉阶段预算后不再重置：文字腿按剩余量判定，不发必然被打断的调用。"""

        clock = _FakeClock(time.monotonic())

        class SlowCaptioner(_Captioner):
            async def __call__(self, task, config, prompt_text, images, *, timeout, max_chars):
                # 模拟一次慢识图：吃掉 38s 阶段预算（阶段总长 40s）。
                clock.value += 38.0
                return await super().__call__(
                    task, config, prompt_text, images, timeout=timeout, max_chars=max_chars
                )

        _Adapter.behaviour = lambda *_: (_ for _ in ()).throw(self._convertible_error())
        runtime = _runtime(
            providers=(_provider(),),
            reference_fallback=ReferenceFallbackConfig(
                enable=True, max_retries_per_node=1, timeout_seconds=40
            ),
        )
        captioner = SlowCaptioner()
        scheduler = self._scheduler(runtime, captioner)
        task = self._task()
        task.runtime["character_identity"] = self._identity(task)
        try:
            with mock.patch.object(scheduler_module.time, "monotonic", clock.monotonic):
                with _convertible():
                    with self.assertRaises(ProviderError):
                        await scheduler._generate(task)
        finally:
            await scheduler.close()

        # 只有带图腿真正发出；文字腿在预检处被挡下（不花额度）。
        self.assertEqual([call[2] for call in _Adapter.calls], [2])
        self.assertEqual(len(captioner.calls), 1)
        # 识图预算 = 阶段余量 − 15s 发起守卫，而不是整段 40s（也不重置）。
        self.assertLessEqual(captioner.calls[0]["timeout"], 40 - 15)
        info = task.runtime["reference_fallback"]
        self.assertEqual(info["reason"], "budget")
        self.assertEqual(info["vision_calls"], 1)
        self.assertEqual(info["text_attempts"], 0)

    async def test_text_attempt_is_bounded_by_stage_remaining_not_node_timeout(self):
        """文字腿不重置阶段预算；在阶段定时器到期前的内部超时不冒充阶段到期。"""

        clock = _FakeClock(time.monotonic())

        def behaviour(config, request, key, index):
            if index == 0:
                clock.value += 10.0  # 带图腿花掉 10s
                raise self._convertible_error()
            # 纯文字腿：经过 25s 即抛普通异常，40s 的阶段定时器没有到期。
            clock.value += 25.0
            raise TimeoutError("stage budget hit")

        _Adapter.behaviour = behaviour
        runtime = _runtime(
            providers=(_provider(),),
            generation_timeout=120,
            reference_fallback=ReferenceFallbackConfig(
                enable=True, max_retries_per_node=2, timeout_seconds=40
            ),
        )
        scheduler = self._scheduler(runtime)
        task = self._task()
        task.runtime["character_identity"] = self._identity(task)
        try:
            with mock.patch.object(scheduler_module.time, "monotonic", clock.monotonic):
                with _convertible():
                    with self.assertRaises(ProviderTimeout):
                        await scheduler._generate(task)
        finally:
            await scheduler.close()

        self.assertEqual([call[2] for call in _Adapter.calls], [2, 0])
        self.assertEqual(task.runtime["timeouts"][-1]["timeout_kind"], "unknown")
        self.assertIsNone(task.runtime["timeouts"][-1]["timeout"])
        # 配额 2 但**只有一次**文字调用：第一次吃掉 25s 后阶段只剩 15s（= 发起守卫），
        # 第二次不再重新获得整段 40s —— 时钟不逐次重置。
        info = task.runtime["reference_fallback"]
        self.assertEqual(info["text_attempts"], 1)
        self.assertEqual(info["reason"], "budget")

    async def test_task_deadline_still_wins_over_the_stage_clock(self):
        """任务总预算到期时仍是任务级超时：阶段时钟不得把它下调成节点超时。"""

        clock = _FakeClock(time.monotonic())

        def behaviour(config, request, key, index):
            if index == 0:
                raise self._convertible_error()
            clock.value += 40.0  # 越过任务 deadline（36s）
            raise TimeoutError("task budget hit")

        _Adapter.behaviour = behaviour
        runtime = _runtime(
            providers=(_provider(),),
            generation_timeout=36,
            # 0 = 继承节点超时（180s）：阶段时钟只能取任务剩余 36s。
            reference_fallback=ReferenceFallbackConfig(
                enable=True, max_retries_per_node=1, timeout_seconds=0
            ),
        )
        scheduler = self._scheduler(runtime)
        task = self._task()
        task.runtime["character_identity"] = self._identity(task)
        try:
            with mock.patch.object(scheduler_module.time, "monotonic", clock.monotonic):
                with _convertible():
                    with self.assertRaises(TimeoutError) as ctx:
                        await scheduler._generate(task)
        finally:
            await scheduler.close()

        self.assertNotIsInstance(ctx.exception, ProviderTimeout)
        self.assertEqual([call[2] for call in _Adapter.calls], [2, 0])


if __name__ == "__main__":
    unittest.main()


class _SequencedCaptioner(_Captioner):
    """按调用次序返回不同文本的假识图（用于证明换图集不会套用旧描述）。"""

    def __init__(self, texts):
        super().__init__()
        self.texts = list(texts)

    async def __call__(self, task, config, prompt_text, images, *, timeout, max_chars):
        self.text = self.texts[min(len(self.calls), len(self.texts) - 1)]
        return await super().__call__(task, config, prompt_text, images, timeout=timeout, max_chars=max_chars)


class CaptionCacheCostTests(_SchedulerCase):
    """任务级识图名额：只按本腿实发图集复用；成功才可复用，失败也占名额，换组不再识图。"""

    @staticmethod
    def _partial_upstream(config, request, key, index):
        """带图腿被拒（可归因附件），本轮第一次纯文字腿 503，其余成功。"""

        if request.references:
            raise ProviderError("image input not supported", status=400)
        if index == 1:
            raise ProviderError("upstream 503", status=503)
        return [ImageResult(data=b"image")]

    async def test_same_subset_on_next_node_reuses_the_caption_without_a_new_vision_call(self):
        _Adapter.behaviour = self._partial_upstream
        runtime = _runtime(
            providers=(_provider("node_a", limit=3, models=("m1",)), _provider("node_b", limit=3, models=("m2",))),
            reference_fallback=ReferenceFallbackConfig(enable=True, max_retries_per_node=1),
        )
        scheduler = self._scheduler(runtime)
        task = self._task()
        try:
            with _convertible():
                results = await scheduler._generate(task)
        finally:
            await scheduler.close()

        self.assertTrue(results)
        # 两个节点各带一次同样的 2 张用户图 + 各一次纯文字腿；第二次识图被缓存复用。
        self.assertEqual([call[2] for call in _Adapter.calls], [2, 0, 2, 0])
        self.assertEqual(len(self.captioner.calls), 1)
        info = task.runtime["reference_fallback"]
        self.assertEqual(info["vision_calls"], 1)
        self.assertEqual(info["caption_reused"], 1)
        # 第二条文字腿里用的是同一段描述，不是空/别的内容。
        self.assertIn(CAPTION_TEXT, _Adapter.requests[-1].prompt)

    async def test_changed_subset_never_reuses_the_previous_caption(self):
        # 任务级识图名额只有一次：下一节点的实发子集变了（本例 2 张 → 1 张）也不再
        # 识图。第二组既没有本组有效 A，也没有"人设图真的实发"的 B ⇒ 本节点零文字
        # 生成（F1：不因试过识图裸画），只能照常带图重试；因此第一组的旧说明没有
        # 任何机会被搬到新的一组图上。
        runtime = _runtime(
            providers=(_provider("node_a", limit=3, models=("m1",)), _provider("node_b", limit=3, models=("m2",))),
            reference_fallback=ReferenceFallbackConfig(enable=True, max_retries_per_node=1),
        )
        captioner = _SequencedCaptioner(["第一集描述", "第二集描述"])
        scheduler = self._scheduler(runtime, captioner)
        task = self._task()

        def behaviour(config, request, key, index):
            if request.references:
                if index == 0:
                    task.runtime["send_references"] = [task.request.references[0]]
                raise ProviderError("image input not supported", status=400)
            if index == 1:
                raise ProviderError("upstream 503", status=503)
            return [ImageResult(data=b"image")]

        _Adapter.behaviour = behaviour
        try:
            with _convertible():
                with self.assertRaises(ProviderError):
                    await scheduler._generate(task)
        finally:
            await scheduler.close()

        # node1 带图(2) → 有效 A 后的纯文字(0) 被 503 拒；node2 只带图(1)，零文字。
        self.assertEqual([call[2] for call in _Adapter.calls], [2, 0, 1])
        self.assertEqual(len(captioner.calls), 1)
        info = task.runtime["reference_fallback"]
        self.assertEqual(info["vision_calls"], 1)
        self.assertEqual(info["a_reason"], "vision_exhausted")
        self.assertNotIn("caption_reused", info)
        # 缓存里只会有**第一组**那次成功识图的结果；它没有被第二组复用。
        self.assertEqual(info["caption_cache"]["text"], "第一集描述")
        # 第二组图从未收到文字腿 ⇒ 旧的"第一集描述"不可能被套过去。
        self.assertFalse([call for call in _Adapter.calls if call[0] == "node_b" and call[2] == 0])
        # 两个节点的处置都能解释：第一个的文字腿被 503 拒到名额用完（exhausted），
        # 第二个连文字腿都没有（vision_exhausted：本任务的名额已在上一节点用掉）。
        self.assertEqual(
            [node["outcome"] for node in info["nodes"]], ["exhausted", "vision_exhausted"],
        )
        self.assertEqual(
            [node["text_attempts"] for node in info["nodes"]], [1, 0],
        )

    async def test_failed_vision_is_recorded_as_called_and_never_cached(self):
        # 识图真的发起过（失败也占名额），但失败**没有**产出任何可用说明：本组既无
        # 有效 A 也无 B ⇒ 两个节点都零文字生成，只各自照常带图重试（F1）。失败既不
        # 缓存、也不会让"试过识图"变成裸画的理由。
        _Adapter.behaviour = self._partial_upstream
        runtime = _runtime(
            providers=(_provider("node_a", limit=3, models=("m1",)), _provider("node_b", limit=3, models=("m2",))),
            reference_fallback=ReferenceFallbackConfig(enable=True, max_retries_per_node=1),
        )
        captioner = _Captioner(error=RuntimeError("vision boom"))
        scheduler = self._scheduler(runtime, captioner)
        task = self._task()
        try:
            with _convertible():
                with self.assertRaises(ProviderError):
                    await scheduler._generate(task)
        finally:
            await scheduler.close()

        # 两个节点各一次带图请求，全程没有纯文字腿。
        self.assertEqual([call[2] for call in _Adapter.calls], [2, 2])
        self.assertEqual(len(captioner.calls), 1)
        info = task.runtime["reference_fallback"]
        self.assertEqual(info["vision_calls"], 1)
        self.assertEqual(info.get("text_attempts", 0), 0)
        self.assertNotIn("caption_cache", info)
        self.assertNotIn("caption_reused", info)
        # 两个节点的处置都能解释：第一个"试过但失败"，第二个"名额已用完"。
        self.assertEqual(
            [node["outcome"] for node in info["nodes"]],
            ["vision_failed", "vision_exhausted"],
        )

    async def test_missing_image_bytes_is_a_zero_call_not_a_failed_call(self):
        # 引用存在但没有字节（只有 URL）：这是"输入不可用"，不是"已调用失败"。
        _Adapter.behaviour = lambda config, request, key, index: [ImageResult(data=b"image")]
        runtime = _runtime(providers=(_provider(limit=3),))
        scheduler = self._scheduler(runtime)
        task = DrawTask(
            "task-0008",
            "umo",
            GenerationRequest(
                "原文画面",
                references=[ImageInput(b"", "image/png")],
            ),
        )
        task.runtime["original_user_prompt"] = "原文画面"
        try:
            with _convertible():
                results = await scheduler._generate(task)
        finally:
            await scheduler.close()

        self.assertTrue(results)
        self.assertEqual(self.captioner.calls, [])
        info = task.runtime.get("reference_fallback", {})
        self.assertEqual(int(info.get("vision_calls", 0) or 0), 0)
        self.assertNotIn("caption_cache", info)
