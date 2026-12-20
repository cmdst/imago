"""Smart parameters from one optimizer call to the real wire. All transports are stubs."""
from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import test_v150_entry as entry
from test_v154_playground import bind_nodes, execute, module, service
from test_v171_image_size import _fields, _run

app = entry.app
make_plugin = entry.make_plugin


def _plugin(make_plugin, api="openai_image", *, model="gpt-image-1", smart=True):
    plugin, data = make_plugin()
    plugin.raw_config["providers"][0].update(api_type=api, default_size="1024*1024", thinking="low", model=model)
    plugin.raw_config["optimizer_config"].update(enable_optimizer=True, optimize_plain_draw=True,
                                          optimizer_provider_id="text-stub", smart_parameters=smart)
    plugin.scheduler.logger = plugin._provider_error
    plugin.scheduler.size_advisor = plugin._advise_size
    plugin.scheduler.safety_rewriter = AsyncMock(return_value="should not run for size")
    if api == "gemini_official":
        image = {"inlineData": {"data": base64.b64encode(data).decode()}}
        plugin.session.response = {"candidates": [{"content": {"parts": [image]}}]}
    else:
        response_type = api if api in {"openai_chat", "dashscope_multimodal"} else "xai_image"
        plugin.session.response = entry._mock_response(response_type, data)
    plugin.context.llm_generate.return_value = SimpleNamespace(completion_text=json.dumps({
        "scene": "wide sunset", "parameters": {"aspect_ratio": "16:9", "thinking": "max"},
    }))
    bind_nodes(plugin)
    return plugin


def test_preview_and_wire_use_one_optimizer_reply_per_request(make_plugin):
    plugin = _plugin(make_plugin)
    options = {"mode": "t2i", "prompt": "海边落日", "use_optimizer": True}
    preview = asyncio.run(service(plugin).preview_prompt(options))
    assert not plugin.session.calls and not plugin.store.list_tasks()
    plugin.context.llm_generate.assert_awaited_once()
    assert '"parameters"' in plugin.context.llm_generate.await_args.kwargs["system_prompt"]
    result = execute(plugin, options)
    assert plugin.context.llm_generate.await_count == 2
    [call] = plugin.session.calls
    body = _fields(call)
    assert body["prompt"] == preview["final_prompt"] == result["final_prompt"] == "wide sunset"
    assert body["size"] == "1536x1024" and body["complexity"] == "high"
    assert not {"parameters", "thinking", "aspect_ratio"} & body.keys()
    detail = plugin.store.task_detail(result["task_id"])
    [row] = detail["timeline"]
    decision = row["parameter_decision"]
    assert decision == result["parameter_decision"] == preview["parameter_decision"]
    assert decision["smart"] and decision["size_source"] == decision["thinking_source"] == "optimizer"
    assert decision["size"] == body["size"] and decision["aspect_ratio"] == ""
    assert decision["thinking"] == "max" and decision["thinking_field"] == "complexity"
    assert decision["thinking_value"] == body["complexity"]
    assert all(not detail["replay"][key] for key in ("size", "ratio", "thinking"))


@pytest.mark.parametrize('text,options,expected', [
    ('海边，画幅 9：16，思考强度中等', {}, ('1024x1536', 'medium')),
    ('合拍，尺寸 832×1232，--thinking low', {}, ('832x1232', 'low')),
    ('竖屏手机壁纸 3:4', {}, ('1024x1536', 'high')),
    ('画幅 9:16，思考强度中', {'size': '1024x1024', 'thinking': 'low'}, ('1024x1024', 'low')),
    ('下午 16:30 的海，3个孩子，看板上的 10x10 棋盘', {}, ('1536x1024', 'high')),
])
def test_explicit_canvas_and_thinking_survive_tool_paraphrasing(make_plugin, text, options, expected):
    plugin = _plugin(make_plugin)
    task = _run(plugin, 'draw', entry.Event(entry.Plain(text)), **options)
    [call] = plugin.session.calls
    wire = _fields(call)
    assert (wire['size'], wire['complexity']) == expected
    assert task.state.value == 'succeeded'
    plugin.context.llm_generate.assert_awaited_once()


def test_manual_text_in_playground_locks_only_its_channel(make_plugin):
    plugin = _plugin(make_plugin)
    body = {'mode': 't2i', 'prompt': '海边，比例 3:4', 'use_optimizer': True}
    decision = asyncio.run(service(plugin).preview_prompt(body))['parameter_decision']
    assert decision['size_source'] == 'user' and decision['thinking_source'] == 'optimizer'
    assert decision['size'] == '1024x1536'
    assert not plugin.session.calls and not plugin.store.list_tasks()


def test_dalle_does_not_get_automatic_thinking(make_plugin):
    plugin = _plugin(make_plugin, model='dall-e-3')
    task = _run(plugin, 'draw')
    [call] = plugin.session.calls
    assert 'complexity' not in _fields(call)
    assert plugin.store.task_detail(task.id)['timeline'][0]['parameter_decision']['thinking_source'] == 'unsupported'


def test_default_off_preserves_legacy_prose_and_no_silent_dry_run_advice(make_plugin):
    plugin = _plugin(make_plugin)
    del plugin.raw_config["optimizer_config"]["smart_parameters"]
    plugin.context.llm_generate.return_value = "old reply"
    payload = {"mode": "t2i", "prompt": "landscape", "use_optimizer": True}
    preview = asyncio.run(service(plugin).preview_prompt(payload))
    assert not preview["parameter_decision"]["smart"] and preview["final_prompt"] == "old reply"
    assert '"parameters"' not in plugin.context.llm_generate.await_args.kwargs["system_prompt"]
    plugin.raw_config["optimizer_config"]["smart_parameters"] = True
    for enabled, opt_in in [(True, False), (False, True)]:
        plugin.raw_config["optimizer_config"]["enable_optimizer"] = enabled
        payload["use_optimizer"] = opt_in
        preview = asyncio.run(service(plugin).preview_prompt(payload))
        decision = preview["parameter_decision"]
        assert decision["size_source"] == decision["thinking_source"] == "default"
        assert decision["size"] == "1024x1024" and decision["thinking_value"] == "low"
    plugin.context.llm_generate.assert_awaited_once()
    assert not plugin.session.calls and not plugin.store.list_tasks()


@pytest.mark.parametrize("extra,expected", [
    ({"size": "1232×832", "thinking": "medium"}, ("1232x832", "medium")),
    ({"ratio": "3:4", "thinking": "off"}, ("1024x1536", "low")),
    ({"size": "auto", "thinking": "max"}, ("auto", "high")),
])
def test_manual_playground_choices_always_win_and_replay_as_input(make_plugin, extra, expected):
    plugin = _plugin(make_plugin)
    payload = {"mode": "t2i", "prompt": "coast", "use_optimizer": True, **extra}
    preview = asyncio.run(service(plugin).preview_prompt(payload))
    result = execute(plugin, payload)
    decision = result["parameter_decision"]
    assert decision == preview["parameter_decision"]
    assert decision["size_source"] == decision["thinking_source"] == "user"
    assert (decision["size"], decision["thinking_value"]) == expected
    [call] = plugin.session.calls
    wire = _fields(call)
    assert (wire["size"], wire["complexity"]) == expected
    replay = plugin.store.task_detail(result["task_id"])["replay"]
    assert replay["thinking"] == extra["thinking"] and replay["ratio"] == extra.get("ratio", "")
    assert replay["size"] == extra.get("size", "").replace("×", "x")


@pytest.mark.parametrize("invalid", [
    {"size": "0x3"}, {"size": "9999999*1"}, {"size": "1:1"}, {"size": "auto", "ratio": "4:3"},
    {"thinking": 1}, {"thinking": "xhigh"}, {"thinking": "SYNTHETIC_KEY"}, {"extra_params": "--size 1x1"},
])
def test_invalid_panel_parameters_rejected_before_any_calls(make_plugin, invalid):
    plugin = _plugin(make_plugin)
    payload = {"mode": "t2i", "prompt": "coast", "use_optimizer": True, **invalid}
    with pytest.raises(module(plugin, "integrations.playground").PlaygroundError) as err:
        asyncio.run(service(plugin).preview_prompt(payload))
    assert err.value.status == 400 and "SYNTHETIC_KEY" not in str(err.value)
    assert not plugin.store.list_tasks() and not plugin.session.calls
    plugin.context.llm_generate.assert_not_awaited()


@pytest.mark.parametrize("options,size,thinking,size_source,thinking_source", [
    ({"extra_params": "--aspect_ratio 3:4 --complexity medium"}, "1024x1536", "medium", "extra", "extra"),
    ({"extra_params": "--aspectRatio 3:4"}, "1024x1536", "high", "extra", "optimizer"),
    ({"extra_params": "--thinking off"}, "1536x1024", "low", "optimizer", "extra"),
    ({"size": "1248x832", "thinking": "medium", "extra_params": "--aspect-ratio 3:4 --complexity high"},
     "1248x832", "medium", "user", "user"),
    ({"aspect_ratio": "1:1"}, "1024x1024", "high", "user", "optimizer"),
])
def test_tool_explicit_and_legacy_parameters_lock_independent_channels(
        make_plugin, options, size, thinking, size_source, thinking_source):
    plugin = _plugin(make_plugin)
    task = _run(plugin, "draw", **options)
    assert task.state.value == "succeeded"
    plugin.context.llm_generate.assert_awaited_once()
    [call] = plugin.session.calls
    body = _fields(call)
    assert body["size"] == size and body["complexity"] == thinking
    assert not any(key.startswith("aspect") or key == "thinking" for key in body)
    detail = plugin.store.task_detail(task.id)
    [row] = detail["timeline"]
    decision = row["parameter_decision"]
    assert (decision["size_source"], decision["thinking_source"]) == (size_source, thinking_source)
    assert detail["replay"]["thinking"] == ("" if thinking_source == "optimizer" else options.get("thinking", "off" if thinking == "low" else thinking))


@pytest.mark.parametrize("api,model,expected", [
    ("gemini_official", "gemini-3.1-flash-lite-image", ("", "16:9", "thinking_level", "HIGH")),
    ("gemini_official", "undeclared", ("", "16:9", "", "")),
    ("dashscope_multimodal", "wanx", ("1024*576", "", "", "")),
    ("xai_image", "grok", ("", "16:9", "", "")),
    ("openai_chat", "compat", ("", "", "reasoning_effort", "xhigh")),
    ("custom_endpoint", "custom", ("1024*1024", "", "", "")),
])
def test_supported_carriers_only_match_the_preview(make_plugin, api, model, expected):
    plugin = _plugin(make_plugin, api, model=model)
    payload = {"mode": "t2i", "prompt": "sunrise", "use_optimizer": True}
    preview = asyncio.run(service(plugin).preview_prompt(payload))
    result = execute(plugin, payload)
    [call] = plugin.session.calls
    body = call[1]["json"]
    decision = result["parameter_decision"]
    assert preview["parameter_decision"] == decision
    assert tuple(decision[k] for k in ("size", "aspect_ratio", "thinking_field", "thinking_value")) == expected
    if api == "gemini_official":
        gen = body["generationConfig"]
        assert gen["imageConfig"] == {"aspectRatio": "16:9"}
        assert gen.get("thinkingConfig", {}).get("thinkingLevel", "") == expected[-1]
    elif api == "dashscope_multimodal":
        assert body["parameters"]["size"] == expected[0]
    elif api == "xai_image":
        assert body["aspect_ratio"] == expected[1] and "size" not in body
    elif api == "openai_chat":
        assert body["reasoning_effort"] == expected[-1] and "size" not in body and "aspect_ratio" not in body
    else:
        assert not body["aspect_ratio"] and not body["parameters"]
    if not expected[-1]:
        assert decision["thinking_source"] == "unsupported"
        assert not any(name in json.dumps(body) for name in ("thinking", "complexity", "reasoning_effort"))


@pytest.mark.parametrize("collage", [False, True])
def test_same_response_preserves_external_purpose_and_cast_protocol(make_plugin, collage):
    plugin = _plugin(make_plugin)
    entry._add_refs(plugin, entry.HOST, "red")
    reply = {"scene": "windy coast", "external_uses": ["Use only lighting."],
             "parameters": {"aspect_ratio": "2:3", "thinking": "medium"}}
    payload = {"mode": "persona", "prompt": "海风", "use_optimizer": True, "main_persona_id": entry.HOST,
               "reference_images": [{"mime_type": "image/png", "data": entry._data_url(entry._image_bytes("green"))}]}
    if collage:
        entry._add_refs(plugin, entry.GUEST, "blue")
        payload["companion_ids"] = [entry.GUEST]
        reply["characters"] = [{"name": name, "action": action, "outfit": ""}
                               for name, action in ((entry.HOST, "holds umbrella"), (entry.GUEST, "waves"))]
    plugin.context.llm_generate.return_value = "```json\n" + json.dumps(reply) + "\n```"
    result = execute(plugin, payload)
    plugin.context.llm_generate.assert_awaited_once()
    [call] = plugin.session.calls
    wire = _fields(call)
    assert result["final_prompt"] == wire["prompt"] and "windy coast" in wire["prompt"]
    assert "Use only lighting." in wire["prompt"] and '"parameters"' not in wire["prompt"]
    if collage:
        assert "holds umbrella" in wire["prompt"] and "waves" in wire["prompt"]
    assert wire["size"] == "1024x1536" and wire["complexity"] == "medium"


@pytest.mark.parametrize("reply", [
    '{"scene":"ok","parameters":{"aspect_ratio":"SYNTHETIC_KEY","thinking":"Bearer key","size":"1x1"}}',
    '{"scene":"first","scene":"second","parameters":{"thinking":"high"}}',
    '{"scene":"broken", "parameters":', 'old reply',
])
def test_unusable_decision_never_adds_calls_or_leaks_into_prompts(make_plugin, reply):
    plugin = _plugin(make_plugin)
    plugin.context.llm_generate.return_value = reply
    result = execute(plugin, {"mode": "t2i", "prompt": "sea", "use_optimizer": True})
    [call] = plugin.session.calls
    wire = _fields(call)
    plugin.context.llm_generate.assert_awaited_once()
    assert wire["size"] == "1024x1024" and wire["complexity"] == "low"
    assert "parameters" not in wire["prompt"] and "SYNTHETIC_KEY" not in repr(result)
    assert "SYNTHETIC_KEY" not in repr(plugin.store.task_detail(result["task_id"]))


def _responses(plugin, *failures):
    """Script only upstream transport; the adapter, router, billing and recorder are real."""
    def post(url, **kwargs):
        plugin.session.calls.append((url, kwargs))
        index = len(plugin.session.calls) - 1
        if index >= len(failures):
            return entry.HttpStub(plugin.session.response)
        status, payload = failures[index]
        response = entry.HttpStub(payload)
        response.status = status
        return response

    plugin.session.post = post


def _backup(plugin):
    first = plugin.raw_config["providers"][0]
    first.update(available_models=["fallback-model"], api_keys=["SYNTHETIC_KEY", "NEXT_KEY"])
    plugin.raw_config["providers"].append(dict(first, id="backup", model="backup-model"))
    plugin.store.set_primary_provider_id(first["id"])
    plugin.raw_config["reference_fallback_config"] = {"enable": True, "max_retries_per_node": 3}
    bind_nodes(plugin)


_SIZE_REJECTED = (400, {"error": {"param": "size", "code": "invalid_value",
                                  "message": "private-marker https://synthetic.invalid/ Authorization: Bearer SYNTHETIC_KEY"}})


def test_size_advice_is_single_purpose_on_explicit_choice_even_smart_off(make_plugin):
    plugin = _plugin(make_plugin, smart=False)
    _backup(plugin)
    plugin.raw_config["optimizer_config"].update(optimize_plain_draw=False, optimizer_provider_id="")
    _responses(plugin, _SIZE_REJECTED)
    plugin.context.llm_generate.return_value = '{"size":"1024x1024"}'
    task = _run(plugin, "draw", size="1744x896", thinking="medium", extra_params="--quality high")
    assert task.state.value == "succeeded"
    plugin.context.llm_generate.assert_awaited_once()
    call = plugin.context.llm_generate.await_args.kwargs
    assert not call["image_urls"] and call["chat_provider_id"] == f"chat-for-{entry.UMO}"
    assert call["request_max_retries"] == 1
    state = json.loads(call["prompt"])
    assert state.keys() == {"api_type", "parameter", "rejected", "reason", "candidates"}
    assert state["api_type"] == "openai_image" and state["parameter"] == "size"
    assert state["rejected"] == "1744x896" and "400" in state["reason"] and "invalid_value" in state["reason"]
    assert set(state["candidates"]) == {"1536x1024", "1024x1024", "1024x1536"}
    assert "seaside" not in repr(call) and "gpt-image" not in repr(call)
    first, second = plugin.session.calls
    assert first[1]["headers"] == second[1]["headers"]
    assert _fields(second) == {**_fields(first), "size": "1024x1024"}
    assert _fields(first)["size"] == "1744x896"
    assert task.request.size == "1744x896" and task.request.extra_params == {"quality": "high"}
    detail = plugin.store.task_detail(task.id)
    initial, recovery = detail["timeline"]
    assert initial["parameter_decision"]["size_source"] == "user" and initial["status"] == "failed"
    assert recovery["trigger"] == "size_recovery" and recovery["status"] == "succeeded"
    assert recovery["parameter_decision"]["size_source"] == "recovery"
    assert recovery["parameter_decision"]["size"] == "1024x1024" and "副脑" in recovery["feedback"]
    assert detail["replay"]["size"] == "1744x896" and detail["replay"]["thinking"] == "medium"
    assert task.runtime["reference_plan_seq"] == task.runtime["succeeded_reference_plan_seq"] == 2
    for marker in ("SYNTHETIC_KEY", "NEXT_KEY", "private-marker", "synthetic.invalid"):
        assert marker not in repr(detail) + repr(call)
    plugin.scheduler.safety_rewriter.assert_not_awaited()


@pytest.mark.parametrize("reply", [
    '{"size":"1024*1024"}', '{"size":"1024X1024"}', '```json\n{"size":"1024×1024"}\n```',
])
def test_unchanged_advice_stops_without_model_or_node_retry(make_plugin, reply):
    plugin = _plugin(make_plugin)
    _backup(plugin)
    plugin.raw_config["optimizer_config"]["optimize_plain_draw"] = False
    plugin.context.llm_generate.return_value = reply
    _responses(plugin, _SIZE_REJECTED)
    task = _run(plugin, "draw", size="1:1")
    assert task.state.value == "failed" and len(plugin.session.calls) == 1
    plugin.context.llm_generate.assert_awaited_once()
    plugin.scheduler.safety_rewriter.assert_not_awaited()
    [row] = plugin.store.task_detail(task.id)["timeline"]
    assert "未重发" in row["feedback"] and row["error_code"] == "400"
    assert not task.runtime.get("text_attempts")


@pytest.mark.parametrize("second", [
    _SIZE_REJECTED, (503, {}), (400, {"error": {"code": "invalid_image"}}),
    (400, {"error": {"code": "content_policy_violation"}}), (429, {}), (200, {"data": []}),
])
def test_recovery_failure_is_terminal_including_attachment_rejections(make_plugin, second):
    plugin = _plugin(make_plugin)
    _backup(plugin)
    entry._add_refs(plugin, entry.HOST, "red")
    _responses(plugin, _SIZE_REJECTED, second)
    plugin.context.llm_generate.side_effect = [plugin.context.llm_generate.return_value, '{"size":"1024x1024"}']
    task = _run(plugin, "persona")
    assert task.state.value == ("no_output" if second[0] == 200 else "failed")
    # Group failure notifications use a separate session provider, never the advisor.
    llm_calls = [c.kwargs for c in plugin.context.llm_generate.await_args_list if c.kwargs["chat_provider_id"] == "text-stub"]
    assert len(llm_calls) == 2 and json.loads(llm_calls[1]["prompt"])["rejected"] == "1536x1024"
    plugin.scheduler.safety_rewriter.assert_not_awaited()
    first, retry = map(_fields, plugin.session.calls)
    assert first["model"] == "gpt-image-1" and first["size"] == "1536x1024"
    assert retry == {**first, "size": "1024x1024"}
    assert not task.runtime.get("text_attempts")
    detail = plugin.store.task_detail(task.id)
    a, b = detail["timeline"]
    assert a["reference_count"] == b["reference_count"] == 1
    assert a["parameter_decision"]["size_source"] == "optimizer" and b["trigger"] == "size_recovery"
    assert "停止" in b["feedback"]


@pytest.mark.parametrize("enabled,allow,advice", [
    (False, True, None), (True, False, None), (True, True, RuntimeError("SYNTHETIC_KEY")),
    (True, True, '{"size":"NOT_A_SIZE","prompt":"injection"}'), (True, True, '{"size":"2048x2048"}'),
])
def test_local_fallback_only_when_advisor_unavailable_and_no_unauthorized_calls(make_plugin, enabled, allow, advice):
    plugin = _plugin(make_plugin)
    plugin.raw_config["optimizer_config"]["enable_optimizer"] = enabled
    _responses(plugin, _SIZE_REJECTED)
    if enabled and allow:
        plugin.context.llm_generate.side_effect = [plugin.context.llm_generate.return_value, advice]
    result = execute(plugin, {"mode": "t2i", "prompt": "dunes", "use_optimizer": allow, "size": "1440x960"})
    assert plugin.context.llm_generate.await_count == (2 if enabled and allow else 0)
    first, retry = map(_fields, plugin.session.calls)
    assert first["size"] == "1440x960" and retry == {**first, "size": "1536x1024"}
    assert "本地" in result["parameter_decision"]["note"] and "SYNTHETIC_KEY" not in repr(result)
    detail = plugin.store.task_detail(result["task_id"])
    assert detail["timeline"][-1]["parameter_decision"] == result["parameter_decision"]
    assert detail["replay"]["size"] == "1440x960"


@pytest.mark.parametrize("api,field,options,old,selected", [
    ("gemini_official", "generationConfig.imageConfig.aspectRatio", {"aspect_ratio": "9:16"}, "9:16", "3:4"),
    ("gemini_official", "imageSize", {"extra_params": "--image_size 4K"}, "4K", "2K"),
    ("xai_image", "aspect_ratio", {"extra_params": "--aspect_ratio 3:4"}, "3:4", "2:3"),
    ("xai_image", "resolution", {"extra_params": "--resolution 2k"}, "2k", "1k"),
    ("dashscope_multimodal", "parameters.size", {"aspect_ratio": "3:4"}, "768*1024", "1024*1024"),
])
def test_repair_only_changes_the_rejected_vendor_slot(make_plugin, api, field, options, old, selected):
    plugin = _plugin(make_plugin, api, model="vendor")
    plugin.raw_config["optimizer_config"]["optimize_plain_draw"] = False
    plugin.context.llm_generate.return_value = json.dumps({"size": selected})
    _responses(plugin, (400, {"error": {"param": field, "code": "invalid_argument"}}))
    task = _run(plugin, "draw", **options)
    assert task.state.value == "succeeded"
    plugin.context.llm_generate.assert_awaited_once()
    state = json.loads(plugin.context.llm_generate.await_args.kwargs["prompt"])
    assert state["api_type"] == api and state["rejected"] == old and selected in state["candidates"]
    first, retry = (call[1]["json"] for call in plugin.session.calls)
    assert json.dumps(retry) == json.dumps(first).replace(json.dumps(old), json.dumps(selected))
    initial, recovery = plugin.store.task_detail(task.id)["timeline"]
    assert initial["parameter_decision"]["size_source"] == ("extra" if "extra_params" in options else "user")
    assert recovery["trigger"] == "size_recovery"


@pytest.mark.parametrize("status,error", [
    (400, {"code": "invalid_image_size", "message": "input image size invalid"}),
    (400, {"message": "input image size is not supported"}),
    (400, {"message": "参考图尺寸不支持"}),
    (400, {"param": "size", "code": "unknown_parameter"}),
    (400, {"param": "size", "code": "missing_required_parameter"}),
    (400, {"param": "size", "code": "unsupported_parameter"}),
    (400, {"param": "quality", "message": "size is invalid"}),
    (400, {"param": "size", "code": "content_policy_violation"}),
    (400, {"message": "invalid request"}), (422, {"param": "size"}), (500, {"code": "invalid_size"}),
])
def test_no_repair_for_unrelated_or_ambiguous_diagnostics(make_plugin, status, error):
    plugin = _plugin(make_plugin)
    plugin.raw_config["optimizer_config"]["enable_optimizer"] = False
    _responses(plugin, (status, {"error": error}))
    task = _run(plugin, "draw", size="1:1")
    assert not task.runtime.get("size_recovery") and len(plugin.session.calls) == 1
    assert all(c.kwargs["chat_provider_id"] != "text-stub" for c in plugin.context.llm_generate.await_args_list)


@pytest.mark.parametrize("slots,expected", [(1, 2), (2, 3), (3, 3)])
def test_size_failure_in_text_stage_obeys_quota_and_never_escapes_to_backup(make_plugin, slots, expected):
    plugin = _plugin(make_plugin)
    _backup(plugin)
    plugin.raw_config["optimizer_config"]["enable_optimizer"] = False
    plugin.raw_config["reference_fallback_config"]["max_retries_per_node"] = slots
    entry._add_refs(plugin, entry.HOST, "red")
    _responses(plugin, (400, {"error": {"code": "invalid_image"}}), _SIZE_REJECTED, (503, {}))
    task = _run(plugin, "persona", size="3:4")
    assert task.state.value == "failed" and len(plugin.session.calls) == expected
    plugin.context.llm_generate.assert_not_awaited()
    rows = plugin.store.task_detail(task.id)["timeline"]
    assert [row["trigger"] for row in rows] == ["initial", "text_fallback", "size_recovery"][:expected]
    assert task.runtime["text_attempts"] == expected - 1
    assert all(row["parameter_decision"] and not row["reference_count"] for row in rows[1:])


def test_vendor_message_without_param_recovers_the_actual_multipart_size(make_plugin):
    plugin = _plugin(make_plugin, "xai_image", model="image")
    plugin.raw_config["optimizer_config"]["enable_optimizer"] = False
    entry._add_refs(plugin, entry.HOST, "blue")
    _responses(plugin, (400, {"message": "size '1280x960' is not supported"}))
    task = _run(plugin, "persona", size="1280x960", aspect_ratio="4:3", extra_params="--edit_mode multipart")
    assert task.state.value == "succeeded"
    first, second = map(_fields, plugin.session.calls)
    assert first["size"] == "1280x960" and second["size"] == "1536x1024"
    assert second == {**first, "size": "1536x1024"}
    a, b = plugin.store.task_detail(task.id)["timeline"]
    assert a["parameter_decision"]["size"] == first["size"]
    assert b["trigger"] == "size_recovery" and b["parameter_decision"]["size"] == second["size"]
    plugin.context.llm_generate.assert_not_awaited()


@pytest.mark.parametrize("again", [False, True])
def test_review_redraw_shares_one_size_repair_for_whole_task(make_plugin, again):
    from test_v170_pipeline import review_setup

    plugin = _plugin(make_plugin)
    _backup(plugin)
    reviews, _ = review_setup(plugin, {"defects": 2}, {}, max_redraws=2)
    ok = (200, plugin.session.response)
    _responses(plugin, ok, _SIZE_REJECTED, _SIZE_REJECTED if again else ok)
    task = _run(plugin, "draw", size="1536x1024")
    first, redraw, recovered = map(_fields, plugin.session.calls)
    assert redraw["prompt"] != first["prompt"] and redraw["size"] == first["size"]
    assert recovered == {**redraw, "size": "1024x1024"}
    timeline = plugin.store.task_detail(task.id)["timeline"]
    assert [r["trigger"] for r in timeline] == ["initial", "review_redraw", "size_recovery"]
    if again:
        assert task.state.value == "no_output" and len(reviews) == 1
        assert not plugin.store.list_tasks()[0]["output_name"]
    else:
        assert task.state.value == "succeeded" and len(reviews) == 2
        assert task.runtime["succeeded_reference_plan_seq"] == 3
        assert timeline[-1]["reviews"][0]["action"] == "pass"
