"""In-process ASGI client using the official AstrBot plugin request context."""
from __future__ import annotations

import asyncio

import httpx
from astrbot.api.web import PluginRequest, bind_request_context
from starlette.requests import Request


def page_client(api):
    async def app(scope, receive, send):
        request = Request(scope, receive)
        params = {"subpath": request.url.path.removeprefix("/imago_fusion/")}
        with bind_request_context(PluginRequest(request, path_params=params, plugin_name="imago_fusion")):
            response = await api.dispatch(**params)
        await response(scope, receive, send)

    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://page.invalid/imago_fusion/", trust_env=False,
    )


def page_call(api, method, path, body=None, *, query=None):
    async def run():
        async with page_client(api) as client:
            response = await client.request(method, path, params=query, json=body)
            return response.status_code, response.json()

    return asyncio.run(run())
