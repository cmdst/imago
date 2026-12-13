from __future__ import annotations

import pytest

from imago_fusion.core import prompting
from imago_fusion.core.errors import ConfigurationError, ProviderError
from imago_fusion.core.models import (
    DrawTask,
    GenerationRequest,
    ImageInput,
    ImageResult,
    ProviderConfig,
    ReferenceFallbackConfig,
    RuntimeConfig,
)
from imago_fusion.services import scheduler as scheduler_module
from imago_fusion.services.scheduler import TaskScheduler


def _image(label):
    return ImageInput(label.encode(), "image/png", label + ".png")


def _provider(node="primary", limit=4):
    return ProviderConfig(
        node, "custom_endpoint", "https://example.invalid/v1", ("API_KEY_TEST",),
        model="model", reference_image_limit=limit,
    )


def _collage(*, explicit=1):
    original = "在码头并排站"
    task = DrawTask(
        "collage-wire", "demo", GenerationRequest(
            f"{original} 已改写的旧上下文", references=[_image(f"user{i}") for i in range(explicit)],
        ),
    )
    task.runtime.update(
        original_user_prompt=original,
        persona_reference_groups=[("主角", 3), ("空库", 0), ("客串甲", 2), ("客串乙", 1)],
        persona_references=[_image(name) for name in ("a1", "a2", "a3", "b1", "b2", "c1")],
        collage_identities=(("主角", "银发与蓝瞳"), ("空库", "绿围巾"), ("客串甲", "橙帽"), ("无关资料", "全局图库特征")),
    )
    return task


def test_round_robin_respects_empty_groups_and_rebuilds_actual_mapping_per_node(monkeypatch):
    monkeypatch.setattr(scheduler_module.random, "sample", lambda items, count: list(items[:count]))
    task = _collage()
    raw = task.request.prompt
    task.runtime["send_references"] = [_image("compressed-user")]
    task.runtime["send_persona_references"] = [
        _image(f"compressed-{img.filename.removesuffix('.png')}") for img in task.runtime["persona_references"]
    ]
    cfg = RuntimeConfig(providers=(), inject_reference_note=True)
    plan = TaskScheduler._plan_attempt_request(task, _provider(limit=5), cfg)
    assert [img.data for img in plan.request.references] == [
        b"compressed-user", b"compressed-a1", b"compressed-a2", b"compressed-b1", b"compressed-c1",
    ]
    assert plan.persona_groups == (("主角", 2), ("空库", 0), ("客串甲", 1), ("客串乙", 1))
    assert (plan.explicit_count, plan.persona_count, plan.persona_pool) == (1, 4, 6)
    assert 'Image(s) 2–3 (2): identity references only for "主角"' in plan.request.prompt
    assert 'Image(s) 4 (1): identity references only for "客串甲"' in plan.request.prompt
    assert 'Image(s) 5 (1): identity references only for "客串乙"' in plan.request.prompt
    assert "空库" not in plan.request.prompt

    narrow = TaskScheduler._plan_attempt_request(task, _provider("backup", limit=2), cfg)
    assert narrow.persona_groups == (("主角", 1), ("空库", 0), ("客串甲", 0), ("客串乙", 0))
    assert 'Image(s) 2 (1): identity references only for "主角"' in narrow.request.prompt
    assert "客串甲" not in narrow.request.prompt
    assert task.request.prompt == raw
    assert "persona_groups" not in narrow.as_record(node="backup", model="model")


def test_all_routes_trim_explicit_to_a_finite_node_limit():
    task = _collage(explicit=3)
    provider = _provider(limit=2)
    cfg = RuntimeConfig(providers=(), inject_reference_note=True)
    plan = TaskScheduler._plan_attempt_request(task, provider, cfg)
    assert [img.data for img in plan.request.references] == [b"user0", b"user1"]
    assert plan.persona_count == 0
    assert prompting.COLLAGE_REFERENCE_MARKER not in plan.request.prompt
    assert prompting.REFERENCE_RELATION_SUFFIX in plan.request.prompt
    assert len(task.request.references) == 3

    del task.runtime["persona_reference_groups"]
    single = TaskScheduler._plan_attempt_request(task, provider, cfg)
    assert [img.data for img in single.request.references] == [b"user0", b"user1"]
    assert len(task.request.references) == 3


def test_unlimited_no_explicit_gets_group_note_only_when_enabled():
    task = _collage(explicit=0)
    on = RuntimeConfig(providers=(), inject_reference_note=True)
    off = RuntimeConfig(providers=(), inject_reference_note=False)
    plan = TaskScheduler._plan_attempt_request(task, _provider(limit=0), on)
    assert plan.request.references == task.runtime["persona_references"]
    assert 'Image(s) 1–3 (3): identity references only for "主角"' in plan.request.prompt
    assert "user-provided references." in plan.request.prompt  # generic priority clause only
    assert "First" not in plan.request.prompt
    assert TaskScheduler._plan_attempt_request(task, _provider(limit=0), off).request.prompt == task.request.prompt


def test_mismatched_flattened_pool_is_never_silently_labeled_as_another_character():
    task = _collage()
    task.runtime["send_persona_references"] = [_image("too-short")]
    cfg = RuntimeConfig(providers=())
    with pytest.raises(ConfigurationError, match="分组张数"):
        TaskScheduler._plan_attempt_request(task, _provider(), cfg)


def test_collage_optimizer_and_final_prompt_retain_every_summary_field():
    text = "金发" * 620 + "；右耳有银色耳饰"
    cast = (("主角", text), ("客串", "绿瞳"), ("只有图的角色", ""))
    scene = "在桥上交谈"
    for prompt in (prompting.compose_collage_prompt(cast, scene), prompting.collage_optimizer_input(cast, scene)):
        assert text in prompt
        assert '"客串": 绿瞳' in prompt
        assert '"只有图的角色":' in prompt
        assert scene in prompt
    assert "保留每位角色的可见名" in prompting.collage_optimizer_system("", "illustration")
    assert prompting.DEFAULT_CAMERA_SUFFIX in prompting.compose_collage_prompt(cast, scene, fallback_suffix=True)
    bounded = prompting.compose_collage_prompt(cast, scene, summary_max_chars=5)
    assert '"主角": 金发金发…\n- "客串": 绿瞳\n- "只有图的角色":' in bounded
    assert "Current scene: " + scene in bounded
    assert prompting.clip_prompt_text("甲乙", 1) == "…"
    assert prompting.clip_prompt_text("甲乙", 2) == "甲乙"


def test_caption_media_switch_preserves_old_and_failure_texts():
    old = prompting.caption_system_text("旧角色", True)
    assert old == prompting.caption_system_text("旧角色", True, "")
    assert "动图" not in old
    assert "本次有动图" in prompting.caption_system_text("旧角色", True, "animated")
    assert "本次发送的是静态图片" in prompting.caption_system_text("旧角色", True, "still")
    assert "无法确认结果是否会动" in prompting.caption_system_text("旧角色", True, "unknown")
    assert prompting.caption_system_text("", False, "animated") == prompting.caption_system_text("", False)


def test_collage_fallback_uses_only_this_wire_explicit_and_verified_sent_identity(monkeypatch):
    import asyncio

    requests = []
    caption_calls = []

    class Adapter:
        def __init__(self, cfg):
            self.cfg = cfg

        async def generate(self, session, request, key):
            requests.append(request)
            if request.references:
                raise ProviderError("image input not supported", status=400, code="image_unsupported")
            return [ImageResult(data=b"generated")]

    async def captioner(task, config, focus, images, **kwargs):
        caption_calls.append((focus, [img.data for img in images]))
        return "显式图的构图说明"

    monkeypatch.setitem(scheduler_module.ADAPTERS, "custom_endpoint", Adapter)
    task = _collage(explicit=2)
    cfg = RuntimeConfig(
        providers=(_provider(limit=3),), vision_provider_id="vision",
        reference_fallback=ReferenceFallbackConfig(enable=True, max_retries_per_node=1),
    )
    sched = TaskScheduler(lambda: cfg, None, lambda *_: None, lambda *_: None, captioner=captioner)
    assert asyncio.run(sched._generate(task, remaining=60))
    assert len(requests) == 2
    assert len(caption_calls) == 1
    focus, images = caption_calls[0]
    assert images == [b"user0", b"user1"]
    assert "已改写的旧上下文" not in focus
    assert requests[1].references == ()
    text = requests[1].prompt
    assert text.startswith("在码头并排站")
    assert "显式图的构图说明" in text
    assert '"主角": 银发与蓝瞳' in text
    for absent in ("已改写的旧上下文", "绿围巾", "橙帽", "全局图库特征", prompting.COLLAGE_REFERENCE_MARKER):
        assert absent not in text


def test_collage_fallback_cannot_use_nonverified_or_unsent_text_as_only_evidence(monkeypatch):
    import asyncio

    calls = []

    class Adapter:
        def __init__(self, cfg):
            pass

        async def generate(self, session, request, key):
            calls.append(request)
            raise ProviderError("image input not supported", status=400, code="image_unsupported")

    monkeypatch.setitem(scheduler_module.ADAPTERS, "custom_endpoint", Adapter)
    task = _collage(explicit=0)
    task.runtime["collage_identities"] = (("空库", "绿围巾"), ("客串甲", "橙帽"))
    cfg = RuntimeConfig(
        providers=(_provider(limit=1),),
        reference_fallback=ReferenceFallbackConfig(enable=True, max_retries_per_node=1),
    )
    sched = TaskScheduler(lambda: cfg, None, lambda *_: None, lambda *_: None)
    with pytest.raises(ProviderError, match="image input not supported"):
        asyncio.run(sched._generate(task, remaining=60))
    assert len(calls) == 1
    assert task.runtime["reference_fallback"]["reason"] == "no_identity_text"
