"""Command -> scheduler -> real adapter -> gallery and frozen group route."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import test_v150_entry as entry_fixtures
from test_v150_entry import (
    HOST,
    UMO,
    Event,
    HttpStub,
    Image,
    Plain,
    _add_refs,
    _command,
    _image_bytes,
    _mock_response,
)
from test_v154_playground import bind_nodes, execute, module
from web_client import page_client

app = entry_fixtures.app
make_plugin = entry_fixtures.make_plugin


def backend(plugin, *responses):
    calls = []
    success = plugin.session.response

    def post(url, **options):
        content = options["json"]["messages"][0]["content"]
        calls.append(content)
        status, payload = responses[len(calls) - 1] if len(calls) <= len(responses) else (200, success)
        response = HttpStub(payload)
        response.status = status
        return response

    plugin.session.post = post
    plugin.scheduler.logger = plugin._provider_error
    plugin.scheduler.captioner = plugin._fallback_caption
    plugin.scheduler.safety_rewriter = plugin._rewrite_safe_scene
    return calls


async def run(plugin, *, persona=True, event=None):
    entry = plugin.photo_shortcut if persona else plugin.draw_shortcut
    assert "正在" in await _command(entry(event or Event(), "在海边举伞"))
    [(task, handle)] = plugin.scheduler.tasks.values()
    await asyncio.wait_for(handle, 5)
    await plugin.scheduler.close()
    return task


@pytest.mark.parametrize("persona", [True, False])
@pytest.mark.parametrize(
    "error",
    [
        {"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "Invalid input image format"}},
        {"error": {"code": "invalid_request_error", "message": "参考图被拒绝，请更换图片"}},
        {"error": {"code": "invalid_image"}},
    ],
)
def test_rejected_attachment_really_retries_as_text(make_plugin, tmp_path, persona, error):
    plugin, _ = make_plugin()
    plugin.raw_config["reference_fallback_config"] = {"enable": True}
    plugin.raw_config["optimizer_config"]["vision_provider_id"] = "vision"
    if persona:
        _add_refs(plugin, HOST, "red")
        event = Event()
    else:
        attachment = tmp_path / "test.png"
        attachment.write_bytes(_image_bytes("red"))
        event = Event(Image.fromFileSystem(str(attachment)))
    calls = backend(plugin, (400, error))
    task = asyncio.run(run(plugin, persona=persona, event=event))
    assert [isinstance(c, list) for c in calls] == [True, False]
    assert ("会话角色外貌_唯一" if persona else "合成测试配文") in calls[1]
    assert "Image(s)" not in calls[1]
    assert task.state.value == "succeeded"
    detail = plugin.store.task_detail(task.id)
    first, second = detail["timeline"]
    assert (first["trigger"], first["error_code"], first["reference_count"]) == ("initial", "400", 1)
    assert (second["trigger"], second["status"], second["reference_count"]) == ("text_fallback", "succeeded", 0)
    assert second["prompt"] == detail["outbound_prompt"] == calls[1]
    assert len(plugin.context.outbound) == 1


@pytest.mark.parametrize(
    "api_type,refusal",
    [
        ("openai_image", {"error": {"code": "content_policy_violation"}}),
        ("openai_chat", {"choices": [{"finish_reason": "content_filter"}]}),
        ("gemini_official", {"promptFeedback": {"blockReason": "SAFETY"}}),
        ("dashscope_multimodal", {"output": {"choices": [{"finish_reason": "content_filter"}]}}),
        ("custom_endpoint", {"error_code": "moderation_blocked"}),
        ("xai_image", {"error": {"type": "content_policy_violation"}}),
    ],
)
@pytest.mark.parametrize("attachment", [True, False])
def test_http_adapters_distinguish_attachment_and_policy(make_plugin, api_type, refusal, attachment):
    plugin, output = make_plugin()
    plugin.raw_config["providers"][0]["api_type"] = api_type
    plugin.raw_config["reference_fallback_config"] = {"enable": True}
    plugin.scheduler.logger = plugin._provider_error
    _add_refs(plugin, HOST, "red")
    calls = []

    def post(url, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            if not attachment:
                return HttpStub(refusal)
            response = HttpStub({"error": {"code": "invalid_request_error", "error_code": "invalid_image"}})
            response.status = 400
            return response
        if api_type == "gemini_official":
            import base64

            part = {"inlineData": {"data": base64.b64encode(output).decode()}}
            return HttpStub({"candidates": [{"content": {"parts": [part]}}]})
        protocol = api_type if api_type in ("openai_chat", "dashscope_multimodal") else "xai_image"
        return HttpStub(_mock_response(protocol, output))

    plugin.session.post = post
    task = asyncio.run(run(plugin))
    rows = plugin.store.task_detail(task.id)["timeline"]
    [(umo, chain)] = plugin.context.outbound
    assert umo == UMO
    if attachment:
        assert len(calls) == 2 and task.state.value == "succeeded"
        assert [(row["reference_count"], row["error_code"]) for row in rows] == [(1, "400"), (0, "")]
        assert rows[-1]["trigger"] == "text_fallback" and rows[-1]["prompt"]
        assert "会话角色外貌_唯一" in repr(calls[1]["json"])
        assert any(isinstance(part, Image) for part in chain)
    else:
        assert len(calls) == len(rows) == 1 and task.state.value == "no_output"
        assert rows[0]["error_code"] == "content_policy"
        assert any(isinstance(part, Plain) and "安全" in part.text for part in chain)


def test_generic_error_code_alone_is_not_attachment_evidence(make_plugin):
    plugin, _ = make_plugin()
    _add_refs(plugin, HOST, "red")
    plugin.raw_config["reference_fallback_config"] = {"enable": True}
    error = {"code": "invalid_request_error", "message": "Image generation failed"}
    calls = backend(plugin, (400, {"error": error}))
    task = asyncio.run(run(plugin))
    assert len(calls) == 1 and task.state.value == "failed"
    assert "未能归因" in plugin.store.task_detail(task.id)["timeline"][0]["feedback"]


def test_second_failure_and_suppressed_notification_reach_group(make_plugin):
    plugin, _ = make_plugin()
    plugin.raw_config["reference_fallback_config"] = {"enable": True}
    _add_refs(plugin, HOST, "blue")
    calls = backend(plugin, (400, {"error": {"code": "invalid_image"}}), (503, {"message": "private body"}))
    plugin.sender.send = AsyncMock(return_value=module(plugin, "main").SendOutcome(False, "DecoratorSuppressed"))
    task = asyncio.run(run(plugin))
    assert len(calls) == 2
    assert len(plugin.context.outbound) == 1
    [(umo, chain)] = plugin.context.outbound
    assert umo == UMO and len(chain) == 1 and isinstance(chain[0], Plain) and "失败" in chain[0].text
    assert task.runtime["notification_delivery_success"] and not task.runtime["generation_success"]
    detail = plugin.store.task_detail(task.id)
    assert [r["error_code"] for r in detail["timeline"]] == ["400", "503"]
    assert "private body" not in repr(detail)


def test_live_gallery_tracks_queue_request_and_archive(make_plugin):
    plugin, _ = make_plugin()
    plugin.raw_config["task_config"]["max_concurrent_tasks"] = 1
    started, release = asyncio.Event(), asyncio.Event()
    response = plugin.session.response

    async def reply(**kwargs):
        started.set()
        await release.wait()
        return response

    plugin.session.json = reply

    async def exercise():
        api = module(plugin, "main").PageAPI(plugin)
        async with page_client(api) as client:
            await _command(plugin.draw_shortcut(Event(), "first"))
            await asyncio.wait_for(started.wait(), 2)
            event = Event()
            event.message_obj.message_id = "m2"
            event.message_obj.sender.user_id = "1002"
            assert "正在" in await _command(plugin.draw_shortcut(event, "second"))
            tasks = list(plugin.scheduler.tasks.items())
            try:
                listing = (await client.get("tasks")).json()
                assert len(listing["tasks"]) == listing["active_count"] == 2
                assert {t["stage"] for t in listing["tasks"]} == {"queued", "requesting_provider"}
                active_id = tasks[0][0]
                live = (await client.get("tasks/detail", params={"task_id": active_id})).json()["task"]
                assert live["live"] and live["timeline"][0]["status"] == "running"
                assert live["timeline"][0]["elapsed_seconds"] >= 0 and live["timeline"][0]["prompt"] == "first"
                assert "SYNTHETIC_KEY" not in repr(live)
            finally:
                release.set()
                await asyncio.gather(*(entry[1] for _, entry in tasks))
                await plugin.scheduler.close()
            assert not (await client.get("tasks?live=1")).json()["tasks"]
            items = (await client.get("tasks")).json()["tasks"]
            assert len(items) == 2 and {t["task_id"] for t in items} == {t[0] for t in tasks}
            assert all(t["state"] == "succeeded" and not t["live"] for t in items)

    asyncio.run(exercise())


def review_setup(plugin, *scores, optimizer=False, **settings):
    from astrbot.api.provider import Provider

    plugin.raw_config["image_review_config"] = {"enable": True, **settings}
    plugin.raw_config["reference_decision_config"] = {"provider_id": "vision"}
    plugin.raw_config["optimizer_config"].update(enable_optimizer=optimizer, optimizer_provider_id="repair")
    model = Mock(spec=Provider)
    model.provider_config = {"modalities": ["text", "image"]}
    plugin.context.provider_manager = SimpleNamespace(get_provider_by_id=AsyncMock(return_value=model))
    results = iter(scores)
    reviews, repairs = [], []

    async def answer(**kwargs):
        prompt = kwargs["prompt"]
        if kwargs["chat_provider_id"] == "vision":
            reviews.append(json.loads(prompt))
            score = next(results)
            if isinstance(score, Exception):
                raise score
            content = json.dumps(
                {
                    key: {"severity": score.get(key, 0), "reason": "左手六指" if key == "defects" else "画面不符"}
                    for key in reviews[-1]["dimensions"]
                }
            )
        elif "previous_prompt" in prompt:
            repairs.append(json.loads(prompt))
            content = "海边撑伞，单手自然握住伞柄"
        else:
            content = "合规海滩场景"
        return SimpleNamespace(completion_text=content)

    plugin.context.llm_generate.side_effect = answer
    return reviews, repairs


def test_safety_rewrite_review_and_directed_repair_use_final_scene(make_plugin):
    plugin, _ = make_plugin()
    reviews, repairs = review_setup(plugin, {"defects": 2}, {}, optimizer=True)
    calls = backend(plugin, (200, {"choices": [{"message": {"refusal": "private refusal"}}]}))
    task = asyncio.run(run(plugin, persona=False))
    assert [r["scene"] for r in reviews] == ["合规海滩场景", "海边撑伞，单手自然握住伞柄"]
    assert len(calls) == 3 and repairs[0]["previous_prompt"] == calls[1]
    assert repairs[0]["retry"] == 1 and "左手六指" in str(repairs) and "defects" in str(repairs)
    assert "在海边举伞" not in repr(reviews) + repr(repairs)
    assert len(plugin.context.outbound) == 1 and task.state.value == "succeeded"
    detail = plugin.store.task_detail(task.id)
    assert "private refusal" not in repr(detail)
    assert [r["trigger"] for r in detail["timeline"]] == ["initial", "safety_rewrite", "review_redraw"]
    assert [r["status"] for r in detail["timeline"]] == ["failed", "rejected", "succeeded"]
    assert detail["timeline"][1]["reviews"][0]["action"] == "redraw"
    assert "左手六指" in detail["timeline"][2]["feedback"]
    assert plugin.store.list_tasks()[0]["output_count"] == 1


@pytest.mark.parametrize(
    "problem,policy,redraws,expected",
    [
        ({"safety": 3}, "warn", 2, "block"),
        ({"defects": 2}, "warn", 1, "warn"),
        ({"semantics": 2}, "block", 0, "block"),
        ({"safety": 1}, "block", 1, "pass"),
        (TimeoutError("private error"), "warn", 2, "block"),
    ],
)
def test_review_exhaustion_never_sends_blocked_output(make_plugin, problem, policy, redraws, expected):
    plugin, _ = make_plugin()
    reviews, repairs = review_setup(plugin, *([problem] * 3), final_policy=policy, max_redraws=redraws)
    calls = backend(plugin)
    task = asyncio.run(run(plugin, persona=False))
    timed_out = isinstance(problem, TimeoutError)
    assert len(calls) == (1 if expected == "pass" or timed_out else 1 + redraws)
    assert len(reviews) == (2 if timed_out else len(calls))
    assert not repairs
    detail = plugin.store.task_detail(task.id)
    assert "private error" not in repr(detail)
    report = detail["timeline"][-1]["reviews"][0]
    assert report["action"] == expected
    if timed_out:
        assert report["status"] == "unavailable" and report["network_retries"] == ["请求超时"]
    [(umo, chain)] = plugin.context.outbound
    assert umo == UMO
    if expected == "block":
        assert task.state.value == "no_output" and not any(isinstance(part, Image) for part in chain)
        assert any(isinstance(part, Plain) and "审查" in part.text for part in chain)
        assert not plugin.store.list_tasks()[0]["output_name"]
        assert detail["error_code"].startswith("review_")
    else:
        assert any(isinstance(part, Image) for part in chain)
        assert task.state.value == "succeeded"
        assert plugin.store.list_tasks()[0]["review_warning"] == (expected == "warn")


def test_network_retries_stay_on_the_review_and_do_not_consume_redraws(make_plugin):
    plugin, _ = make_plugin()
    reviews, repairs = review_setup(plugin, ConnectionError("private"), {"defects": 2}, TimeoutError(), {})
    calls = backend(plugin)
    task = asyncio.run(run(plugin, persona=False))
    assert task.state.value == "succeeded" and not repairs
    assert len(calls) == 2 and len(reviews) == 4
    assert reviews[0] == reviews[1] and reviews[2] == reviews[3]
    first, last = plugin.store.task_detail(task.id)["timeline"]
    assert [first["trigger"], last["trigger"]] == ["initial", "review_redraw"]
    [rejected], [passed] = first["reviews"], last["reviews"]
    assert rejected["action"] == "redraw" and rejected["network_retries"] == ["网络连接异常"]
    assert passed["action"] == "pass" and passed["network_retries"] == ["请求超时"]
    assert len(plugin.context.outbound) == 1


def test_attachment_rejection_uses_optimized_scene_before_review(make_plugin):
    plugin, _ = make_plugin()
    reviews, repairs = review_setup(plugin, {"semantics": 2}, {}, optimizer=True)
    plugin.raw_config["reference_fallback_config"] = {"enable": True}
    _add_refs(plugin, HOST, "red")
    calls = backend(plugin, (400, {"error": {"code": "invalid_image"}}))
    task = asyncio.run(run(plugin))
    assert [isinstance(c, list) for c in calls] == [True, False, False]
    assert "会话角色外貌_唯一" in calls[1] and "会话角色外貌_唯一" in calls[2]
    assert reviews[0]["scene"] == "合规海滩场景"
    assert "在海边举伞" not in repr(reviews) + repr(repairs) + calls[1]
    assert repairs[0]["previous_prompt"] == calls[1]
    assert task.state.value == "succeeded"


def test_text_stage_safety_retry_consumes_a_slot_and_keeps_the_safe_prompt(make_plugin):
    plugin, _ = make_plugin()
    plugin.raw_config["reference_fallback_config"] = {"enable": True, "max_retries_per_node": 3}
    _add_refs(plugin, HOST, "red")
    plugin.raw_config["optimizer_config"]["enable_optimizer"] = True
    calls = backend(
        plugin,
        (400, {"error": {"code": "invalid_attachment"}}),
        (400, {"error": {"code": "content_policy"}}),
        (503, {"error": "busy"}),
    )
    plugin.scheduler.safety_rewriter = AsyncMock(return_value="仅保留安全场景")
    task = asyncio.run(run(plugin))
    assert task.state.value == "succeeded"
    assert calls[2:] == ["仅保留安全场景", "仅保留安全场景"]
    assert [row["trigger"] for row in plugin.store.task_detail(task.id)["timeline"]] == [
        "initial",
        "text_fallback",
        "safety_rewrite",
        "text_fallback",
    ]
    assert task.runtime["text_attempts"] == 3


def test_total_deadline_notifies_group_even_when_decorator_raises(make_plugin):
    from dataclasses import replace

    plugin, _ = make_plugin()
    cfg = plugin.scheduler.config_getter()
    plugin.scheduler.config_getter = lambda: replace(cfg, generation_timeout=0.2)
    plugin.sender.send = AsyncMock(side_effect=RuntimeError("private failure"))

    async def hang(**kwargs):
        await asyncio.Event().wait()

    plugin.session.json = hang
    task = asyncio.run(run(plugin, persona=False))
    [(umo, chain)] = plugin.context.outbound
    assert umo == UMO and "超时" in chain[0].text
    assert task.state.value == "timed_out" and task.runtime["notification_delivery_success"]
    [row] = plugin.store.task_detail(task.id)["timeline"]
    assert (row["status"], row["error_code"]) == ("timed_out", "task_budget")


def test_group_sees_refusal_and_missing_caption_is_not_a_fake_retry(make_plugin, tmp_path):
    plugin, _ = make_plugin()
    plugin.raw_config["reference_fallback_config"] = {"enable": True}
    attachment = tmp_path / "test.png"
    attachment.write_bytes(_image_bytes("red"))
    calls = backend(plugin, (400, {"error": {"code": "invalid_image_url"}}))
    task = asyncio.run(run(plugin, persona=False, event=Event(Image.fromFileSystem(str(attachment)))))
    assert len(calls) == 1
    [row] = plugin.store.task_detail(task.id)["timeline"]
    assert "未配置" in row["feedback"] and row["status"] == "failed"
    [(umo, chain)] = plugin.context.outbound
    assert umo == UMO and any(isinstance(part, Plain) and "参考图" in part.text for part in chain)


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    "signal,kind",
    [
        ("body", "image_invalid"),
        ("wrapped", "image_invalid"),
        ("nested_code", "image_invalid"),
        ("sdk", "safety"),
        ("filter", "safety"),
    ],
)
def test_native_adapter_carries_structured_reason_through_real_entry(make_plugin, stream, signal, kind):
    plugin, _ = make_plugin()
    plugin.raw_config["providers"] = [
        {"id": "native", "api_type": "astrbot_native", "astrbot_provider_id": "fixture", "stream": stream}
    ]
    plugin.raw_config["reference_fallback_config"] = {"enable": True}
    _add_refs(plugin, HOST, "red")
    runtime = module(plugin, "core.runtime")
    plugin.scheduler.logger = plugin._provider_error
    calls = []

    async def chat(**kwargs):
        calls.append(bool(kwargs.get("image_urls")))
        if not calls[-1]:
            return SimpleNamespace(
                completion_text="![result]("
                + plugin.session.response["choices"][0]["message"]["images"][0]["url"]
                + ")"
            )
        if signal == "filter":
            raise RuntimeError("API 返回的 completion 由于内容安全过滤被拒绝(非 AstrBot)。")
        if signal == "sdk":
            return SimpleNamespace(
                raw_completion=SimpleNamespace(choices=[SimpleNamespace(finish_reason="content_filter")])
            )
        error = Exception("private body")
        error.status_code = 400
        error.body = {"error": {"code": "invalid_request_error", "message": "invalid image format"}}
        if signal == "nested_code":
            error.code = "INVALID_ARGUMENT"
            error.body = {"error": {"code": "invalid_request_error", "error_code": "invalid_image"}}
        if signal == "wrapped":
            raise RuntimeError("provider failed") from error
        raise error

    async def frames(**kwargs):
        yield await chat(**kwargs)
        yield SimpleNamespace(completion_text="")

    model = SimpleNamespace(text_chat_stream=frames)
    plugin.context.provider_manager = SimpleNamespace(get_provider_by_id=AsyncMock(return_value=model))
    plugin.context.llm_generate.side_effect = chat
    runtime.configure(context=plugin.context)
    try:
        task = asyncio.run(run(plugin))
    finally:
        runtime.reset()
    detail = plugin.store.task_detail(task.id)
    assert "private body" not in repr(detail)
    assert task.runtime["reference_rejection"]["kind"] == kind
    assert calls == ([True, False] if kind == "image_invalid" else [True])
    assert len(plugin.context.outbound) == 1
    if kind == "safety":
        assert any(isinstance(part, Plain) and "安全" in part.text for part in plugin.context.outbound[0][1])
    else:
        assert task.state.value == "succeeded"


@pytest.mark.parametrize("dashboard", [False, True])
@pytest.mark.parametrize("outcome", ["unavailable", "safety", "failed", "passed"])
def test_batch_candidates_only_published_after_redraw_settles(make_plugin, dashboard, outcome):
    plugin, _ = make_plugin()
    bind_nodes(plugin)
    final = {"safety": 3} if outcome == "safety" else TimeoutError() if outcome == "unavailable" else {}
    reviews, _ = review_setup(plugin, {}, {"safety": 3}, final, final_policy="warn", network_retries=0)
    payload = _mock_response("openai_chat", _image_bytes("red"))
    payload["choices"].extend(_mock_response("openai_chat", _image_bytes("blue"))["choices"])
    responses = [(200, payload)]
    if outcome == "failed":
        responses.append((503, {"error": "private error"}))
    calls = backend(plugin, *responses)
    if dashboard:
        body = {"mode": "t2i", "prompt": "海边举伞", "node_id": "test-node"}
        if outcome == "passed":
            assert execute(plugin, body)["success"]
        else:
            with pytest.raises(module(plugin, "integrations.playground").PlaygroundError):
                execute(plugin, body)
        assert not plugin.context.outbound
    else:
        asyncio.run(run(plugin, persona=False))
        [(umo, chain)] = plugin.context.outbound
        assert umo == UMO
        assert sum(isinstance(part, Image) for part in chain) == (2 if outcome == "passed" else 0)
        if outcome != "passed":
            assert any(isinstance(part, Plain) and "审查" in part.text for part in chain)
    assert len(calls) == 2 and len(reviews) == (2 if outcome == "failed" else 3)
    [item] = plugin.store.list_tasks()
    assert item["output_count"] == (2 if outcome == "passed" else 0)
    detail = plugin.store.task_detail(item["task_id"])
    first, last = detail["timeline"]
    assert [report["action"] for report in first["reviews"]] == ["pass", "redraw"]
    assert last["trigger"] == "review_redraw"
    if outcome == "failed":
        assert last["error_code"] == "503" and detail["error_code"] == "review_redraw_failed"
    elif outcome != "passed":
        assert last["reviews"][0]["action"] == "block"
