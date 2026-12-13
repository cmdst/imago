"""HTTP boundary tests, with no real provider calls or filesystem fixtures."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from web_client import page_client

from imago_fusion.integrations import web_api
from imago_fusion.integrations.playground import PlaygroundError


@pytest.fixture
def api():
    page = web_api.PageAPI(SimpleNamespace())
    operations = SimpleNamespace(preview_prompt=AsyncMock(), generate=AsyncMock())
    page._playground = operations
    return page, operations


def test_routes_keep_preview_and_generation_handlers_separate(api):
    page, operations = api
    preview = {'success': True, 'ok': True, 'final_prompt': 'fixture-outbound', 'layers': [],
               'reference_stats': {'count': 0, 'raw_kb': 0, 'estimated_kb': 0, 'compress_enabled': False}}
    operations.preview_prompt.return_value = preview
    operations.generate.return_value = {**preview, 'task_id': 'fixture-task'}

    async def verify():
        async with page_client(page) as client:
            payload = {'mode': 't2i', 'prompt': 'fixture'}
            response = await client.post('/playground/preview-prompt', json=payload)
            assert response.status_code == 200
            assert response.json() == preview
            operations.preview_prompt.assert_awaited_once_with(payload)
            operations.generate.assert_not_awaited()
            response = await client.post('/playground/generate', json=payload)
            assert response.status_code == 200
            assert response.json()['task_id'] == 'fixture-task'
            operations.generate.assert_awaited_once_with(payload)

    asyncio.run(verify())


@pytest.mark.parametrize('body', [b'{broken', b'[]', b'null'])
def test_invalid_json_never_enters_playground(api, body):
    page, operations = api

    async def verify():
        async with page_client(page) as client:
            response = await client.post('/playground/generate', content=body)
            assert response.status_code == 400
            assert response.json()['error']['code'] == 'invalid_request'

    asyncio.run(verify())
    operations.generate.assert_not_awaited()


def test_limits_content_length_and_chunked_body_before_generation(api, monkeypatch):
    page, operations = api
    monkeypatch.setattr(web_api, 'PLAYGROUND_MAX_BODY_BYTES', 20)

    async def verify():
        async with page_client(page) as client:
            response = await client.post('/playground/generate', content=b'x' * 21,
                                         headers={'Content-Length': '21'})
            assert response.status_code == 413
            assert response.json()['error']['code'] == 'body_too_large'

            async def chunks():
                yield b'x' * 10
                yield b'x' * 11

            response = await client.post('/playground/generate', content=chunks())
            assert response.request.headers['Transfer-Encoding'] == 'chunked'
            assert 'Content-Length' not in response.request.headers
            assert response.status_code == 413
            assert response.json()['error']['code'] == 'body_too_large'

    asyncio.run(verify())
    operations.generate.assert_not_awaited()


def test_public_task_error_and_generic_exception_keep_details_private(api):
    page, operations = api
    operations.generate.side_effect = PlaygroundError('节点无输出', 502, 'no_output', task_id='fixture-task')
    operations.preview_prompt.side_effect = RuntimeError('synthetic-private-credential')

    async def verify():
        async with page_client(page) as client:
            response = await client.post('/playground/generate', json={})
            assert response.status_code == 502
            assert response.json()['error'] == {
                'message': '节点无输出', 'code': 'no_output', 'task_id': 'fixture-task',
            }
            response = await client.post('/playground/preview-prompt', json={})
            assert response.status_code == 500
            assert response.json()['error']['code'] == 'playground_failed'
            assert b'synthetic-private-credential' not in response.content

    asyncio.run(verify())
