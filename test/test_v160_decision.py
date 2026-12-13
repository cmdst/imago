"""Dual-track reference decisions through real AstrBot services and offline providers."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import threading
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

from imago_fusion.core.models import ImageInput, ReferenceDecisionConfig
from imago_fusion.integrations import reference_decision as decisions


@pytest.fixture
def host():
    # Defer SDK imports until the test runs: other suites install scoped module stubs.
    from astrbot.api import provider as sdk
    from astrbot.core.provider.decision import DecisionService
    from astrbot.core.star.context import Context

    native = Mock(spec=sdk.DecisionProvider)
    native.meta.return_value = sdk.ProviderMetaData(
        id="native", type="openai_decision", model="d1", provider_type=sdk.ProviderType.DECISION,
    )
    native.provider_config = {"modalities": ["image"]}  # Still not a vision provider!
    chat = Mock(spec=sdk.Provider)
    chat.meta.return_value = sdk.ProviderMetaData(id="chat/m", type="openai", model="m")
    chat.provider_config = {"modalities": ["text", "image"]}
    providers = {"native": native, "chat/m": chat, "other": NS(provider_config=chat.provider_config)}
    manager = NS(
        decision_provider_insts=[native], provider_insts=[chat],
        get_provider_by_id=AsyncMock(side_effect=providers.get),
        get_using_provider_async=AsyncMock(return_value=native),
    )
    context = NS(provider_manager=manager, decision=DecisionService(manager))
    context.llm_generate = AsyncMock(wraps=Context.llm_generate.__get__(context))
    context.get_all_providers = Context.get_all_providers.__get__(context)
    return NS(context=context, manager=manager, sdk=sdk, chat=chat, native=native, providers=providers)


def candidate(index=7, **changes):
    return {"index": index, "name": "private-filename.png", "tags": ["雨天", "背影"],
            "note": "蓝色衣服", "image": Mock(side_effect=AssertionError("unexpected read")), **changes}


def image(color="red"):
    with io.BytesIO() as buffer, Image.new("RGB", (720, 540), color) as frame:
        frame.save(buffer, "PNG")
        return ImageInput(buffer.getvalue(), "image/png", "private-filename.png")


def reply(*rows):
    return NS(role="assistant", completion_text=json.dumps({"selected": list(rows)}))


def run(host, rows, provider_id="", mode="tags", *, prompt="雨天", enable=True, limit=2):
    config = ReferenceDecisionConfig(enable=enable, mode=mode, provider_id=provider_id, max_dynamic=limit)
    return asyncio.run(decisions.select_references(host.context, config, prompt, rows))


def empty(status, mode="tags", fallback=False):
    return {"status": status, "mode": mode, "fallback": fallback, "selected": []}


def test_picker_combines_registries_without_exporting_configuration(host):
    bad = Mock()
    bad.meta.side_effect = ValueError("private error")
    duplicate = NS(meta=lambda: NS(id="native", model="different", type="chat"))
    other = NS(meta=lambda: NS(id="audio", model="m", type="tts", provider_type="text_to_speech"))
    host.manager.provider_insts.extend([host.chat, duplicate, bad, other])
    assert decisions.decision_providers(host.context) == [
        {"id": "native", "model": "d1", "type": "openai_decision"},
        {"id": "chat/m", "model": "m", "type": "openai"},
    ]
    assert decisions.decision_providers(NS()) == []
    assert decisions.decision_providers(NS(get_all_providers=lambda: [host.chat]))[0]["id"] == "chat/m"


def test_no_work_does_not_resolve_provider_or_read_image(host):
    row = candidate()
    assert run(host, [row], "chat/m", "vision", enable=False) == empty("disabled", "off")
    assert run(host, [], "chat/m", "vision") == empty("no_candidates", "vision")
    assert run(host, [row], "chat/m", "vision", prompt="  ") == empty("no_match", "vision")
    assert run(host, [candidate(tags=[], note="")]) == empty("no_match")
    row["image"].assert_not_called()
    host.manager.get_provider_by_id.assert_not_awaited()
    host.manager.get_using_provider_async.assert_not_awaited()
    host.context.llm_generate.assert_not_awaited()


def test_default_batches_only_json_with_real_boolean_questions_and_ranks(host):
    rows = [candidate(2), candidate(6, tags=[], note="下雨的街道"), candidate(9), candidate(1)]
    host.native.ask.return_value = {
        f"ref_{index}": host.sdk.DecisionBooleanAnswer(score)
        for index, score in [(1, 0.69), (9, 0.1), (6, 0.97), (2, 0.81)]
    }
    result = run(host, rows, prompt="雨天，API_KEY=synthetic-secret data:image/png;base64,AA==")
    host.manager.get_using_provider_async.assert_awaited_once_with(host.sdk.ProviderType.DECISION)
    host.native.ask.assert_awaited_once()
    questions, state = host.native.ask.await_args.args
    assert list(questions) == ["ref_2", "ref_6", "ref_9", "ref_1"]
    assert all(isinstance(q, host.sdk.DecisionBooleanQuestion) for q in questions.values())
    assert set(state) == {"prompt", "candidates"} and "雨天" in state["prompt"]
    assert state["candidates"] == [{k: r[k] for k in ("index", "tags", "note")} for r in rows]
    wire = json.dumps(state, ensure_ascii=False, allow_nan=False)
    assert all(token not in wire for token in ("synthetic-secret", "private-filename", "base64", "AA=="))
    assert result == {**empty("selected"), "selected": [
        {"index": 6, "tags": [], "reason": "候选描述与本轮需求相符"},
        {"index": 2, "tags": ["雨天"], "reason": "标签命中本轮需求"},
    ]}
    for row in rows:
        row["image"].assert_not_called()
    host.context.llm_generate.assert_not_awaited()


@pytest.mark.parametrize("provider_id", ["native", ""])
def test_native_vision_falls_back_without_thumbnails_and_never_pads(host, provider_id):
    row = candidate()
    host.native.ask.return_value = {"ref_7": host.sdk.DecisionBooleanAnswer(0.5)}
    assert run(host, [row], provider_id, "vision") == empty("no_match", "tags", True)
    host.native.ask.assert_awaited_once()
    if provider_id:
        host.manager.get_using_provider_async.assert_not_awaited()
    row["image"].assert_not_called()
    host.context.llm_generate.assert_not_awaited()


@pytest.mark.parametrize("provider_id", ["other", "unknown"])
def test_wrong_type_or_missing_explicit_id_cannot_reroute_to_default(host, provider_id):
    row = candidate()
    assert run(host, [row], provider_id, "vision") == empty("unavailable", "vision")
    host.native.ask.assert_not_awaited()
    host.context.llm_generate.assert_not_awaited()
    row["image"].assert_not_called()


@pytest.mark.parametrize("modalities", [None, [], ["text"], "image", ["IMAGE"]])
def test_vision_needs_explicit_image_modality(host, modalities):
    host.chat.provider_config = {} if modalities is None else {"modalities": modalities}
    host.chat.text_chat.return_value = reply({"index": 7, "score": 1})
    row = candidate()
    result = run(host, [row], "chat/m", "vision")
    assert result["fallback"] and result["mode"] == "tags" and result["status"] == "selected"
    row["image"].assert_not_called()
    host.chat.text_chat.assert_awaited_once()
    assert host.chat.text_chat.await_args.kwargs["image_urls"] == []
    host.native.ask.assert_not_awaited()


def test_chat_tags_never_open_images_deduplicate_and_ignore_free_form_fields(host):
    rows = [candidate(1), candidate(2), candidate(5)]
    host.chat.text_chat.return_value = reply(
        {"index": 1, "score": 0.7}, {"index": 2, "score": 0.9}, {"index": 5, "score": 0.5},
        {"index": 1, "score": 0.97, "reason": "API_KEY=do-not-copy", "tags": ["背影", "invented"]},
    )
    result = run(host, rows, "chat/m", limit=8)
    assert [row["index"] for row in result["selected"]] == [1, 2]
    assert result["selected"][0] == {"index": 1, "tags": ["雨天"], "reason": "标签命中本轮需求"}
    assert not result["fallback"]
    for row in rows:
        row["image"].assert_not_called()
    request = host.context.llm_generate.await_args.kwargs
    assert request["chat_provider_id"] == "chat/m" and request["image_urls"] == []
    assert json.loads(request["prompt"])["prompt"] == "雨天"
    assert "private-filename" not in str(request)


def test_vision_sends_ordered_jpeg_thumbnails_only_and_accepts_unlabelled_assets(host):
    threads = []

    def lazy():
        threads.append(threading.get_ident())
        return image()

    rows = [candidate(4, image=lazy), candidate(8, tags=[], note="", image=image("blue"))]
    host.chat.text_chat.return_value = reply({"index": 8, "score": 0.8})
    result = run(host, rows, "chat/m", "vision")
    assert result == {**empty("selected", "vision"), "selected": [
        {"index": 8, "tags": [], "reason": "画面与本轮需求相符"},
    ]}
    assert len(threads) == 1 and threads[0] != threading.get_ident()
    host.context.llm_generate.assert_awaited_once()
    request = host.chat.text_chat.await_args.kwargs
    assert "private-filename" not in str(request) and "base64" not in request["prompt"]
    assert [row["index"] for row in json.loads(request["prompt"])["candidates"]] == [4, 8]
    assert len(request["image_urls"]) == 2
    for channel, url in zip((0, 2), request["image_urls"]):
        assert url.startswith("data:image/jpeg;base64,")
        with Image.open(io.BytesIO(base64.b64decode(url.split(",")[1], validate=True))) as thumb:
            assert thumb.format == "JPEG" and max(thumb.size) < 720
            assert thumb.getpixel((0, 0))[channel] > 220


def test_successful_vision_no_match_is_final(host):
    host.chat.text_chat.return_value = reply()
    assert run(host, [candidate(image=image())], "chat/m", "vision") == empty("no_match", "vision")
    host.chat.text_chat.assert_awaited_once()


@pytest.mark.parametrize("error", [ValueError("sensitive error"), NS(completion_text="not json")])
def test_vision_error_retries_once_as_text_on_same_model(host, error, caplog):
    host.chat.text_chat.side_effect = [error, reply({"index": 7, "score": 1})]
    result = run(host, [candidate(image=image())], "chat/m", "vision")
    assert result["fallback"] and result["status"] == "selected" and result["mode"] == "tags"
    assert "sensitive error" not in str(result) + caplog.text
    first, second = host.context.llm_generate.await_args_list
    assert first.kwargs["chat_provider_id"] == second.kwargs["chat_provider_id"] == "chat/m"
    assert first.kwargs["image_urls"] and not second.kwargs["image_urls"]
    host.native.ask.assert_not_awaited()


def test_limits_and_corrupt_images_fall_back_before_any_vision_request(host, monkeypatch):
    host.chat.text_chat.return_value = reply()
    rows = [candidate(i) for i in range(21)]
    assert run(host, rows, "chat/m", "vision") == empty("no_match", "tags", True)
    for row in rows:
        row["image"].assert_not_called()
    for data in (b"bad", b""):
        row = candidate(image=ImageInput(data, "image/png"))
        assert run(host, [row], "chat/m", "vision") == empty("no_match", "tags", True)
    monkeypatch.setattr(decisions, "_MAX_VISION_BYTES", 1)
    assert run(host, [candidate(image=image())], "chat/m", "vision") == empty("no_match", "tags", True)
    assert all(not call.kwargs["image_urls"] for call in host.context.llm_generate.await_args_list)


def test_native_timeout_and_caller_cancel_are_distinct(host, monkeypatch):
    async def suspend(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(decisions, "_TOTAL_TIMEOUT", 0.01)
    host.native.ask.side_effect = suspend
    assert run(host, [candidate()]) == empty("unavailable")
    host.native.ask.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        run(host, [candidate()])


def test_vision_timeout_keeps_time_for_text(host, monkeypatch):
    async def generate(**kwargs):
        if kwargs["image_urls"]:
            await asyncio.Event().wait()
        return reply()

    monkeypatch.setattr(decisions, "_VISION_TIMEOUT", 0.05)
    host.chat.text_chat.side_effect = generate
    assert run(host, [candidate(image=image())], "chat/m", "vision") == empty("no_match", "tags", True)
    assert not host.chat.text_chat.await_args.kwargs["image_urls"]


def test_invalid_native_answers_fail_closed(host):
    invalid = [{}, {"ref_7": NS(probability=1)}]
    for score in (True, 1.1, "1", float("nan")):
        invalid.append({"ref_7": host.sdk.DecisionBooleanAnswer(score)})
    for answers in invalid:
        host.native.ask.return_value = answers
        assert run(host, [candidate()]) == empty("unavailable")


def test_ambiguous_or_partial_chat_reply_does_not_count_as_selection(host):
    text = reply({"index": 7, "score": 1}).completion_text
    for extra in ({"role": "err"}, {"is_chunk": True}, {"tools_call_name": ["dummy"]}):
        host.chat.text_chat.return_value = host.sdk.LLMResponse(**{"role": "assistant", **extra}, completion_text=text)
        assert run(host, [candidate()], "chat/m") == empty("unavailable")
    host.chat.text_chat.return_value = NS(completion_text='{"selected":[],"selected":[{"index":7,"score":1}]}')
    assert run(host, [candidate()], "chat/m") == empty("unavailable")


@pytest.mark.parametrize("entry", [None, {"index": 7}, {"index": 7, "score": "0.8"},
                                   {"index": 1000, "score": 1}, {"index": 7, "score": float("inf")},
                                   {"index": True, "score": 1}, {"index": 7, "score": False}])
def test_invalid_chat_answers_are_not_selections(host, entry):
    host.chat.text_chat.return_value = reply({"index": 7, "score": 1}, entry)
    assert run(host, [candidate(), candidate(1)], "chat/m") == empty("unavailable")


def test_bad_inputs_never_reach_host(host):
    for rows in (None, [None], [candidate(True)], [candidate(-1)], [candidate(), candidate()],
                 [candidate(tags="雨天")], [candidate(pinned=True)], [candidate(note="token=unsafe")],
                 [candidate(i) for i in range(401)]):
        assert run(host, rows, "chat/m") == empty("unavailable")
    for overrides in ({"limit": True}, {"limit": 9}, {"limit": 0}, {"enable": "false"},
                      {"mode": "unknown"}, {"prompt": None}, {"prompt": "a" * 16001}):
        assert run(host, [candidate()], "chat/m", **overrides) == empty("unavailable")
    host.manager.get_provider_by_id.assert_not_awaited()
    host.context.llm_generate.assert_not_awaited()
