"""Offline request-boundary tests: real adapters, no sockets or generation services."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
from types import SimpleNamespace

import pytest

from imago_fusion.core import prompting, runtime
from imago_fusion.core.config import load_config
from imago_fusion.core.errors import ConfigurationError, ProviderError
from imago_fusion.core.models import (
    BaiduConfig, DrawTask, GenerationRequest, ImageInput, ProviderConfig,
    ReferenceFallbackConfig, RuntimeConfig,
)
from imago_fusion.services.scheduler import TaskScheduler


class Response:
    def __init__(self, status, payload):
        self.status, self.payload = status, payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def json(self, **_kwargs):
        return self.payload


class Session:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return next(self.responses)


def provider(protocol="custom_endpoint", **kwargs):
    values = dict(id="node-a", model="model12345678", api_type=protocol,
                  base_url="https://example.invalid/v1", api_keys=("synthetic-imago-key",),
                  timeout=80)
    values.update(kwargs)
    return ProviderConfig(**values)


def image(name):
    return ImageInput(name.encode(), "image/png", name + ".png")


def scheduler(config, session, hook, **kwargs):
    return TaskScheduler(lambda: config, session, lambda *_: None, lambda *_: None,
                         prompt_log=hook, **kwargs)


def run(instance, task):
    return asyncio.run(instance._generate(task, remaining=90))


def snapshot_parts(log):
    header_and_refs, prompt = log.split("\nPrompt:\n", 1)
    header, refs = header_and_refs.split("\n参考图: ", 1)
    return header, refs, prompt


def response(protocol):
    uri = "https://example.invalid/generated.png"
    payloads = {
        "openai_chat": {"choices": [{"message": {"content": f"![生成]({uri})"}}]},
        "gemini_official": {"candidates": [{"content": {"parts": [{"inlineData": {
            "data": "iVBORw0KGgo=", "mimeType": "image/png",
        }}]}}]},
        "dashscope_multimodal": {"output": {"choices": [{"message": {"content": [{"image": uri}]}}]}},
    }
    return Response(200, payloads.get(protocol, {"data": [{"url": uri}]}))


def wire_prompt_and_images(protocol, kwargs):
    if "data" in kwargs:  # multipart; inspect the in-memory form without serializing to wire.
        fields = kwargs["data"]._fields
        return next(value for meta, _, value in fields if meta["name"] == "prompt"), [
            value for meta, _, value in fields if meta["name"] in {"image", "image[]"}
        ]
    body = kwargs["json"]

    def decode(url):
        return base64.b64decode(url.split(",", 1)[1])

    if protocol == "custom_endpoint":
        return body["prompt"], [base64.b64decode(item["data"]) for item in body["references"]]
    if protocol == "openai_chat":
        content = body["messages"][0]["content"]
        return content[0]["text"], [decode(item["image_url"]["url"]) for item in content[1:]]
    if protocol == "gemini_official":
        parts = body["contents"][0]["parts"]
        return parts[0]["text"], [base64.b64decode(part["inlineData"]["data"]) for part in parts[1:]]
    if protocol == "dashscope_multimodal":
        content = body["input"]["messages"][0]["content"]
        return content[-1]["text"], [decode(item["image"]) for item in content[:-1]]
    return body["prompt"], [decode(item["url"]) for item in body["images"]]


@pytest.mark.parametrize("protocol,extra", [
    ("openai_image", {}), ("openai_chat", {}), ("gemini_official", {}),
    ("dashscope_multimodal", {}), ("custom_endpoint", {}),
    ("xai_image", {}), ("xai_image", {"edit_mode": "multipart"}),
])
def test_http_snapshot_matches_adapter_wire_after_crop_and_note(protocol, extra):
    model = "gemini-3-pro-image-preview-20251215-special-edition"
    task_id = "0123456789abcdef0123456789abcdef"
    config = RuntimeConfig(providers=(provider(protocol, model=model, reference_image_limit=3),), debug_mode=True)
    session = Session(response(protocol))
    logs = []
    char_text = "银发，绿瞳\n次行角色资料"
    optimized = prompting.compose_collage_prompt((("主角", char_text), ("客串", "橙色围巾")), "副脑已改写画面\n加一排树\n" + "完整" * 1100)
    task = DrawTask(task_id, "offline", GenerationRequest(optimized, extra_params=extra))
    task.runtime.update(
        send_references=[image("compressed-user")],
        send_persona_references=[image("compressed-a1"), image("compressed-b1"), image("cropped-c1")],
        persona_reference_groups=[("主角", 1), ("空库", 0), ("客串", 1), ("被裁剪", 1)],
    )
    task.request.references = [image("original-user")]

    def on_snapshot(observed_task, log):
        assert observed_task is task
        assert len(session.calls) == 1  # no early logging, adapter's POST already exists
        logs.append(log)

    assert run(scheduler(config, session, on_snapshot), task)
    (header, refs, prompt), = map(snapshot_parts, logs)
    assert header == f"出站 Prompt 快照 task={task_id} node=node-a model={model} protocol={protocol}"
    assert refs == "[用户图 1] [角色参考图 2: 主角] [角色参考图 3: 客串]"
    wire_prompt, wire_images = wire_prompt_and_images(protocol, session.calls[0][1])
    assert wire_images == [b"compressed-user", b"compressed-a1", b"compressed-b1"]
    assert prompt == wire_prompt
    assert char_text in prompt and "加一排树\n" + "完整" * 1100 in prompt
    assert prompting.COLLAGE_REFERENCE_MARKER in prompt
    assert "被裁剪" not in prompt and "compressed-user" not in logs[0]


def test_debug_default_off_no_snapshot_and_suppressed_before_any_dispatch():
    assert load_config({}).debug_mode is False
    assert RuntimeConfig(providers=()).debug_mode is False
    p = provider("dashscope_multimodal")
    session = Session(response(p.api_type))
    logs = []
    task = DrawTask("test", "offline", GenerationRequest("不得打印\n纯正文"))
    run(scheduler(RuntimeConfig(providers=(p,)), session, lambda *args: logs.append(args)), task)
    assert len(session.calls) == 1 and not logs

    config = RuntimeConfig(providers=(p,), debug_mode=True)
    rejected = SimpleNamespace(check=lambda _: (False, "host_changed"))
    uncalled = Session()
    with pytest.raises(ConfigurationError):
        run(scheduler(config, uncalled, lambda *args: logs.append(args), bindings=rejected), task)
    assert not uncalled.calls and not logs

    # DashScope can reject local input before session.post (actual validation/preprocessing).
    task.request.extra_params = {"seed": "not-an-integer"}
    with pytest.raises(ProviderError):
        run(scheduler(config, uncalled, lambda *args: logs.append(args)), task)
    assert not uncalled.calls and not logs


def test_text_fallback_retry_and_next_node_model_switch_have_distinct_wire_snapshots():
    a = provider(id="primary", model="first", reference_image_limit=4)
    b = provider(id="backup", model="second", available_models=("third",), reference_image_limit=2)
    config = RuntimeConfig(
        providers=(a, b), debug_mode=True, vision_provider_id="vision",
        reference_fallback=ReferenceFallbackConfig(enable=True, max_retries_per_node=2),
    )
    session = Session(
        Response(400, {"error": {"code": "image_unsupported", "message": "image input not supported"}}),
        Response(503, {"error": {"code": "busy"}}),
        Response(503, {"error": {"code": "busy"}}),
        Response(503, {"error": {"code": "busy"}}),
        response(b.api_type),
    )
    logs = []
    task = DrawTask("retry", "offline", GenerationRequest(
        "副脑内容\n组合结果", references=[image("user")],
    ), persona_id="local:本地姓名")
    task.runtime.update(original_user_prompt="用户原始描述", persona_references=[image("p1"), image("p2")])
    vision = []

    async def captioner(_task, _cfg, _prompt, images, **_):
        vision.append([img.data for img in images])
        return "实发用户图的摘要"

    instance = scheduler(config, session, lambda _, log: logs.append(log), captioner=captioner)
    assert run(instance, task)
    assert vision == [[b"user"]]
    assert len(logs) == len(session.calls) == 5
    parts = [snapshot_parts(log) for log in logs]
    assert [header.split(" node=")[1].split(" protocol=")[0] for header, _, _ in parts] == [
        "primary model=first", "primary model=first", "primary model=first", "backup model=second", "backup model=third",
    ]
    assert [refs for _, refs, _ in parts] == [
        "[用户图 1] [角色参考图 2: 本地姓名] [角色参考图 3: 本地姓名]",
        "无", "无", "[用户图 1] [角色参考图 2: 本地姓名]", "[用户图 1] [角色参考图 2: 本地姓名]",
    ]
    for (_header, _refs, prompt), (_url, kwargs) in zip(parts, session.calls):
        assert prompt == kwargs["json"]["prompt"]
    assert "副脑内容" in parts[0][2]
    assert "用户原始描述" in parts[1][2] and "实发用户图的摘要" in parts[1][2]
    assert parts[1][2] == parts[2][2] and "副脑内容" not in parts[1][2]
    assert not session.calls[1][1]["json"]["references"] and not session.calls[2][1]["json"]["references"]


@pytest.mark.parametrize("stream", [False, True])
def test_native_observes_real_subcalls_and_not_missing_provider(monkeypatch, stream):
    p = provider("astrbot_native", model="", api_keys=(), base_url="", stream=stream,
                 astrbot_provider_id="configured/native")
    config = RuntimeConfig(providers=(p,), debug_mode=True)
    calls = []
    outputs = []
    native_token = "native-key-opaque-value"

    class Native:
        provider_config = {
            "key": [native_token], "proxy": "socks5://native-user:native-pass@proxy.invalid",
            "api_base": "https://dev.invalid/?access_token=endpoint-native-secret",
            "custom_headers": {"X-Auth-Token": "native-header-secret"},
        }
        client = None

        @staticmethod
        def get_model():
            return "native-model12345678"

        async def text_chat_stream(self, **kwargs):
            calls.append(kwargs)
            yield outputs.pop(0)

    class Context:
        def __init__(self):
            self.provider = Native()
            self.provider_manager = self

        async def get_provider_by_id(self, _):
            return self.provider

        async def llm_generate(self, **kwargs):
            if self.provider is None:
                raise ValueError("provider not found")
            calls.append(kwargs)
            return outputs.pop(0)

    context = Context()
    monkeypatch.setattr(runtime, "context", lambda: context)
    task = DrawTask("native", "offline", GenerationRequest(
        f"调度正文\n{native_token} native-pass endpoint-native-secret native-header-secret",
        count=2, references=[image("native-image")],
    ))
    outputs.extend(SimpleNamespace(completion_text=f"![generated](https://example.invalid/{n}.png)",
                                   result_chain=None) for n in range(2))
    logs = []
    run(scheduler(config, None, lambda _, log: logs.append(log)), task)
    assert len(logs) == len(calls) == 2
    for log, kwargs in zip(logs, calls):
        header, refs, prompt = snapshot_parts(log)
        assert "model=native-model12345678 protocol=astrbot_native" in header
        suffix = "\n\n" + prompting.reference_relation_suffix(1, 0)
        assert refs == "[用户图 1]" and prompt == "调度正文\n" + " ".join(["<redacted>"] * 4) + suffix
        assert kwargs["prompt"] == task.request.prompt + suffix  # log projection is never sent
        assert kwargs["image_urls"] == ["data:image/png;base64,bmF0aXZlLWltYWdl"]
        assert kwargs["image_urls"][0] not in log

    context.provider = None
    logs.clear()
    with pytest.raises(ProviderError):
        run(scheduler(config, None, lambda _, log: logs.append(log)), task)
    assert not logs


def test_snapshot_redacts_known_values_urls_data_uri_and_opaque_bytes_without_altering_wire():
    p = provider("openai_image", api_keys=("key-current", "spare/K+ey"), enable_proxy=True)
    other = replace(p, id="some-other-node", enabled=False, api_keys=("other-key",),
                    base_url="https://endpoint.invalid/?access_token=endpoint-secret")
    config = RuntimeConfig(providers=(p, other), debug_mode=True, inject_reference_note=False,
                           baidu=BaiduConfig(api_key="baidu-api", secret_key="baidu-secret"),
                           proxy_url="socks5://proxy-user:proxy%40pw@proxy.invalid")
    multiline = (
        "画面 /a/b/file 1234567890 %s\n\n第二行不截断\n"
        "key-current spare%2FK%2Bey other-key endpoint-secret baidu-api baidu-secret proxy-user proxy@pw\n"
        "https://embedded:pass@host.invalid/?sig=url-secret //secondary:password@host.invalid/a\n"
        "standalone:unlabeled@host.invalid:443 data:application/octet-stream;base64,BASETOKEN_-==\n"
        "base64://AAAA AAABBBCCCDDDEEEFFFGGGHHHIIIJJJKKKLLL b'\\x89PNG\\r\\n'\n"
        "data:text/plain,part[unencoded-data-uri] https:\\/\\/escaped-user:escaped-pass@host.invalid\n"
        "Authorization: Basic ABCDEFGHIJKL\nProxy-Authorization: Basic PROXYB64\n"
        "x-api-key: arbitrary-key\nBearer generic-bearer\n尾行"
    )
    task = DrawTask("task", "offline", GenerationRequest(multiline))
    session = Session(response(p.api_type))
    logs = []
    assert run(scheduler(config, session, lambda _, log: logs.append(log)), task)
    assert session.calls[0][1]["json"]["prompt"] == multiline
    assert session.calls[0][1]["proxy"] == config.proxy_url
    header, refs, prompt = snapshot_parts(logs[0])
    assert refs == "无" and header.endswith("protocol=openai_image")
    for secret in (
        "key-current", "spare%2FK%2Bey", "other-key", "endpoint-secret", "baidu-api", "baidu-secret",
        "proxy-user", "proxy@pw", "embedded", "pass@", "url-secret", "secondary", "unlabeled",
        "BASETOKEN", "base64", "AAABBBCCCDDDEEEFFFGGGHHHIIIJJJKKKLLL", "\\x89PNG",
        "ABCDEFGHIJKL", "arbitrary-key", "generic-bearer",
    ):
        assert secret not in logs[0]
    assert prompt.startswith("画面 /a/b/file 1234567890 %s\n\n第二行不截断\n") and prompt.endswith("\n尾行")
