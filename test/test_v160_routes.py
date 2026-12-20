"""v1.6.0: real AstrBot route registration/matching, ASGI input and Studio asset contracts."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from astrbot.api.web import PluginRequest, bind_request_context
from starlette.requests import Request

from imago_fusion.integrations import web_api
from test_v150_entry import GUEST, HOST, _add_refs, app, make_plugin
from test_v154_playground import bind_nodes, module
from web_client import page_call, page_client


# All new operations must stay behind the same host route and method order.
GET = {
    "prompts", "finished", "finished/thumbnail",
    "personas", "tasks", "tasks/detail", "task-image", "detail", "preview", "providers", "quotas",
    "settings", "playground/presets", "playground/presets/thumbnail",
}
POST = {
    "finished/add", "finished/update", "finished/auto-tag", "finished/delete", "models/test",
    "personas/create", "personas/delete", "providers/rename", "upload", "delete", "rebuild", "summary",
    "providers/primary", "providers/save", "providers/test", "providers/toggle", "quotas/save", "settings/save",
    "playground/preview-prompt", "playground/generate", "playground/presets/save", "playground/presets/delete",
    "references/update", "references/auto-tag", "playground/presets/auto-tag",
}
METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]


def test_host_registers_once_replaces_and_matches_every_subpath():
    from astrbot.core.star.context import Context
    from astrbot.dashboard.api.plugins import _match_registered_web_api

    # Exercise the real register method, never the class-level collection shared by the host.
    context = object.__new__(Context)
    context.registered_web_apis = []
    context.register_web_api = Mock(wraps=context.register_web_api)
    for calls in (1, 2):
        api = web_api.PageAPI(SimpleNamespace())
        api.register(context)
        assert context.register_web_api.call_count == calls
        [(route, handler, methods, description)] = context.registered_web_apis
        assert route == "/imago_fusion/<path:subpath>" and methods == METHODS and description
        assert handler == api.dispatch

    registered = context.registered_web_apis
    assert _match_registered_web_api(registered, "other/tasks", "GET") is None
    assert _match_registered_web_api(registered, "imago_fusionX/tasks", "GET") is None
    assert set(api._routes) == GET | POST

    async def verify():
        for path in GET | POST:
            expected = "GET" if path in GET else "POST"
            for method in METHODS:
                handler, params = _match_registered_web_api(registered, "imago_fusion/" + path, method)
                assert handler == api.dispatch and params == {"subpath": path}
                if method == expected:
                    assert api._routes[path][0] == method
                    continue
                request = Request({"type": "http", "path": "/imago_fusion/" + path, "method": method,
                                   "headers": [], "query_string": b""})
                with bind_request_context(PluginRequest(request, path_params=params)):
                    response = await handler(**params)
                assert response.status_code == 405 and response.headers["allow"] == expected
                assert json.loads(response.body)["error"]["code"] == "method_not_allowed"

    asyncio.run(verify())


def test_host_passes_captured_subpath_query_and_business_response():
    from astrbot.dashboard.api.plugins import _call_plugin_extension

    registry = []
    context = SimpleNamespace(
        register_web_api=lambda *args: registry.append(args), registered_web_apis=registry,
    )
    host = SimpleNamespace(state=SimpleNamespace(core_lifecycle=SimpleNamespace(star_context=context)))
    store = SimpleNamespace(task_detail=Mock(return_value={"name": "fixture"}))
    web_api.PageAPI(SimpleNamespace(store=store)).register(context)
    path = "imago_fusion/tasks/detail"
    request = Request({"type": "http", "app": host, "path": "/api/v1/plugins/extensions/" + path,
                       "method": "GET", "headers": [], "query_string": b"task_id=a%2Bb"})
    response = asyncio.run(_call_plugin_extension(path, request, "fixture"))
    assert response.status_code == 200
    assert json.loads(response.body) == {"success": True, "ok": True, "message": "ok", "task": {"name": "fixture"}}
    store.task_detail.assert_called_once_with("a+b")


@pytest.mark.parametrize("path", ["", "tasks/", "tasks//detail", "Tasks", "settings/get", "_character", "__dict__"])
def test_unknown_subpath_never_invokes_handler_or_parses_body(path):
    status, error = page_call(web_api.PageAPI(SimpleNamespace()), "POST", path, [])
    assert status == 404 and error["error"]["code"] == "route_not_found"
    assert error["ok"] is error["success"] is False and "data" not in error


def test_every_post_rejects_invalid_json_before_business_logic():
    async def verify():
        async with page_client(web_api.PageAPI(SimpleNamespace())) as client:
            for path in POST:
                for content in (b"{", b"null", b"[]", b'"text"', b'{"x":"\xff"}', b'{"x":NaN}',
                                b'{"x":-Infinity}', b'{"x":1e999}', b'{"nested":{"x":1,"x":2}}',
                                br'{"x":["\ud800"]}', br'{"\udfff":1}'):
                    response = await client.post(path, content=content)
                    assert response.status_code == 400, path
                    assert response.json()["error"]["code"] == "invalid_request"

    asyncio.run(verify())


def test_length_checked_before_read_and_before_decode(monkeypatch):
    monkeypatch.setattr(web_api, "MAX_JSON_BODY_BYTES", 8)
    api = web_api.PageAPI(SimpleNamespace())
    lengths = {"providers/save": 8, "providers/test": 8, "settings/save": 8,
               "playground/presets/delete": 4096, "playground/presets/auto-tag": 4096,
               "playground/presets/save": web_api.PLAYGROUND_MAX_BODY_BYTES,
               "upload": web_api.MAX_UPLOAD_BODY_BYTES, "playground/generate": web_api.PLAYGROUND_MAX_BODY_BYTES}

    async def unreadable():
        pytest.fail("oversize declared length must be rejected before reading")
        yield b""

    async def verify():
        async with page_client(api) as client:
            for path, limit in lengths.items():
                response = await client.post(path, content=unreadable(), headers={"Content-Length": str(limit + 1)})
                assert response.status_code == 413, path
                assert response.json()["error"]["code"] == "body_too_large"
            response = await client.post("providers/primary", content=b"!" * 9, headers={"Content-Length": "2"})
            assert response.status_code == 413 and response.json()["error"]["code"] == "body_too_large"
            response = await client.post("providers/primary", content=b"{}", headers={"Content-Length": "-1"})
            assert response.status_code == 400
            response = await client.post("references/auto-tag", content=b"{}      ")
            assert response.status_code == 400 and response.json()["message"] == "persona_id 无效"

    asyncio.run(verify())


@pytest.mark.parametrize("status,code", [(400, "invalid_request"), (413, "body_too_large")])
def test_body_read_failure_is_sanitized(status, code):
    from starlette.exceptions import HTTPException

    async def broken():
        raise HTTPException(status, "synthetic-private-detail")
        yield b""

    async def verify():
        async with page_client(web_api.PageAPI(SimpleNamespace())) as client:
            response = await client.post("providers/save", content=broken())
            assert response.status_code == status and response.json()["error"]["code"] == code
            assert "synthetic-private-detail" not in response.text

    asyncio.run(verify())


def test_detail_uses_effective_primary_and_updates_only_matching_local_asset(make_plugin):
    plugin, _ = make_plugin(slots=3)
    plugin.raw_config["template_override"] = True
    plugin.raw_config["providers"].insert(0, dict(plugin.raw_config["providers"][0], id="fallback", reference_image_limit=6))
    bind_nodes(plugin)
    plugin.bindings = plugin.scheduler.bindings
    plugin.store.set_primary_provider_id("test-node/model")
    _add_refs(plugin, GUEST, "blue")
    _add_refs(plugin, HOST, "blue")
    api = module(plugin, "integrations.web_api").PageAPI(plugin)

    def detail(name):
        status, data = page_call(api, "GET", "detail", query={"persona_id": name})
        assert status == 200 and "data" not in data
        return data

    local = detail(GUEST)
    assert local["primary_reference_limit"] == 3
    plugin.raw_config["providers"][1]["enabled"] = False
    assert detail(GUEST)["primary_reference_limit"] == 6
    name = local["references"][0]["name"]
    body = {"persona_id": GUEST, "filename": name}
    patch = {"pinned": True, "tags": ["蓝色"], "note": "背景"}
    status, result = page_call(api, "POST", "references/update", {**body, **patch})
    assert status == 200 and result["success"] and result["ok"] and "data" not in result
    assert result["reference"]["name"] == name
    assert page_call(api, "POST", "references/update", {**body, "pinned": False})[0] == 200
    assert detail(GUEST)["references"][0] == {**local["references"][0], **patch, "pinned": False}
    assert detail(HOST)["references"][0]["tags"] == []
    status, result = page_call(api, "POST", "references/auto-tag", body)
    assert status == 400 and result["error"]["code"] == "vision_not_configured"
    plugin.context.llm_generate.assert_not_awaited()


def test_asset_input_error_and_batch_scope(monkeypatch):
    plugin = SimpleNamespace(list_persona_ids=AsyncMock(return_value=["a"]), get_persona_prompt=AsyncMock(return_value=""),
                             store=SimpleNamespace(list_local_names=lambda: []))
    api = web_api.PageAPI(plugin)
    edit = AsyncMock(side_effect=web_api.AssetError("参考图已变化", 409, "changed"))
    tag = AsyncMock(return_value={"updated": [], "skipped": 0, "failed": 0, "remaining": 0})
    monkeypatch.setattr(web_api, "update_asset", edit)
    monkeypatch.setattr(web_api, "auto_tag", tag)
    base = {"persona_id": "a", "filename": "img.png"}
    for patch in ({}, {"patch": {"pinned": True}}, {"unexpected": 1}, {"pinned": 1}, {"tags": [42]}, {"note": None}):
        assert page_call(api, "POST", "references/update", {**base, **patch})[0] == 400
    for route, fields in (("references/update", {"pinned": True}), ("references/auto-tag", {})):
        for filename in (None, "", 1, "../other.png", "a\\b", ".."):
            assert page_call(api, "POST", route, {**base, **fields, "filename": filename})[0] == 400
        for persona, expected in (("local:a", 400), ("missing", 404)):
            assert page_call(api, "POST", route, {**base, **fields, "persona_id": persona})[0] == expected
    assert page_call(api, "POST", "references/auto-tag", {"persona_id": "a", "filenam": "x"})[0] == 400
    edit.assert_not_awaited()
    tag.assert_not_awaited()
    status, result = page_call(api, "POST", "references/update", {**base, "note": ""})
    edit.assert_awaited_once_with(plugin, "a", "img.png", {"note": ""})
    assert status == 409 and result["error"] == {"code": "changed", "message": "参考图已变化"}
    for fields in (base, {"persona_id": "a"}):
        status, result = page_call(api, "POST", "references/auto-tag", fields)
        tag.assert_awaited_with(plugin, "a", fields.get("filename"))
        assert status == 200 and result == {"success": True, "ok": True, "message": "ok", **tag.return_value}
    tag.side_effect = RuntimeError("synthetic-private-detail")
    status, result = page_call(api, "POST", "references/auto-tag", base)
    assert status == 500 and "synthetic-private-detail" not in str(result)
