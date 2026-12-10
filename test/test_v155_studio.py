"""v1.5.5 cross-layer regressions using synthetic images and upstream responses."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from quart import Quart

from test_v150_entry import BASE, HOST, GUEST, _add_refs, _chat_request, _data_url, _image_bytes, app, make_plugin
from test_v154_playground import bind_nodes, execute, module, service


def reference(data):
    return {'data': _data_url(data), 'mime_type': 'image/png'}


@pytest.mark.parametrize('with_upload,inject,cap,expected_refs', [(False, True, 0, 2), (True, True, 0, 3), (True, True, 2, 2), (True, False, 0, 3)])
def test_persona_preview_generation_share_actual_reference_plan(make_plugin, with_upload, inject, cap, expected_refs):
    plugin, _ = make_plugin(slots=cap)
    plugin.raw_config['task_config']['inject_reference_note'] = inject
    bind_nodes(plugin)
    host = _add_refs(plugin, HOST, 'red')
    guest = _add_refs(plugin, GUEST, 'blue')
    guest_id = plugin.store.local_persona_id(GUEST)
    plugin.store.set_summary(guest_id, asyncio.run(plugin.get_persona_prompt(guest_id)), '客串外貌', manual=True)
    uploads = [_image_bytes('yellow')] if with_upload else []
    payload = {'mode': 'persona', 'prompt': '码头合照', 'main_persona_id': HOST, 'companion_ids': [GUEST],
               'reference_images': [reference(data) for data in uploads]}
    preview = asyncio.run(service(plugin).preview_prompt(payload))
    assert plugin.session.calls == plugin.store.list_tasks() == []
    result = execute(plugin, payload)
    prompt, attached = _chat_request(plugin)
    assert attached == (uploads + host + guest)[:expected_refs]
    assert result['reference_stats'] == preview['reference_stats']
    assert result['reference_stats']['count'] == expected_refs
    assert result['final_prompt'] == preview['final_prompt'] == prompt
    links = [layer for layer in result['layers'] if layer.get('kind') == 'reference_relation']
    assert links == [layer for layer in preview['layers'] if layer.get('kind') == 'reference_relation']
    if inject:
        assert len(links) == 1 and prompt.endswith('\n\n' + links[0]['text'])
    else:
        assert links == []


def test_preset_routes_validated_persisted_and_delete_is_exact(make_plugin):
    plugin, _ = make_plugin()
    api = module(plugin, 'integrations.web_api').PageAPI(plugin)
    quart = Quart(__name__)
    for path, method, handler in [('presets', 'GET', api.list_scene_presets), ('save', 'POST', api.save_scene_preset),
                                  ('delete', 'POST', api.delete_scene_preset)]:
        quart.add_url_rule('/' + path, path, handler, methods=[method])
    payload = {'name': '海边', 'prompt': '傍晚', 'mode': 'persona', 'ratio': '3:4', 'style_override': '',
               'main_persona_id': HOST, 'companion_ids': [GUEST]}

    async def verify():
        client = quart.test_client()
        async def send(path, body, expected):
            response = await client.post(path, json=body)
            assert response.status_code == expected
            return await response.get_json()
        initial = await client.get('/presets')
        assert (await initial.get_json())['presets'] == []
        assert not plugin.store.scene_presets.exists()
        await send('/save', {**payload, 'reference_images': []}, 400)
        await send('/save', {**payload, 'companion_ids': [HOST]}, 400)
        await send('/save', {**payload, 'mode': 't2i'}, 400)
        await send('/save', {**payload, 'ratio': '0:4'}, 400)
        await send('/save', {**payload, 'prompt': 'Bearer SYNTHETIC_KEY'}, 400)
        assert not plugin.store.scene_presets.exists()
        created = (await send('/save', payload, 200))['preset']
        assert {k: created[k] for k in payload} == payload
        other = type(plugin.store)(plugin.store.root)
        assert other.list_scene_presets() == [created]
        assert (await send('/save', {**created, 'name': '日落'}, 200))['preset']['id'] == created['id']
        assert other.list_scene_presets()[0]['name'] == '日落'
        await send('/delete', {'id': '../escape'}, 400)
        await send('/delete', {'id': created['id']}, 200)
        await send('/delete', {'id': created['id']}, 404)
        assert other.list_scene_presets() == []

    asyncio.run(verify())


@pytest.mark.parametrize('failure', [400, 'safety', 429, 503, 408, 'network', 'timeout'])
def test_softening_is_one_shot_and_never_runs_for_transient_errors(make_plugin, failure):
    plugin, _ = make_plugin()
    errors = module(plugin, 'core.errors')
    first = plugin.raw_config['providers'][0]
    backup = dict(first, id='backup', model='mock-backup', base_url=BASE.replace('/v1', '/backup'))
    plugin.raw_config['providers'].append(backup)
    plugin.store.set_primary_provider_id(first['id'])
    bind_nodes(plugin)
    plugin.raw_config['optimizer_config']['enable_optimizer'] = True
    # Neutral prompt optimization is a separate phase; inspect only the retry call.
    rewrite = AsyncMock(return_value='合规替代场景')
    plugin.scheduler.safety_rewriter = rewrite
    plugin.scheduler.logger = plugin._provider_error
    from aiohttp import ClientConnectionError
    real_post = plugin.session.post
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs['json']['messages'][0]['content']))
        if len(calls) == 1:
            untrusted = 'Authorization: Bearer SYNTHETIC_KEY https://sensitive.invalid/?token=raw'
            if failure == 'network':
                raise ClientConnectionError(untrusted)
            if failure == 'timeout':
                raise TimeoutError(untrusted)
            if failure == 'safety':
                raise errors.NoOutputError(untrusted, finish_reason='CONTENT_FILTER')
            raise errors.ProviderError(untrusted, status=failure, code='content_policy' if failure != 400 else '')
        return real_post(url, **kwargs)

    plugin.session.post = post
    payload = {'mode': 'i2i', 'prompt': '原始场景 SYNTHETIC_KEY', 'use_optimizer': True,
               'reference_images': [reference(_image_bytes('cyan'))]}
    data = execute(plugin, payload)
    assert len(calls) == 2
    detail = plugin.store.task_detail(data['task_id'])
    assert detail['outbound_prompt'] == data['final_prompt']
    assert 'SYNTHETIC_KEY' not in repr(detail)
    if failure in (400, 'safety'):
        rewrite.assert_awaited_once()
        args, kwargs = rewrite.await_args
        assert kwargs['attempt'] == 1
        assert kwargs['error_code'] == ('400' if failure == 400 else 'content_policy')
        assert all(marker not in repr(kwargs) + args[1] for marker in ('SYNTHETIC_KEY', 'sensitive.invalid', 'Authorization'))
        assert calls[0][0] == calls[1][0] and calls[0][1][1:] == calls[1][1][1:]
        assert data['final_prompt'].startswith('合规替代场景\n\n')
    else:
        rewrite.assert_not_awaited()
        assert calls[0][0] != calls[1][0] and data['node_id'] == 'backup'


def test_failed_tasks_persist_redacted_snapshot_and_deduplicate_wire_thumbnails(make_plugin):
    plugin, _ = make_plugin()
    bind_nodes(plugin)
    plugin.raw_config['optimizer_config']['enable_optimizer'] = True
    rewrite = AsyncMock(return_value='neutral retry')
    plugin.scheduler.safety_rewriter = rewrite
    buffer = io.BytesIO()
    Image.new('RGB', (640, 480), 'red').save(buffer, format='PNG')
    raw = buffer.getvalue()
    tasks = []

    async def run():
        plugin.session.status = 400
        plugin.session.response = {'error': {'message': 'Bearer SYNTHETIC_KEY', 'code': 'secret.invalid'}}
        try:
            for prompt in ('red SYNTHETIC_KEY', 'blue SYNTHETIC_KEY'):
                with pytest.raises(module(plugin, 'integrations.playground').PlaygroundError) as caught:
                    await service(plugin).generate({'mode': 'i2i', 'prompt': prompt, 'use_optimizer': True,
                                                    'reference_images': [reference(raw)]})
                tasks.append(caught.value.task_id)
        finally:
            await plugin.scheduler.close()

    asyncio.run(run())
    assert rewrite.await_count == 2 and len(plugin.session.calls) == 4
    digest = hashlib.sha256(raw).hexdigest()
    dirs = [item for item in plugin.store.task_cache.iterdir() if item.name.startswith('.')]
    [blob] = list(dirs[0].iterdir())
    assert blob.name == digest + '.jpg'
    with Image.open(blob) as image:
        assert image.format == 'JPEG' and image.size == (280, 210) and not image.getexif()
    for task_id in tasks:
        data = plugin.store.task_detail(task_id)
        assert data['outbound_prompt'].startswith('neutral retry')
        assert data['error_code'] == '400' and '拒绝' in data['error_message']
        assert data['reference_count'] == 1
        [thumb] = data['reference_thumbnails']
        assert thumb['sha256'] == digest and thumb['source'] == 'external'
        assert base64.b64decode(thumb['data_url'].partition(',')[2]) == blob.read_bytes()
        manifest = (plugin.store.task_dir(task_id) / 'task.json').read_text()
        assert all(s not in manifest for s in ('SYNTHETIC_KEY', 'secret.invalid', 'Authorization'))
    # Apply the existing byte-budget pruner; a protected live task keeps the shared blob.
    for task_id in tasks:
        (plugin.store.task_dir(task_id) / 'padding').write_bytes(b'\0' * (17 * 1024 * 1024))
    plugin.store.prune_task_cache(1, protected={tasks[1]})
    assert not plugin.store.task_dir(tasks[0]).exists() and blob.exists()
    plugin.store.prune_task_cache(1)
    assert not plugin.store.task_dir(tasks[1]).exists() and not blob.exists()
