"""Network retries for one reviewed image, with synthetic host and SDK failures only."""

from __future__ import annotations

import asyncio
import socket
import ssl
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import aiohttp
import httpx
import pytest
import test_v170_review
from imago_fusion.core.config import load_config
from imago_fusion.integrations import image_review as review
from test_v170_review import GROUP, check, reply, run

host = test_v170_review.host


def test_only_actual_retries_in_order_same_input_one_host_attempt(host, caplog):
    host.chat.text_chat.side_effect = [
        ConnectionResetError("provider-private https://fixture.invalid"),
        TimeoutError("private-body"),
        reply(safety=0, defects=0, semantics=0),
    ]
    result = run(host, network_retries=2)
    assert result["status"] == "passed" and result["action"] == "pass"
    assert result["network_retries"] == ["网络连接异常", "请求超时"]
    calls = host.chat.text_chat.await_args_list
    assert len(calls) == 3 and calls[0] == calls[1] == calls[2]
    assert calls[0].kwargs["request_max_retries"] == 1
    assert all(token not in repr(result) + caplog.text for token in ("private", "fixture.invalid", "base64"))


def _wrapped(cause, wrapper=None):
    error = wrapper or RuntimeError("provider-private")
    error.__cause__ = cause
    return error


def _gemini_error(code):
    from google.genai.errors import ClientError

    # The host raises this same wrapper for both rate limits and an invalid key.
    error = Exception("Gemini API rate limit reached or API key issue detected.")
    error.__context__ = ClientError(code, {"message": "provider-private"})
    return error


def test_retry_structured_host_errors_only(host, monkeypatch):
    import anthropic
    import openai
    from google.genai.errors import ServerError

    request = httpx.Request("POST", "https://fixture.invalid")
    limited = openai.RateLimitError("private", response=httpx.Response(429, request=request), body=None)
    upstream = httpx.HTTPStatusError("private", request=request, response=httpx.Response(502))
    errors = [
        (openai.APITimeoutError(request), "请求超时"),
        (anthropic.APIConnectionError(request=request), "网络连接异常"),
        (_wrapped(httpx.ReadTimeout("private"), openai.APIConnectionError(request=request)), "请求超时"),
        (_wrapped(limited), "审查服务限流"),
        (upstream, "审查服务暂不可用"),
        (httpx.RemoteProtocolError("private"), "网络连接异常"),
        (httpx.ConnectError("private"), "网络连接异常"),
        (aiohttp.ServerDisconnectedError(), "网络连接异常"),
        (aiohttp.ClientResponseError(None, (), status=408), "请求超时"),
        (aiohttp.ClientResponseError(None, (), status=500), "审查服务暂不可用"),
        (ServerError(529, {}), "审查服务暂不可用"),
        (_gemini_error(429), "审查服务限流"),
        (socket.gaierror(socket.EAI_AGAIN, "private"), "网络连接异常"),
    ]
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    for error, reason in errors:
        host.chat.text_chat.reset_mock()
        host.chat.text_chat.side_effect = [error, reply(safety=3, defects=0, semantics=0)]
        report = run(host, final_policy="warn")
        assert host.chat.text_chat.await_count == 2, type(error)
        assert report["network_retries"] == [reason]
        assert (report["status"], report["action"]) == ("rejected", "block")
    assert sleep.await_count == len(errors)
    assert all(0 < args.args[0] < 1 for args in sleep.await_args_list)


def test_no_retry_on_local_or_deterministic_errors(host, monkeypatch):
    import openai

    request = httpx.Request("POST", "https://fixture.invalid")
    permanent = openai.BadRequestError("private", response=httpx.Response(400, request=request), body=None)
    incidental = RuntimeError("429 timeout 503")
    incidental.__context__ = TimeoutError()
    business = RuntimeError("invalid image")
    business.code = 503
    errors = [
        ValueError("The model is not a VLM"), TypeError(), OSError(), PermissionError(),
        httpx.LocalProtocolError("private"), httpx.InvalidURL("private"),
        aiohttp.InvalidURL("private"), aiohttp.ServerFingerprintMismatch(b"", b"", "private", 443),
        socket.gaierror(socket.EAI_NONAME, "private"),
        aiohttp.ClientConnectorError(None, socket.gaierror(socket.EAI_NONAME, "private")),
        _wrapped(ssl.SSLCertVerificationError(), httpx.ConnectError("private")),
        _wrapped(httpx.UnsupportedProtocol("private"), openai.APIConnectionError(request=request)),
        _wrapped(TimeoutError(), permanent), _gemini_error(400), incidental, business,
        *[aiohttp.ClientResponseError(None, (), status=code) for code in (400, 401, 403, 404, 409, 422, 501, 505)],
    ]
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    for error in errors:
        host.chat.text_chat.reset_mock()
        host.chat.text_chat.side_effect = [error, reply(safety=0, defects=0, semantics=0)]
        result = run(host, network_retries=2)
        assert host.chat.text_chat.await_count == 1, type(error)
        assert result["status"] == "unavailable" and "network_retries" not in result
    sleep.assert_not_awaited()


@pytest.mark.parametrize("limit", [0, 1, 2])
def test_exhaustion_respects_budget_and_non_safety_policy(host, limit, monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    host.chat.text_chat.side_effect = TimeoutError("private")
    report = run(host, network_retries=limit, safety=False, final_policy="warn")
    assert report["status"] == "unavailable" and report["action"] == "warn"
    assert report["reason"] == "成图审查超时" and report["dimensions"] == {}
    assert report.get("network_retries", []) == ["请求超时"] * limit
    assert host.chat.text_chat.await_count == 1 + limit
    assert [call.args[0] for call in sleep.await_args_list] == [0.2, 0.4][:limit]


def test_invalid_reply_stops_even_with_retries_remaining(host, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    host.native.text_chat = AsyncMock(side_effect=[TimeoutError(), NS(completion_text="private")])
    report = run(host, provider_id="native", network_retries=2)
    assert report["status"] == "unavailable" and report["network_retries"] == ["请求超时"]
    assert "private" not in str(report)
    assert host.native.text_chat.await_count == 2
    assert all(call.kwargs["request_max_retries"] == 1 for call in host.native.text_chat.await_args_list)
    host.context.llm_generate.assert_not_awaited()


def test_preflight_not_retried_or_counted_and_model_never_switched(host, monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with monkeypatch.context() as patch:
        thumbnail = Mock(side_effect=TimeoutError())
        patch.setattr(review, "_thumbnail", thumbnail)
        assert run(host)["status"] == "unavailable"
        thumbnail.assert_called_once()
        sleep.assert_not_awaited()
        host.chat.text_chat.assert_not_awaited()
    replacement = Mock(spec=host.sdk.Provider)
    replacement.provider_config = host.chat.provider_config
    host.manager.get_provider_by_id.side_effect = [host.chat, host.chat, replacement]
    host.chat.text_chat.side_effect = ConnectionError()
    report = run(host)
    assert report["status"] == "unavailable" and "network_retries" not in report
    host.chat.text_chat.assert_awaited_once()
    replacement.text_chat.assert_not_awaited()
    sleep.assert_awaited_once()


def test_no_backoff_or_phantom_retry_when_time_is_short(host, monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    host.chat.text_chat.side_effect = TimeoutError()
    report = run(host, timeout=0.18)
    assert report["reason"] == "成图审查超时" and "network_retries" not in report
    host.chat.text_chat.assert_awaited_once()
    sleep.assert_not_awaited()


def test_attempt_timeout_resets_but_total_budget_includes_backoff(host):
    cfg = load_config({GROUP: {"enable": True, "network_retries": 2}})
    cfg = replace(cfg, image_review=replace(cfg.image_review, timeout_seconds=0.3))

    async def slow(**kwargs):
        if host.chat.text_chat.await_count == 1:
            await asyncio.Event().wait()
        await asyncio.sleep(0.18)
        return reply(safety=0, defects=0, semantics=0)

    host.chat.text_chat.side_effect = slow
    for budget, expected in ((2, "passed"), (0.59, "unavailable")):
        host.chat.text_chat.reset_mock()
        report = asyncio.run(review.review_image(host.context, cfg, host.path, "海边", index=2, timeout=budget))
        assert report["status"] == expected and report["network_retries"] == ["请求超时"]
        assert host.chat.text_chat.await_count == 2


@pytest.mark.parametrize("stage", ["sleep", "call", "late_success", "converted"])
def test_outer_cancellation_propagates(host, monkeypatch, stage):
    ready = asyncio.Event()

    async def stall(*args, **kwargs):
        ready.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if stage == "late_success":
                return reply(safety=0, defects=0, semantics=0)
            if stage == "converted":
                raise TimeoutError() from None
            raise

    if stage == "sleep":
        monkeypatch.setattr(asyncio, "sleep", stall)
        host.chat.text_chat.side_effect = ConnectionError()
    else:
        host.chat.text_chat.side_effect = stall

    async def exercise():
        task = asyncio.create_task(check(host))
        await ready.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(exercise(), 3))
    host.chat.text_chat.assert_awaited_once()
