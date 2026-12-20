"""Image tools → real scheduler and HTTP adapters, synthetic transport only."""
from __future__ import annotations

import asyncio
import base64
import json
from unittest.mock import AsyncMock

import pytest
import test_v150_entry as entry
from test_v154_playground import bind_nodes, execute

app = entry.app
make_plugin = entry.make_plugin


def _plugin(make_plugin, *, default="", model="gpt-image-1"):
    plugin, output = make_plugin()
    plugin.raw_config["providers"][0].update(api_type="openai_image", default_size=default, model=model)
    plugin.session.response = entry._mock_response("xai_image", output)
    plugin.scheduler.logger = plugin._provider_error
    plugin.scheduler.safety_rewriter = AsyncMock(return_value="another scene")
    plugin.raw_config["optimizer_config"].update(optimizer_provider_id="fixture-opt")
    return plugin


def _run(plugin, kind, event=None, **options):
    async def execute():
        tool = plugin.generate_fusion_image if kind == "draw" else plugin.generate_fusion_persona_image
        await tool(event or entry.Event(), "seaside", **options)
        [(task, handle)] = plugin.scheduler.tasks.values()
        await asyncio.wait_for(handle, 5)
        await plugin.scheduler.close()
        return task

    return asyncio.run(execute())


def _fields(call):
    url, kwargs = call
    if "data" in kwargs:
        assert url == entry.BASE + "/images/edits"
        fields = [(opts["name"], value) for opts, _, value in kwargs["data"]._fields]
        assert sum(key == "size" for key, _ in fields) <= 1
        return dict(fields)
    assert url == entry.BASE + "/images/generations"
    return kwargs["json"]


@pytest.mark.parametrize("kind", ["persona", "draw"])
def test_ratio_on_image_wire(make_plugin, kind):
    plugin = _plugin(make_plugin)
    if kind == "persona":
        entry._add_refs(plugin, entry.HOST, "red")
    task = _run(plugin, kind, size="3:4", aspect_ratio="2:3")
    assert task.state.value == "succeeded"
    [call] = plugin.session.calls
    fields = _fields(call)
    assert ("image[]" in fields) == (kind == "persona")
    assert fields.get("size") == "1024x1536"
    assert "aspect_ratio" not in fields


def test_parameter_400_is_not_rewritten(make_plugin):
    plugin = _plugin(make_plugin)
    plugin.raw_config["optimizer_config"]["enable_optimizer"] = True
    plugin.session.status = 400
    plugin.session.response = {"error": {"param": "size", "code": "invalid_value", "message": "Invalid value for size"}}
    task = _run(plugin, "draw", size="1024x1024")
    assert task.state.value == "failed"
    first, retry = map(_fields, plugin.session.calls)
    assert first["prompt"] == retry["prompt"] and first["size"] != retry["size"]
    plugin.scheduler.safety_rewriter.assert_not_awaited()
    row, recovery = plugin.store.task_detail(task.id)["timeline"]
    assert row["error_code"] == "400" and "size" in row["error"]
    assert "invalid_value" in row["error"] and "重发一次" in row["feedback"]
    assert recovery["trigger"] == "size_recovery" and recovery["status"] == "failed"


@pytest.mark.parametrize("size,ratio,default,model,expected", [
    ("3:4", "16:9", "1:1", "gpt-image-1", "1024x1536"),
    ("1536x864", "3:4", "1:1", "gpt-image-1", "1536x864"),
    (" ", "16:9", "3:4", "gpt-image-1", "1536x1024"),
    ("", "", " 4 ： 3 ", "gpt-image-1", "1536x1024"),
    ("", "", "1024*1536", "gpt-image-1", "1024x1536"),
    ("", "", "", "gpt-image-1", None),
    ("auto", "3:4", "4:3", "gpt-image-1", "auto"),
    (" 1024 × 1024 ", "16:9", "", "gpt-image-1", "1024x1024"),
    ("1.5:1.5", "", "", "dall-e-3", "1024x1024"),
    ("", "", "9:16", "dall-e-3", "1024x1792"),
    ("", "16:9", "", "dall-e-3", "1792x1024"),
    ("3:4", "", "", "dall-e-2", "1024x1024"),
])
def test_generations_precedence_and_reserved_fields(make_plugin, size, ratio, default, model, expected):
    plugin = _plugin(make_plugin, default=default, model=model)
    task = _run(plugin, "draw", size=size, aspect_ratio=ratio,
                extra_params="--aspect_ratio 4:3 --aspectRatio 4:3 --aspect-ratio 1:1 --quality high")
    assert task.state.value == "succeeded"
    [call] = plugin.session.calls
    fields = _fields(call)
    assert fields.get("size") == expected and ("size" in fields) == (expected is not None)
    assert fields["quality"] == "high" and not any(k.lower().startswith("aspect") for k in fields)


@pytest.mark.parametrize("kind", ["draw", "persona", "collage"])
def test_default_ratio_for_edits_with_explicit_and_identity_images(make_plugin, tmp_path, kind):
    plugin = _plugin(make_plugin, default="3:4")
    file = tmp_path / "ref.png"
    file.write_bytes(entry._image_bytes("green"))
    event = entry.Event(entry.Image.fromFileSystem(str(file)))
    if kind != "draw":
        entry._add_refs(plugin, entry.HOST, "red")
    if kind == "collage":
        entry._add_refs(plugin, entry.GUEST, "blue")
    task = _run(plugin, kind, event, extra_params="--aspect_ratio 16:9",
                **({"companions": entry.GUEST} if kind == "collage" else {}))
    assert task.state.value == "succeeded"
    [call] = plugin.session.calls
    fields = _fields(call)
    assert "aspect_ratio" not in fields and fields["size"] == "1024x1536"
    assert sum(opts["name"] == "image[]" for opts, _, _ in call[1]["data"]._fields) == {
        "draw": 1, "persona": 2, "collage": 3,
    }[kind]


@pytest.mark.parametrize("ratio,expected", [("3:4", "1024x1536"), ("", "1536x1024")])
def test_playground_shares_the_same_conversion(make_plugin, ratio, expected):
    plugin = _plugin(make_plugin, default="16:9")
    bind_nodes(plugin)
    execute(plugin, {"mode": "t2i", "prompt": "trees", "ratio": ratio})
    [call] = plugin.session.calls
    assert _fields(call)["size"] == expected


@pytest.mark.parametrize("size,ratio,default", [
    ("0:3", "1:1", ""), ("", "3:-4", ""), ("", "", "3:0"), ("", "", "1:2:3"),
    ("0x1024", "", ""), ("unexpected-test-value", "", "1:1"), ("1" * 80 + ":1", "", ""),
])
def test_malformed_size_never_posts_or_rewrites(make_plugin, size, ratio, default):
    plugin = _plugin(make_plugin, default=default)
    plugin.raw_config["optimizer_config"]["enable_optimizer"] = True
    task = _run(plugin, "draw", size=size, aspect_ratio=ratio)
    assert task.state.value == "failed" and not plugin.session.calls
    plugin.scheduler.safety_rewriter.assert_not_awaited()
    detail = plugin.store.task_detail(task.id)
    [row] = detail["timeline"]
    assert not row["prompt"] and row["error_code"] == detail["error_code"] == "invalid_size"
    assert "尺寸无效" in row["error"] and "unexpected-test-value" not in repr(detail)
    assert entry._balance(plugin, "1001") == 5


@pytest.mark.parametrize("payload,field", [
    ({"error": {"code": "invalid_size"}}, "size"),
    ({"error": {"message": "Invalid value for 'size': not supported"}}, "size"),
    ({"error": {"message": "Invalid size for image generation"}}, "size"),
    ({"error": {"message": "Unsupported parameter: 'complexity'."}}, "complexity"),
    ({"message": "quality is not supported for this model"}, "quality"),
    ({"error": "参数 size 无效"}, "size"),
    ({"param": "size", "error": {"code": "invalid_value"}}, "size"),
    ({"error": {"code": "invalid_image_size", "param": "size"}}, "size"),
    ({"error": {"param": "output_format", "code": "untrusted-test-code"}}, "output_format"),
])
def test_option_400_on_edits_is_safe_and_never_converts_to_text(make_plugin, caplog, payload, field):
    plugin = _plugin(make_plugin)
    entry._add_refs(plugin, entry.HOST, "red")
    plugin.raw_config["optimizer_config"]["enable_optimizer"] = True
    plugin.raw_config["reference_fallback_config"] = {"enable": True}
    plugin.session.status = 400
    plugin.session.response = dict(payload, detail="private-body-marker https://synthetic.invalid/ "+
                                   "Authorization: Bearer SYNTHETIC_KEY data:image/png;base64,QUJD")
    task = _run(plugin, "persona", size="3:4")
    assert task.state.value == "failed" and len(plugin.session.calls) == (2 if field == "size" else 1)
    plugin.scheduler.safety_rewriter.assert_not_awaited()
    detail = plugin.store.task_detail(task.id)
    row, *retries = detail["timeline"]
    assert detail["error_message"] == row["error"] and f"参数 {field}" in row["error"]
    assert row["error_code"] == "400" and row["trigger"] == "initial"
    if field == "size":
        [retry] = retries
        assert retry["trigger"] == "size_recovery" and retry["reference_count"] == row["reference_count"] == 1
        assert retry["prompt"] == row["prompt"]
    else:
        assert not retries and "未重发" in row["feedback"]
    disk = "".join(p.read_text() for p in plugin.store.task_dir(task.id).glob("*.json"))
    for marker in ("private-body-marker", "synthetic.invalid", "SYNTHETIC_KEY", "untrusted-test-code", "QUJD"):
        assert marker not in disk + repr(detail) + caplog.text


@pytest.mark.parametrize("payload,expected", [
    ({"message": "unknown failure", "param": "untrusted-test-key", "code": "invalid_request_error"}, "invalid_request_error"),
    ({"code": "content_policy_violation", "param": "size"}, "安全"),
    ({"code": "prompt_too_long", "message": "Invalid value for size"}, "提示词"),
    ({"param": "prompt", "message": "Invalid value for size"}, "请求"),
])
def test_non_option_400_preserves_one_shot_rewrite_without_leaking_body(make_plugin, payload, expected):
    plugin = _plugin(make_plugin)
    plugin.raw_config["optimizer_config"]["enable_optimizer"] = True
    plugin.session.status = 400
    plugin.session.response = {"error": payload}
    task = _run(plugin, "draw", size="1:1")
    plugin.scheduler.safety_rewriter.assert_awaited_once()
    detail = plugin.store.task_detail(task.id)
    assert [r["trigger"] for r in detail["timeline"]] == ["initial", "safety_rewrite"]
    assert expected in detail["error_message"] and "untrusted-test-key" not in json.dumps(detail)
    assert "参数 size" not in detail["error_message"]


@pytest.mark.parametrize("backup", ["openai_image", "xai_image", "gemini_official", "dashscope_multimodal"])
def test_backup_attempt_uses_original_input_and_its_own_protocol(make_plugin, backup):
    plugin = _plugin(make_plugin)
    first = plugin.raw_config["providers"][0]
    plugin.raw_config["providers"].append(dict(first, id="backup", api_type=backup, model="dall-e-3"))
    plugin.store.set_primary_provider_id(first["id"])
    bind_nodes(plugin)
    plugin.raw_config["optimizer_config"]["enable_optimizer"] = True
    output = entry._image_bytes("cyan")

    def post(url, **kwargs):
        plugin.session.calls.append((url, kwargs))
        if len(plugin.session.calls) == 1:
            # A size refusal now stays on this model; use a different option to test routing.
            response = entry.HttpStub({"error": {"param": "quality", "code": "invalid_value"}})
            response.status = 400
            return response
        if backup == "gemini_official":
            part = {"inlineData": {"data": base64.b64encode(output).decode()}}
            return entry.HttpStub({"candidates": [{"content": {"parts": [part]}}]})
        return entry.HttpStub(entry._mock_response("dashscope_multimodal" if backup == "dashscope_multimodal"
                                                  else "xai_image", output))

    plugin.session.post = post
    task = _run(plugin, "draw", size="3:4", aspect_ratio="16:9")
    assert task.state.value == "succeeded"
    plugin.scheduler.safety_rewriter.assert_not_awaited()
    initial, second = plugin.session.calls
    assert _fields(initial)["size"] == "1024x1536"
    body = second[1]["json"]
    if backup == "openai_image":
        assert body["size"] == "1024x1792"
    elif backup == "xai_image":
        assert body["aspect_ratio"] == "16:9" and "size" not in body
    elif backup == "gemini_official":
        assert body["generationConfig"]["imageConfig"]["aspectRatio"] == "3:4"
    else:
        assert body["parameters"]["size"] == "3:4"
    first, last = plugin.store.task_detail(task.id)["timeline"]
    assert "quality" in first["error"] and last["trigger"] == "fallback" and not last["error"]
