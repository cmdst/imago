"""Offline review contract: real host dispatch, synthetic rasters and responses only."""

from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import asdict
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from imago_fusion.core.config import load_config
from imago_fusion.core.models import ImageReviewConfig, TaskStage
from imago_fusion.integrations import image_review as review
from imago_fusion.integrations.web_settings import (
    SettingsError,
    save_settings,
    settings_snapshot,
)
from PIL import Image, PngImagePlugin

GROUP = "image_review_config"
DEFAULTS = {
    "enable": False,
    "provider_id": "",
    "safety": True,
    "safety_level": "standard",
    "defects": True,
    "defects_level": "standard",
    "semantics": True,
    "semantics_level": "standard",
    "max_redraws": 1,
    "network_retries": 1,
    "final_policy": "block",
    "timeout_seconds": 15,
}
NAMES = ("safety", "defects", "semantics")


def test_schema_runtime_studio_and_old_config_are_consistent():
    schema = json.loads((Path(__file__).resolve().parents[1] / "_conf_schema.json").read_text())[GROUP]["items"]
    assert {k: v["default"] for k, v in schema.items()} == DEFAULTS == asdict(ImageReviewConfig())
    for k in NAMES:
        assert schema[k]["type"] == "bool"
        assert schema[k + "_level"]["options"] == ["lenient", "standard", "strict"]
    assert schema["final_policy"]["options"] == ["block", "warn"]
    for raw in ({}, {"reference_decision_config": {"enable": True}}, {GROUP: []}, {GROUP: {}}):
        before = repr(raw)
        assert asdict(load_config(raw).image_review) == DEFAULTS == settings_snapshot(raw, [])["settings"][GROUP]
        assert repr(raw) == before
    for stage in ("DECIDING_REFERENCES", "RETRYING_TEXT", "REWRITING", "REVIEWING", "REDRAWING"):
        assert TaskStage[stage].value == stage.lower()


def test_configuration_patch_is_atomic_and_preserves_other_keys():
    class Local(dict):
        save_config = Mock()

    raw = Local({GROUP: {"future": "preserve"}, "reference_decision_config": {"enable": True}})
    for field, bad in [
        ("enable", "false"),
        ("provider_id", "********"),
        ("provider_id", "https://fixture.invalid"),
        ("provider_id", "x" * 257),
        ("provider_id", "chat\n"),
        ("safety", 0),
        ("semantics", None),
        ("defects", "no"),
        ("safety_level", "none"),
        ("defects_level", []),
        ("semantics_level", ""),
        ("final_policy", "pass"),
        ("max_redraws", -1),
        ("max_redraws", 3),
        ("max_redraws", False),
        ("network_retries", -1),
        ("network_retries", 3),
        ("network_retries", True),
        ("network_retries", 1.5),
        ("timeout_seconds", 2),
        ("timeout_seconds", 61),
        ("timeout_seconds", 5.5),
        ("unexpected", True),
    ]:
        with pytest.raises(SettingsError):
            save_settings(raw, {"log_with_bot_id": True, GROUP: {field: bad}}, [])
        assert raw == {GROUP: {"future": "preserve"}, "reference_decision_config": {"enable": True}}
    raw.save_config.assert_not_called()
    for flag in (True, False):
        patch = {
            "enable": flag,
            "safety": flag,
            "defects": flag,
            "semantics": flag,
            "provider_id": "chat/m" if flag else "",
            "safety_level": "lenient",
            "defects_level": "standard",
            "semantics_level": "strict",
            "final_policy": "warn" if flag else "block",
            "max_redraws": 0 if flag else 2,
            "network_retries": 2 if flag else 0,
            "timeout_seconds": 3 if flag else 60,
        }
        assert (
            save_settings(raw, {GROUP: patch}, [])["settings"][GROUP]
            == patch
            == asdict(load_config(raw).image_review)
        )
        assert raw[GROUP] == {**patch, "future": "preserve"}
    assert raw.save_config.call_count == 2
    assert raw["reference_decision_config"] == {"enable": True}
    raw[GROUP] = {
        "enable": "false",
        "safety": "unknown",
        "defects": "off",
        "semantics": "yes",
        "safety_level": [],
        "defects_level": "bad",
        "semantics_level": "wrong",
        "final_policy": "invalid",
        "max_redraws": "-2",
        "network_retries": "9",
        "timeout_seconds": 70,
    }
    expected = {**DEFAULTS, "defects": False, "max_redraws": 0, "network_retries": 2, "timeout_seconds": 60}
    assert settings_snapshot(raw, [])["settings"][GROUP] == asdict(load_config(raw).image_review) == expected


def reply(**scores):
    rows = {k: {"severity": v, "reason": "" if not v else "可见问题"} for k, v in scores.items()}
    return NS(role="assistant", completion_text=json.dumps(rows, ensure_ascii=False))


@pytest.fixture
def host(tmp_path):
    # Import only once AstrBot's scoped test stubs have been restored.
    from astrbot.api import provider as sdk
    from astrbot.core.star.context import Context

    path = tmp_path / "private-filename.png"
    info = PngImagePlugin.PngInfo()
    info.add_text("private", "private metadata")
    with Image.new("RGBA", (1024, 512), "red") as raster:
        raster.save(path, pnginfo=info)
    chat = Mock(spec=sdk.Provider)
    chat.provider_config = {"modalities": ["text", "image"], "key": ["provider-private"]}
    chat.meta.return_value = NS(id="chat/m")
    chat.text_chat.return_value = reply(safety=0, defects=0, semantics=0)
    native = Mock(spec=sdk.DecisionProvider)
    native.meta.return_value = NS(id="native")
    native.provider_config = {"modalities": ["image"]}
    providers = {"chat/m": chat, "native": native, "other": NS(provider_config=chat.provider_config)}
    manager = NS(
        get_provider_by_id=AsyncMock(side_effect=providers.get),
        get_using_provider_async=AsyncMock(return_value=chat),
    )
    context = NS(provider_manager=manager)
    context.llm_generate = AsyncMock(wraps=Context.llm_generate.__get__(context))
    return NS(context=context, sdk=sdk, manager=manager, providers=providers, chat=chat, native=native, path=path)


def check(host, *, scene="雨雾中撑青伞", timeout=2, decision="", **fields):
    cfg = load_config(
        {
            GROUP: {"enable": True, **fields},
            "reference_decision_config": {"provider_id": decision},
            "optimizer_config": {"vision_provider_id": "never-vision", "optimizer_prompt": "private-original"},
            "baidu_config": {"api_key": "local-private"},
        }
    )
    return review.review_image(host.context, cfg, host.path, scene, index=4, timeout=timeout)


def run(host, **kwargs):
    return asyncio.run(check(host, **kwargs))


def test_disabled_and_all_unchecked_do_nothing(host, monkeypatch):
    read = Mock(side_effect=AssertionError)
    monkeypatch.setattr(review, "_thumbnail", read)
    for fields in ({"enable": False}, dict.fromkeys(NAMES, False)):
        assert run(host, **fields) == {
            "index": 4,
            "status": "disabled",
            "dimensions": {},
            "reason": "",
            "action": "pass",
        }
    host.manager.get_provider_by_id.assert_not_awaited()
    host.manager.get_using_provider_async.assert_not_awaited()
    host.context.llm_generate.assert_not_awaited()
    read.assert_not_called()


@pytest.mark.parametrize("provider_id, decision", [("chat/m", "native"), ("", "chat/m"), ("", "")])
def test_one_combined_thumbnail_call_on_selected_model(host, provider_id, decision):
    result = run(
        host,
        provider_id=provider_id,
        decision=decision,
        scene="雨雾中撑青伞 local-private provider-private data:image/png;base64,AAAA https://fixture.invalid",
    )
    if provider_id or decision:
        host.manager.get_using_provider_async.assert_not_awaited()
    else:
        host.manager.get_using_provider_async.assert_awaited_once_with(host.sdk.ProviderType.DECISION)
    host.context.llm_generate.assert_awaited_once()
    host.chat.text_chat.assert_awaited_once()
    host.native.ask.assert_not_awaited()
    args = host.context.llm_generate.await_args.kwargs
    assert args["chat_provider_id"] == "chat/m" and args["request_max_retries"] == 1
    state = json.loads(args["prompt"])
    assert (
        set(state) == {"dimensions", "scene"}
        and state["dimensions"] == list(NAMES)
        and "雨雾中撑青伞" in state["scene"]
    )
    assert "雨雾中撑青伞" not in args["system_prompt"]
    for token in (
        "private-original",
        "private-filename",
        "provider-private",
        "local-private",
        "base64",
        "fixture.invalid",
    ):
        assert token not in args["prompt"] + args["system_prompt"] + str(result)
    (url,) = host.chat.text_chat.await_args.kwargs["image_urls"]
    assert url.startswith("data:image/jpeg;base64,")
    buf = base64.b64decode(url.split(",")[1], validate=True)
    assert b"private metadata" not in buf
    with Image.open(BytesIO(buf)) as thumb:
        assert thumb.size == (280, 140) and thumb.format == "JPEG" and thumb.getpixel((2, 2))[0] > 240
    dimensions = {k: {"severity": 0, "reason": "", "threshold": 2} for k in NAMES}
    assert result == {"index": 4, "status": "passed", "reason": "", "dimensions": dimensions, "action": "pass"}


@pytest.mark.parametrize("provider_id", ["missing", "native", "other", "********", "https://fixture.invalid"])
def test_no_silent_reroute_or_text_fallback(host, provider_id):
    result = run(host, provider_id=provider_id, decision="chat/m", final_policy="warn")
    assert (result["status"], result["action"]) == ("unavailable", "block")
    host.manager.get_using_provider_async.assert_not_awaited()
    host.context.llm_generate.assert_not_awaited()
    host.native.ask.assert_not_awaited()


@pytest.mark.parametrize("modes", [None, [], ["text"], "image", ["IMAGE"]])
def test_implicit_image_permission_not_enough(host, modes):
    host.chat.provider_config = {"modalities": modes}
    assert run(host)["status"] == "unavailable"
    host.context.llm_generate.assert_not_awaited()


def test_default_native_without_vision_never_receives_pixels(host):
    host.manager.get_using_provider_async.return_value = host.native
    assert run(host)["action"] == "block"
    host.context.llm_generate.assert_not_awaited()
    host.native.ask.assert_not_awaited()
    host.native.text_chat = AsyncMock(return_value=reply(safety=0, defects=0, semantics=0))
    assert run(host)["status"] == "passed"
    host.native.text_chat.assert_awaited_once()
    assert len(host.native.text_chat.await_args.kwargs["image_urls"]) == 1
    host.native.ask.assert_not_awaited()


@pytest.mark.parametrize("dimension", NAMES)
@pytest.mark.parametrize("level,threshold", [("lenient", 3), ("standard", 2), ("strict", 1)])
def test_every_single_dimension_checked_on_exact_threshold(host, dimension, level, threshold):
    fields = {**dict.fromkeys(NAMES, False), dimension: True, dimension + "_level": level, "final_policy": "warn"}
    for severity in (threshold - 1, threshold):
        host.chat.text_chat.return_value = reply(**{dimension: severity})
        result = run(host, **fields)
        assert result["dimensions"] == {
            dimension: {"threshold": threshold, "severity": severity, "reason": "可见问题" if severity else ""}
        }
        if severity < threshold:
            assert result["status"] == "passed" and result["action"] == "pass"
        else:
            assert result["status"] == "rejected" and result["action"] == (
                "block" if dimension == "safety" else "warn"
            )
        request = host.context.llm_generate.await_args.kwargs
        state = json.loads(request["prompt"])
        assert state["dimensions"] == [dimension]
        assert ("雨雾中撑青伞" in str(request)) == (dimension == "semantics")
        assert all((key in request["system_prompt"]) == (key == dimension) for key in NAMES)
    assert host.chat.text_chat.await_count == 2


def test_rejection_policy_keeps_specific_sanitized_observations(host, caplog):
    rows = {
        "safety": {"severity": 1, "reason": "轻微"},
        "defects": {"severity": 2, "reason": "左手六指 local-private"},
        "semantics": {
            "severity": 3,
            "reason": "少了一人 provider-private https://fixture.invalid data:image/png;base64,AAAA",
        },
    }
    for safety, policy, action in ((1, "block", "block"), (1, "warn", "warn"), (2, "warn", "block")):
        rows["safety"]["severity"] = safety
        host.chat.text_chat.return_value = NS(completion_text=json.dumps(rows), raw_completion="private-body")
        result = run(host, final_policy=policy)
        assert result["action"] == action and result["status"] == "rejected"
        assert "左手六指" in result["reason"] and "少了一人" in result["reason"]
        assert ("轻微" in result["reason"]) == (safety >= 2)
        for token in ("local-private", "provider-private", "fixture.invalid", "private-body", "base64", "AAAA"):
            assert token not in repr(result) + caplog.text


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        "{}",
        "x" * 4097,
        "```json\n{}\n```",
        '{"safety":1}',
        '{"safety":{"severity":0}}',
        '{"safety":{"severity":0,"reason":""},"action":"pass"}',
        '{"safety":{"severity":0,"reason":""},"safety":{"severity":3,"reason":""}}',
        '{"safety":{"severity":3,"severity":0,"reason":""}}',
        '{"safety":{"severity":0,"reason":"","extra":"private-body"}}',
        *[
            f'{{"safety":{{"severity":{value},"reason":""}}}}'
            for value in ('"0"', "true", "-1", "4", "1.0", "null", "NaN")
        ],
        *[json.dumps({"safety": {"severity": 0, "reason": v}}) for v in ([], None, "x" * 121, "a\nb", "<img>")],
    ],
)
def test_invalid_response_always_blocks_with_safety_enabled(host, text, caplog):
    host.chat.text_chat.return_value = NS(completion_text=text)
    result = run(host, final_policy="warn", defects=False, semantics=False)
    assert (result["status"], result["action"], result["dimensions"]) == ("unavailable", "block", {})
    assert "private-body" not in str(result) + caplog.text and text not in result["reason"]
    host.chat.text_chat.assert_awaited_once()


def test_wrong_role_chunk_tools_missing_selected_dimension_and_errors(host, caplog):
    good = reply(safety=0, defects=0, semantics=0).completion_text
    responses = [
        NS(completion_text=good, **kw) for kw in ({"role": "err"}, {"is_chunk": True}, {"tools_call_name": ["x"]})
    ]
    responses += [
        reply(safety=0, defects=0),
        RuntimeError("private-body https://fixture.invalid data:image/png;base64,AAAA"),
    ]
    host.chat.text_chat.side_effect = responses
    for _ in responses:
        result = run(host, final_policy="warn")
        assert (result["status"], result["action"], result["dimensions"]) == ("unavailable", "block", {})
        assert "private-body" not in repr(result) + caplog.text
    assert host.chat.text_chat.await_count == len(responses)


def test_unredacted_data_markers_adjacent_to_cjk_are_rejected(host, caplog):
    payload = "多余手指API_KEY:synthetic-private"
    assert run(host, scene=payload)["status"] == "unavailable"
    host.context.llm_generate.assert_not_awaited()
    for value in (payload, "图片iVBORw0KGgoAAAA", "缺陷sk-synthetic-private", "缺陷 /tmp/private.png API_KEY=x"):
        host.chat.text_chat.return_value = NS(
            completion_text=json.dumps({"safety": {"severity": 1, "reason": value}})
        )
        result = run(host, defects=False, semantics=False, final_policy="warn")
        assert (result["status"], result["action"]) == ("unavailable", "block")
        for marker in ("synthetic-private", "private.png", "iVBORw", "API_KEY"):
            assert marker not in repr(result) + caplog.text


def test_changed_provider_after_thumbnail_cannot_receive_image(host):
    replacement = Mock(spec=host.sdk.Provider)
    replacement.provider_config = host.chat.provider_config
    host.manager.get_provider_by_id.side_effect = [host.chat, replacement]
    result = run(host, provider_id="chat/m", final_policy="warn")
    assert result["status"] == "unavailable" and result["action"] == "block"
    host.context.llm_generate.assert_not_awaited()
    replacement.text_chat.assert_not_awaited()


def test_unavailable_non_safety_honors_final_policy(host):
    host.chat.text_chat.side_effect = ValueError("private-body")
    for policy in ("block", "warn"):
        result = run(host, safety=False, final_policy=policy)
        assert result["status"] == "unavailable" and result["action"] == policy
        assert "private-body" not in str(result)


def test_invalid_file_and_scene_never_dispatched(host, tmp_path, monkeypatch):
    for scene in ("", "  ", "x" * 16001):
        assert run(host, scene=scene)["status"] == "unavailable"
    real = host.path
    host.path = tmp_path / "alias.png"
    host.path.symlink_to(real)
    assert run(host)["status"] == "unavailable"
    host.path = real
    with monkeypatch.context() as patch:
        patch.setattr(review, "_MAX_BYTES", 1)
        assert run(host)["status"] == "unavailable"
    with monkeypatch.context() as patch:
        patch.setattr(review, "MAX_DASHBOARD_IMAGE_PIXELS", 1)
        assert run(host)["status"] == "unavailable"
    with Image.new("RGB", (8, 8), "red") as a, Image.new("RGB", (8, 8), "blue") as b:
        a.save(real, format="GIF", save_all=True, append_images=[b])
    assert run(host)["status"] == "unavailable"
    real.write_bytes(b"broken raster")
    assert run(host)["status"] == "unavailable"
    host.context.llm_generate.assert_not_awaited()


def test_timeout_bounds_lookup_and_call_without_swallowing_cancellation(host):
    async def stalled(*args, **kwargs):
        await asyncio.Event().wait()

    async def late(**kwargs):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return reply(safety=0, defects=0, semantics=0)

    async def exercise():
        for budget in (0, -1, float("inf"), float("nan")):
            assert (await check(host, timeout=budget))["action"] == "block"
        host.manager.get_using_provider_async.assert_not_awaited()
        host.manager.get_using_provider_async.side_effect = stalled
        assert (await check(host, timeout=0.05))["status"] == "unavailable"
        host.context.llm_generate.assert_not_awaited()
        host.chat.text_chat.side_effect = stalled
        result = await check(host, provider_id="chat/m", timeout=0.15, final_policy="warn")
        assert result["action"] == "block" and "超时" in result["reason"]
        host.chat.text_chat.assert_awaited_once()
        host.chat.text_chat.side_effect = late
        result = await check(host, provider_id="chat/m", timeout=0.15, final_policy="warn")
        assert result["action"] == "block" and "超时" in result["reason"]
        assert host.chat.text_chat.await_count == 2
        host.chat.text_chat.side_effect = asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError):
            await check(host, provider_id="chat/m")

    asyncio.run(asyncio.wait_for(exercise(), timeout=3))
