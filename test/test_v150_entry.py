"""v1.5.0 entry → scheduler → provider HTTP stub → outbound message regressions.

The AstrBot boundary is a scoped stub, not an import from the running host.
The store, reference handling, scheduler, adapters and result delivery are real.
"""
from __future__ import annotations

import asyncio
import base64
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from functools import wraps
import importlib
import io
import logging
from pathlib import Path
import socket
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image as PILImage


UMO = "inst1:GroupMessage:g1"
OTHER_UMO = "inst2:GroupMessage:g2"
HOST = "会话角色"
GUEST = "来客"
OTHER = "路人"
HOST_PROMPT = "SESSION_VOICE 原会话口吻"
OTHER_PROMPT = "OTHER_SESSION_VOICE"
BASE = "https://imago-test.invalid/v1"


@dataclass
class At:
    qq: str


@dataclass
class Plain:
    text: str


@dataclass
class Image:
    file: str = ""
    url: str = ""
    data: bytes = b""

    @classmethod
    def fromBytes(cls, data):
        return cls(data=data)

    @classmethod
    def fromFileSystem(cls, path):
        return cls(file=path)

    @classmethod
    def fromURL(cls, url):
        return cls(url=url)


class MessageType(str, Enum):
    GROUP_MESSAGE = "GroupMessage"


@dataclass
class MessageSession:
    platform_id: str
    message_type: MessageType
    session_id: str

    @classmethod
    def from_str(cls, value):
        platform, message_type, session_id = value.split(":", 2)
        return cls(platform, MessageType(message_type), session_id)


class DecoratingEvent:
    def __init__(self, **fields):
        vars(self).update(fields)

    def is_stopped(self):
        return False

    def set_result(self, result):
        self.result = result

    def get_result(self):
        return self.result


@dataclass
class MessageChain:
    chain: list

    def set_result_content_type(self, value):
        self.content_type = value


class EventType(Enum):
    OnDecoratingResultEvent = 1
    OnAfterMessageSentEvent = 2


def _decorator(*args, **kwargs):
    return lambda func: func


def _group(*args, **kwargs):
    def decorate(func):
        func.command = _decorator
        func.group = _group
        return func
    return decorate


@pytest.fixture
def app(monkeypatch):
    """Keep stubs and plugin imports private even in a mixed full-suite run."""
    def network_forbidden(*args, **kwargs):
        raise AssertionError("this suite must not use real networking")

    monkeypatch.setattr(socket, "getaddrinfo", network_forbidden)
    monkeypatch.setattr(socket, "create_connection", network_forbidden)
    from astrbot.api import provider, web
    # Package/module attributes also need isolation if another test collected real AstrBot.
    for name in list(sys.modules):
        if name == "astrbot" or name.startswith("astrbot."):
            monkeypatch.delitem(sys.modules, name)

    def module(name, **attrs):
        result = ModuleType(name)
        result.__path__ = []
        vars(result).update(attrs)
        monkeypatch.setitem(sys.modules, name, result)
        parent, _, child = name.rpartition(".")
        if parent:
            setattr(sys.modules[parent], child, result)
        return result

    module("astrbot")
    module("astrbot.api", logger=logging.getLogger("imago.entry-test"))
    monkeypatch.setitem(sys.modules, "astrbot.api.web", web)
    module("astrbot.api.event", AstrMessageEvent=DecoratingEvent, filter=SimpleNamespace(
        command_group=_group, command=_decorator, llm_tool=_decorator,
        on_llm_request=_decorator, permission_type=_decorator, PermissionType=SimpleNamespace(ADMIN=1),
    ))
    module("astrbot.api.message_components", At=At, Plain=Plain, Image=Image,
           Node=type("Node", (), {}), Nodes=type("Nodes", (), {}), File=type("File", (), {}))
    monkeypatch.setitem(sys.modules, "astrbot.api.provider", provider)
    module("astrbot.api.star", Context=object, Star=object, StarTools=object)
    module("astrbot.core")
    module("astrbot.core.message")
    module("astrbot.core.message.message_event_result", MessageChain=MessageChain,
           MessageEventResult=MessageChain, ResultContentType=SimpleNamespace(LLM_RESULT=1))
    module("astrbot.core.platform")
    module("astrbot.core.platform.astr_message_event", AstrMessageEvent=DecoratingEvent)
    module("astrbot.core.platform.astrbot_message", AstrBotMessage=SimpleNamespace,
           Group=SimpleNamespace, MessageMember=SimpleNamespace)
    module("astrbot.core.platform.message_session", MessageSession=MessageSession)
    module("astrbot.core.platform.message_type", MessageType=MessageType)
    module("astrbot.core.config")
    module("astrbot.core.config.runtime", current_message_config=ContextVar("message_config", default=None))
    module("astrbot.core.session_overrides", get_overrides=AsyncMock(return_value={}))
    module("astrbot.core.utils")
    module("astrbot.core.utils.quoted_message", extract_quoted_message_images=AsyncMock(return_value=[]),
           extract_quoted_message_text=AsyncMock(return_value=""))
    module("astrbot.core.star")
    module("astrbot.core.star.filter")
    module("astrbot.core.star.filter.command", GreedyStr=str)
    module("astrbot.core.star.star_handler", EventType=EventType, star_handlers_registry=SimpleNamespace(
        get_handlers_by_event_type=lambda *args, **kwargs: [],
    ))

    # A private namespace prevents main/active_send from being cached against these stubs.
    alias = "_imago_v150_entry_isolated"
    package = module(alias)
    package.__path__ = [str(Path(__file__).resolve().parents[1])]
    try:
        yield importlib.import_module(f"{alias}.main")
    finally:
        for name in list(sys.modules):
            if name.startswith(alias + "."):
                del sys.modules[name]


def _image_bytes(color, *, animated=False):
    buf = io.BytesIO()
    frame = PILImage.new("RGB", (32, 24), color)
    if animated:
        second = PILImage.new("RGB", (32, 24), "white")
        frame.save(buf, format="GIF", save_all=True, append_images=[second], duration=100, loop=0)
    else:
        frame.save(buf, format="PNG")
    return buf.getvalue()


def _data_url(data, mime="image/png"):
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


def _decode(url):
    return base64.b64decode(url.split(",", 1)[1], validate=True)


class Event:
    def __init__(self, *components):
        self.unified_msg_origin = UMO
        self.platform_meta = SimpleNamespace(id="inst1", name="aiocqhttp")
        self.session = SimpleNamespace(message_type=MessageType.GROUP_MESSAGE)
        self.message_obj = SimpleNamespace(
            sender=SimpleNamespace(user_id="1001", nickname="original"), type=MessageType.GROUP_MESSAGE,
            group_id="g1", self_id="bot", message_id="m1", message=list(components),
        )

    def get_sender_id(self):
        return self.message_obj.sender.user_id

    def get_platform_name(self):
        return self.platform_meta.name

    def get_messages(self):
        return self.message_obj.message

    def plain_result(self, text):
        return text

    def replace_route(self):
        self.unified_msg_origin = OTHER_UMO
        self.platform_meta = SimpleNamespace(id="inst2", name="aiocqhttp")
        self.message_obj.sender = SimpleNamespace(user_id="2002", nickname="replacement")
        self.message_obj.group_id = "g2"
        self.message_obj.message_id = "m2"


class Host:
    def __init__(self):
        self.personas = {HOST: SimpleNamespace(persona_id=HOST, prompt=HOST_PROMPT),
                         OTHER: SimpleNamespace(persona_id=OTHER, prompt=OTHER_PROMPT)}
        self.persona_manager = SimpleNamespace(
            personas_v3=list(self.personas.values()),
            resolve_selected_persona=AsyncMock(side_effect=self.resolve_selected_persona),
            get_persona_v3_by_id=self.personas.get,
        )
        self.conversation_manager = SimpleNamespace(get_curr_conversation_id=AsyncMock(return_value=None))
        self.get_current_chat_provider_id = AsyncMock(side_effect=lambda umo: f"chat-for-{umo}")
        self.llm_generate = AsyncMock(return_value=SimpleNamespace(completion_text="合成测试配文"))
        self.outbound = []
        self.disabled = False

    async def resolve_selected_persona(self, *, umo, platform_name):
        selected = self.get_config(umo)["agent"]["config"]["persona"]["persona_id"]
        return selected, self.personas.get(selected), False

    def get_config(self, umo=None):
        selected = "[%None]" if self.disabled else (HOST if umo == UMO else OTHER)
        return {"agent": {"runtime": "astrbot", "config": {"persona": {"persona_id": selected}}}}

    def get_platform_inst(self, platform_id):
        return SimpleNamespace(meta=lambda: SimpleNamespace(id=platform_id, name="aiocqhttp"))

    async def send_message(self, umo, chain):
        self.outbound.append((umo, list(chain.chain)))
        return True


class HttpStub:
    status = 200

    def __init__(self, response):
        self.response = response
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self, content_type=None):
        return self.response


def _mock_response(api_type, output, *, animated=False):
    result = _data_url(output, "image/gif" if animated else "image/png")
    if api_type == "openai_chat":
        return {"choices": [{"message": {"images": [{"url": result}]}}]}
    if api_type == "dashscope_multimodal":
        return {"output": {"choices": [{"message": {"content": [{"image": result}]}}]}}
    if api_type == "xai_image":
        return {"data": [{"url": result}]}
    raise AssertionError(f"unexpected test adapter: {api_type}")


@pytest.fixture
def make_plugin(app, tmp_path):
    def create(*, api_type="openai_chat", slots=0, max_companions=2, caption=False, animated=False):
        plugin = object.__new__(app.ImagoFusion)
        plugin.raw_config = {
            "providers": [{"id": "test-node", "api_type": api_type, "base_url": BASE,
                           "api_keys": ["SYNTHETIC_KEY"], "model": "mock-model", "reference_image_limit": slots}],
            "persona_config": {"max_companions": max_companions},
            "optimizer_config": {"enable_optimizer": False},
            "reference_compress_config": {"enable": False},
            "quota_config": {"enable_quota": True, "daily_quota_target": 5},
            "task_config": {"at_trigger_user": True, "llm_caption": caption, "llm_caption_pregen": False},
        }
        plugin.context = Host()
        plugin.store = app.PersonaStore(tmp_path / "store", lambda: 20 * 1024 * 1024)
        plugin.quota_store = app.QuotaStore(tmp_path / "store", plugin._quota_today)
        plugin.upscaler = plugin.enhancer = None
        output = _image_bytes("black", animated=animated)
        plugin.session = HttpStub(_mock_response(api_type, output, animated=animated))
        plugin.sender = app.ProactiveSender(plugin.context, plugin._decorate_error, plugin._debug)
        plugin.scheduler = app.TaskScheduler(
            lambda: app.load_config(plugin.raw_config), plugin.session, plugin._finish_task, app.logger,
        )
        plugin.store.set_summary(HOST, HOST_PROMPT, "会话角色外貌_唯一", manual=True)
        plugin.store.set_summary(OTHER, OTHER_PROMPT, "路人外貌_唯一", manual=True)
        plugin.store.create_local_persona(GUEST)
        return plugin, output
    return create


def _balance(plugin, user_id):
    policy = plugin.scheduler.config_getter().quota
    return plugin.quota_store.inspect(user_id, policy).quota


def _add_refs(plugin, name, *colors):
    persona_id = plugin.store.local_persona_id(name) if name == GUEST else name
    images = [_image_bytes(color) for color in colors]
    for data in images:
        plugin.store.add_reference(persona_id, data, "image/png")
    return images


async def _command(command):
    results = [result async for result in command]
    assert len(results) == 1, results
    return results[0]


async def _finish_one(plugin):
    entries = list(plugin.scheduler.tasks.values())
    assert len(entries) == 1, entries
    task, handle = entries[0]
    try:
        await asyncio.wait_for(handle, timeout=5)
    finally:
        await plugin.scheduler.close()
    assert task.state.value == "succeeded", (task.state, task.errors, task.runtime.get("attempt_errors"))
    return task


def _chat_request(plugin):
    [(url, kwargs)] = plugin.session.calls
    assert url == BASE + "/chat/completions"
    content = kwargs["json"]["messages"][0]["content"]
    return content[0]["text"], [_decode(item["image_url"]["url"]) for item in content[1:]]


def _async_test(func):
    @wraps(func)
    def run(*args, **kwargs):
        return asyncio.run(func(*args, **kwargs))
    return run


@_async_test
@pytest.mark.parametrize("entry", ["photo_command", "photo_shortcut"])
async def test_named_photo_and_current_only_shortcut(entry, make_plugin):
    plugin, _ = make_plugin()
    host_refs = _add_refs(plugin, HOST, "red")
    guest_refs = _add_refs(plugin, GUEST, "blue")
    _add_refs(plugin, OTHER, "green")
    reply = await _command(getattr(plugin, entry)(Event(), f"{GUEST} 在码头回头"))
    assert "正在" in reply, reply
    await _finish_one(plugin)
    prompt, refs = _chat_request(plugin)
    if entry == "photo_command":
        assert f"为「{GUEST}」" in reply
        assert GUEST not in prompt and "在码头回头" in prompt
        assert refs == guest_refs
        plugin.context.persona_manager.resolve_selected_persona.assert_not_awaited()
    else:
        assert f"当前人设「{HOST}」" in reply
        assert f"{GUEST} 在码头回头" in prompt
        assert refs == host_refs
        plugin.context.persona_manager.resolve_selected_persona.assert_awaited_once_with(umo=UMO, platform_name="aiocqhttp")


@_async_test
async def test_ref_upload_exact_local_target_has_own_gallery(make_plugin, tmp_path):
    plugin, _ = make_plugin()
    [host] = _add_refs(plugin, HOST, "red")
    [other] = _add_refs(plugin, OTHER, "green")
    incoming = tmp_path / "ref.png"
    image = _image_bytes("blue")
    incoming.write_bytes(image)
    reply = await _command(plugin.ref_upload(Event(Image.fromFileSystem(str(incoming))), GUEST))
    assert f"为「{GUEST}」上传 1 张" in reply, reply
    plugin.context.persona_manager.resolve_selected_persona.assert_not_awaited()

    def gallery(persona_id):
        scan = plugin.store.scan_references(persona_id)
        return [plugin.store.read_reference(persona_id, item["name"]) for item in scan.entries]

    assert gallery(plugin.store.local_persona_id(GUEST)) == [image]
    assert gallery(HOST) == [host]
    assert gallery(OTHER) == [other]
    assert incoming.read_bytes() == image
    assert not plugin.session.calls


@_async_test
@pytest.mark.parametrize("animated", [False, True], ids=["still-png", "animated-gif"])
async def test_named_photo_freezes_route_but_captions_in_session_voice(make_plugin, animated):
    plugin, output = make_plugin(caption=True, animated=animated)
    [guest] = _add_refs(plugin, GUEST, "blue")
    event = Event(At("9999"))
    entered, release = asyncio.Event(), asyncio.Event()
    # Block on a host lookup, not the handler or scheduler: the real entry must freeze before it.
    list_host_ids = plugin.list_persona_ids

    async def list_after_barrier():
        entered.set()
        await release.wait()
        return await list_host_ids()

    plugin.list_persona_ids = list_after_barrier
    pending = asyncio.create_task(_command(plugin.photo_command(event, f"{GUEST} 在舞台上")))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        event.replace_route()
        release.set()
        assert "正在" in await asyncio.wait_for(pending, timeout=2)
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
    task = await _finish_one(plugin)
    assert (task.umo, task.owner_user_id, task.bot_instance_id) == (UMO, "1001", "inst1")
    assert _balance(plugin, "1001") == 4 and _balance(plugin, "2002") == 5
    assert _chat_request(plugin)[1] == [guest]
    [(destination, chain)] = plugin.context.outbound
    assert destination == UMO
    assert [type(item) for item in chain] == [At, Plain, Image]
    assert chain[0].qq == "1001" and chain[1].text == "合成测试配文"
    assert chain[2].data == output
    plugin.context.get_current_chat_provider_id.assert_awaited_once_with(UMO)
    plugin.context.persona_manager.resolve_selected_persona.assert_awaited_once_with(umo=UMO, platform_name="aiocqhttp")
    plugin.context.llm_generate.assert_awaited_once()
    system = plugin.context.llm_generate.call_args.kwargs["system_prompt"]
    assert HOST_PROMPT in system and OTHER_PROMPT not in system and f"本地角色：{GUEST}" not in system
    assert "不是说话人本人" in system
    expected = "本次有动图" if animated else "本次发送的是静态图片"
    opposite = "本次发送的是静态图片" if animated else "本次有动图"
    assert expected in system and opposite not in system


@_async_test
async def test_collage_routes_each_gallery_and_keeps_explicit_first(make_plugin, tmp_path):
    plugin, _ = make_plugin(slots=3)
    host = _add_refs(plugin, HOST, "red", "yellow")
    guest = _add_refs(plugin, GUEST, "blue", "purple")
    [other] = _add_refs(plugin, OTHER, "green")
    incoming = tmp_path / "explicit.png"
    explicit = _image_bytes("orange")
    incoming.write_bytes(explicit)
    reply = await plugin.generate_fusion_persona_image(
        Event(Image.fromFileSystem(str(incoming))), "在码头合照", companions=GUEST,
    )
    assert "已创建" in reply, reply
    await _finish_one(plugin)
    prompt, refs = _chat_request(plugin)
    assert "在码头合照" in prompt and GUEST in prompt and "会话角色外貌_唯一" in prompt
    assert refs[0] == explicit
    assert len(refs) == 3 and refs[1] in host and refs[2] in guest and other not in refs
    assert incoming.read_bytes() == explicit


@_async_test
@pytest.mark.parametrize("reason", ["persona-disabled", "collage-disabled", "node-capacity", "config-capacity"])
async def test_collage_rejects_unavailable_or_over_capacity_before_dispatch(reason, make_plugin):
    plugin, _ = make_plugin(slots=2 if reason == "node-capacity" else 0,
                            max_companions={"collage-disabled": 0, "config-capacity": 1}.get(reason, 2))
    plugin.raw_config.setdefault("task_config", {})["debug_mode"] = True
    plugin.context.disabled = reason == "persona-disabled"
    capacity = {"persona-disabled": 2, "collage-disabled": 0}.get(reason, 1)
    listing = await plugin.list_local_persona(Event())
    assert f"最多 {capacity} 名客串角色" in listing, listing
    companions = GUEST if reason in {"persona-disabled", "collage-disabled"} else f"{GUEST}，{OTHER}"
    reply = await plugin.generate_fusion_persona_image(Event(), "在码头合照", companions=companions)
    expected = "Persona 不存在" if reason == "persona-disabled" else f"最多允许 {capacity} 名客串角色"
    assert "未能创建" in reply and expected in reply, reply
    assert _balance(plugin, "1001") == 5
    assert not plugin.scheduler.tasks and not plugin.session.calls and not plugin.context.outbound


@_async_test
@pytest.mark.parametrize("api_type", ["openai_chat", "dashscope_multimodal", "xai_image"])
async def test_configured_adapter_routes_reference_and_delivers_mock_result(api_type, make_plugin, tmp_path):
    plugin, output = make_plugin(api_type=api_type)
    ref = _image_bytes("red")
    path = tmp_path / "source.png"
    path.write_bytes(ref)
    reply = await plugin.generate_fusion_image(
        Event(Image.fromFileSystem(str(path))), "沿用参考图，改成落日景色", size="1280x720",
    )
    assert "已创建" in reply, reply
    await _finish_one(plugin)
    [(url, kwargs)] = plugin.session.calls
    assert kwargs["headers"]["Authorization"] == "Bearer SYNTHETIC_KEY"
    body = kwargs["json"]
    assert body["model"] == "mock-model"
    if api_type == "openai_chat":
        assert url == BASE + "/chat/completions"
        assert "size" not in body
        text, refs = _chat_request(plugin)
        assert refs == [ref]
    elif api_type == "dashscope_multimodal":
        assert url == BASE
        assert body["parameters"]["size"] == "1280x720"
        image, message = body["input"]["messages"][0]["content"]
        assert _decode(image["image"]) == ref
        text = message["text"]
    else:
        assert url == BASE + "/images/edits"
        assert body["aspect_ratio"] == "16:9" and _decode(body["image"]["url"]) == ref
        text = body["prompt"]
    assert "沿用参考图，改成落日景色" in text
    [(destination, chain)] = plugin.context.outbound
    assert destination == UMO
    assert [item.data for item in chain if isinstance(item, Image)] == [output]


@_async_test
async def test_collage_explicit_occupies_guest_slot_without_borrowing(make_plugin, tmp_path):
    plugin, _ = make_plugin(slots=2)
    [host] = _add_refs(plugin, HOST, "red")
    _add_refs(plugin, GUEST, "blue")
    _add_refs(plugin, OTHER, "green")
    incoming = tmp_path / "explicit.png"
    explicit = _image_bytes("orange")
    incoming.write_bytes(explicit)
    reply = await plugin.generate_fusion_persona_image(
        Event(Image.fromFileSystem(str(incoming))), "在码头合照", companions=GUEST,
    )
    assert "已创建" in reply, reply
    await _finish_one(plugin)
    prompt, refs = _chat_request(plugin)
    assert GUEST in prompt
    assert refs == [explicit, host]


@_async_test
async def test_pregen_caption_has_no_media_claim_before_result(make_plugin):
    plugin, _ = make_plugin(caption=True, animated=True)
    plugin.raw_config["task_config"]["llm_caption_pregen"] = True
    reply = await _command(plugin.photo_command(Event(), f"{GUEST} 在舞台上"))
    assert "正在" in reply, reply
    await _finish_one(plugin)
    plugin.context.llm_generate.assert_awaited_once()
    system = plugin.context.llm_generate.call_args.kwargs["system_prompt"]
    assert HOST_PROMPT in system and "不是说话人本人" in system
    assert "本次有动图" not in system and "本次发送的是静态图片" not in system


@_async_test
async def test_photo_matches_only_first_word_even_with_longer_names(make_plugin):
    plugin, _ = make_plugin()
    _add_refs(plugin, HOST, "red")
    guest = _add_refs(plugin, GUEST, "green")
    long_name = f"{GUEST} 二号"
    plugin.store.create_local_persona(long_name)
    only_long_match = _image_bytes("blue")
    plugin.store.add_reference(plugin.store.local_persona_id(long_name), only_long_match, "image/png")
    reply = await _command(plugin.photo_command(Event(), f"{long_name} 在码头回头"))
    assert f"为「{GUEST}」" in reply, reply
    await _finish_one(plugin)
    prompt, refs = _chat_request(plugin)
    assert refs == guest and "二号 在码头回头" in prompt


@_async_test
@pytest.mark.parametrize("companion, expected", [
    (HOST, "客串角色不能与主角相同"),
    ("来容", "接近的名字：来客"),
])
async def test_collage_rejects_main_as_companion_and_suggests_typo(companion, expected, make_plugin):
    plugin, _ = make_plugin()
    plugin.raw_config.setdefault("task_config", {})["debug_mode"] = True
    reply = await plugin.generate_fusion_persona_image(Event(), "在码头合照", companions=companion)
    assert "未能创建" in reply and expected in reply, reply
    assert _balance(plugin, "1001") == 5
    assert not plugin.scheduler.tasks and not plugin.session.calls


@_async_test
async def test_status_and_quota_preview_do_not_write_and_delete_reports_real_debit(make_plugin):
    plugin, _ = make_plugin()
    event = Event()
    plugin.raw_config["quota_config"]["enable_daily_refresh"] = True
    quota_file = plugin.quota_store.path
    status = await _command(plugin.status_command(event))
    assert "当前没有" in status
    assert "剩余绘图额度：5" in await _command(plugin.quota_show(event))
    assert not quota_file.exists()
    result = await _command(plugin.quota_del(event, "ordinary-user", 20))
    assert "扣除额度 5；当前余额 0" in result
    assert "原余额不足" in result
    assert _balance(plugin, "ordinary-user") == 0


@pytest.mark.parametrize("text", ["EMPTY: no stable appearance", "能否补充角色的参考资料？", "无资料"])
def test_unsuitable_generated_summary_is_not_accepted(app, text):
    with pytest.raises(app.SummaryError, match="未返回可用外观描述"):
        app.ImagoFusion._checked_summary(text)
    complete = "浅茶色长发与深棕色眼睛，额前侧分，戴一副窄框眼镜。" * 30
    assert app.ImagoFusion._checked_summary(complete) == complete


def test_summary_rejection_notice_is_clipped_and_redacted(app):
    raw = 'EMPTY {"api_key":"SYNTHETIC_SECRET"} ' + "无相关资料" * 30
    with pytest.raises(app.SummaryError) as exc:
        app.ImagoFusion._checked_summary(raw)
    message = app.safe_creation_error_message(exc.value)
    assert "…" in message
    assert "SYNTHETIC_SECRET" not in message
