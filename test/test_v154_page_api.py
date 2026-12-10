"""HTTP boundary tests, with no real provider calls or filesystem fixtures."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from quart import Quart

from imago_fusion.integrations import web_api
from imago_fusion.integrations.playground import PlaygroundError


@pytest.fixture
def api():
    app = Quart(__name__)
    page = web_api.PageAPI(SimpleNamespace())
    operations = SimpleNamespace(preview_prompt=AsyncMock(), generate=AsyncMock())
    page._playground = operations
    app.add_url_rule('/playground/preview-prompt', view_func=page.preview_prompt, methods=['POST'])
    app.add_url_rule('/playground/generate', view_func=page.generate_playground, methods=['POST'])
    return app.test_client(), operations


def test_routes_keep_preview_and_generation_handlers_separate(api):
    client, operations = api
    preview = {'success': True, 'ok': True, 'final_prompt': 'fixture-outbound', 'layers': [],
               'reference_stats': {'count': 0, 'raw_kb': 0, 'estimated_kb': 0, 'compress_enabled': False}}
    operations.preview_prompt.return_value = preview
    operations.generate.return_value = {**preview, 'task_id': 'fixture-task'}

    async def verify():
        payload = {'mode': 't2i', 'prompt': 'fixture'}
        response = await client.post('/playground/preview-prompt', json=payload)
        assert response.status_code == 200
        assert await response.get_json() == preview
        operations.preview_prompt.assert_awaited_once_with(payload)
        operations.generate.assert_not_awaited()
        response = await client.post('/playground/generate', json=payload)
        assert response.status_code == 200
        assert (await response.get_json())['task_id'] == 'fixture-task'
        operations.generate.assert_awaited_once_with(payload)

    asyncio.run(verify())


@pytest.mark.parametrize('body', [b'{broken', b'[]', b'null'])
def test_invalid_json_never_enters_playground(api, body):
    client, operations = api

    async def verify():
        response = await client.post('/playground/generate', data=body)
        assert response.status_code == 400
        assert (await response.get_json())['error']['code'] == 'invalid_request'

    asyncio.run(verify())
    operations.generate.assert_not_awaited()


def test_limits_content_length_and_chunked_body_before_generation(api, monkeypatch):
    client, operations = api
    monkeypatch.setattr(web_api, 'PLAYGROUND_MAX_BODY_BYTES', 20)

    async def verify():
        response = await client.post('/playground/generate', data=b'x' * 21,
                                     headers={'Content-Length': '21'})
        assert response.status_code == 413
        assert (await response.get_json())['error']['code'] == 'body_too_large'
        async with client.request('/playground/generate', method='POST',
                                  headers={'Transfer-Encoding': 'chunked'}) as connection:
            await connection.send(b'x' * 10)
            await connection.send(b'x' * 11)
            await connection.send_complete()
        response = await connection.as_response()
        assert response.status_code == 413
        assert (await response.get_json())['error']['code'] == 'body_too_large'

    asyncio.run(verify())
    operations.generate.assert_not_awaited()


def test_public_task_error_and_generic_exception_keep_details_private(api):
    client, operations = api
    operations.generate.side_effect = PlaygroundError('节点无输出', 502, 'no_output', task_id='fixture-task')
    operations.preview_prompt.side_effect = RuntimeError('synthetic-private-credential')

    async def verify():
        response = await client.post('/playground/generate', json={})
        assert response.status_code == 502
        assert (await response.get_json())['error'] == {
            'message': '节点无输出', 'code': 'no_output', 'task_id': 'fixture-task',
        }
        response = await client.post('/playground/preview-prompt', json={})
        assert response.status_code == 500
        assert (await response.get_json())['error']['code'] == 'playground_failed'
        assert b'synthetic-private-credential' not in await response.get_data()

    asyncio.run(verify())
