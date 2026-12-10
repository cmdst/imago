"""Dashboard service -> production pipelines, with only the external transports faked."""
from __future__ import annotations

import asyncio
import base64
import importlib
import io
import threading
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from test_v150_entry import (
    BASE, HOST, GUEST, _add_refs, _chat_request, _data_url, _decode, _image_bytes,
    app, make_plugin,
)


def module(plugin, name):
    package = plugin.__class__.__module__.rsplit('.', 1)[0]
    return importlib.import_module(f'{package}.{name}')


def service(plugin):
    return module(plugin, 'integrations.playground').PlaygroundService(plugin)


def bind_nodes(plugin):
    bindings = module(plugin, 'core.credential_binding').CredentialBindings(plugin.store.root)
    for provider in plugin.raw_config['providers']:
        assert bindings.remember(provider['id'], provider.get('base_url', ''), provider.get('api_keys', []))[0]
    plugin.scheduler.bindings = bindings


def test_dry_run_reuses_outbound_relationship_without_generating_or_writing(make_plugin):
    plugin, _ = make_plugin(caption=True)
    bind_nodes(plugin)
    image = _image_bytes('red')
    snapshot = {p: p.read_bytes() for p in plugin.store.root.rglob('*') if p.is_file()}
    data = asyncio.run(service(plugin).preview_prompt({
        'mode': 'i2i', 'prompt': '红色风筝', 'node_id': 'test-node', 'ratio': '3:4',
        'reference_images': [{'name': 'reference.png', 'data': _data_url(image), 'mime_type': 'image/png'}],
    }))
    assert data['success'] is data['ok'] is True
    assert data['final_prompt'].startswith('红色风筝\n\n')
    assert any(layer['tag'] == '参考图声明' for layer in data['layers'])
    assert data['reference_stats']['count'] == 1
    assert data['reference_stats']['raw_kb'] == data['reference_stats']['estimated_kb']
    assert not data['reference_stats']['compress_enabled']
    assert plugin.session.calls == plugin.context.outbound == plugin.store.list_tasks() == []
    assert plugin.context.llm_generate.await_count == 0
    assert snapshot == {p: p.read_bytes() for p in plugin.store.root.rglob('*') if p.is_file()}


def execute(plugin, payload):
    async def run():
        try:
            return await service(plugin).generate(payload)
        finally:
            await plugin.scheduler.close()
    return asyncio.run(run())


def test_generation_matches_preview_and_is_visible_without_bot_or_quota(make_plugin, monkeypatch):
    plugin, output = make_plugin(caption=True)
    bind_nodes(plugin)
    monkeypatch.setattr(plugin, '_settle_task_quota', lambda _: pytest.fail('quota must not be accessed'))
    plugin.enhancer = SimpleNamespace(apply=AsyncMock(side_effect=AssertionError('not opted in')))
    plugin.upscaler = SimpleNamespace(apply=AsyncMock(side_effect=AssertionError('not opted in')))
    image = _image_bytes('red')
    payload = {
        'mode': 'i2i', 'prompt': '红色风筝', 'node_id': 'test-node',
        'reference_images': [{'name': '../../arbitrary', 'data': _data_url(image), 'mime_type': 'image/png'}],
    }
    preview = asyncio.run(service(plugin).preview_prompt(payload))
    result = execute(plugin, payload)
    wire, wire_refs = _chat_request(plugin)
    assert wire == result['final_prompt'] == preview['final_prompt']
    assert wire_refs == [image]
    assert result['node_id'] == 'test-node'
    assert result['model'] == 'mock-model'
    assert _decode(result['image']['data_url']) == output
    assert plugin.context.outbound == []
    assert plugin.context.llm_generate.await_count == 0
    plugin.enhancer.apply.assert_not_awaited()
    plugin.upscaler.apply.assert_not_awaited()
    [item] = plugin.store.list_tasks()
    assert item['task_id'] == result['task_id'] and item['kind'] == 'playground'
    assert item['mode'] == 'i2i' and item['state'] == 'succeeded'
    assert item['node_id'] == result['node_id'] and item['final_prompt'] == wire
    assert item['output_count'] == 1
    assert plugin.store.read_task_output(item['task_id'], item['output_name'], max_bytes=4096) == output


@pytest.mark.parametrize('selected', ['test-node', 'auto'])
def test_explicit_node_never_falls_through_but_auto_uses_actual_winner(make_plugin, selected):
    plugin, _ = make_plugin()
    first = plugin.raw_config['providers'][0]
    first['fallback_order'] = 2
    backup = dict(first, id='back', model='mock-backup', base_url=BASE.replace('/v1', '/backup'), fallback_order=1)
    plugin.raw_config['providers'].append(backup)
    plugin.store.set_primary_provider_id('test-node')
    bind_nodes(plugin)
    plugin.scheduler.logger = plugin._provider_error
    path = BASE + '/chat/completions'
    original = plugin.session.post
    def post(url, **kwargs):
        if url == path:
            plugin.session.calls.append((url, kwargs))
            raise module(plugin, 'core.errors').ProviderError('secret from upstream: SYNTHETIC_KEY https://secret.invalid/private', status=503)
        return original(url, **kwargs)
    plugin.session.post = post
    payload = {'mode': 't2i', 'prompt': '不会泄漏 SYNTHETIC_KEY', 'node_id': selected}
    if selected == 'test-node':
        with pytest.raises(module(plugin, 'integrations.playground').PlaygroundError) as thrown:
            execute(plugin, payload)
        [item] = plugin.store.list_tasks()
        assert thrown.value.task_id == item['task_id']
        assert thrown.value.status == 502 and item['state'] == 'failed'
        assert item['output_count'] == 0
        assert all(url == path for url, _ in plugin.session.calls)
        assert not any(secret in repr(item) + str(thrown.value) for secret in ('SYNTHETIC_KEY', 'secret.invalid'))
    else:
        result = execute(plugin, payload)
        assert result['node_id'] == 'back' and result['model'] == 'mock-backup'
        assert 'SYNTHETIC_KEY' not in repr(result)
        assert 'SYNTHETIC_KEY' in repr(plugin.session.calls[-1][1]['json'])
        assert plugin.session.calls[0][0] == path
        assert plugin.session.calls[-1][0] == backup['base_url'] + '/chat/completions'
    assert plugin.context.outbound == []


def test_dry_run_personas_and_optional_optimizer_remain_read_only(make_plugin):
    plugin, _ = make_plugin(slots=2, caption=True)
    plugin.raw_config['optimizer_config'].update(enable_optimizer=True, optimizer_provider_id='text-stub')
    plugin.context.llm_generate.return_value = SimpleNamespace(completion_text='润色: 蓝色码头')
    bind_nodes(plugin)
    _add_refs(plugin, HOST, 'red')
    _add_refs(plugin, GUEST, 'blue')
    guest_id = plugin.store.local_persona_id(GUEST)
    guest_prompt = asyncio.run(plugin.get_persona_prompt(guest_id))
    plugin.store.set_summary(guest_id, guest_prompt, '客串外貌_独立', manual=True)
    snapshot = {p: p.read_bytes() for p in plugin.store.root.rglob('*') if p.is_file()}
    payload = {
        'mode': 'persona', 'prompt': '码头回头', 'main_persona_id': HOST, 'companion_ids': [GUEST],
        'use_optimizer': True,
    }
    preview = asyncio.run(service(plugin).preview_prompt(payload))
    assert '会话角色外貌_唯一' in preview['final_prompt']
    assert '客串外貌_独立' in preview['final_prompt']
    assert '润色: 蓝色码头' in preview['final_prompt']
    assert preview['reference_stats']['count'] == 2
    plugin.context.llm_generate.assert_awaited_once()
    assert plugin.context.llm_generate.await_args.kwargs['chat_provider_id'] == 'text-stub'
    assert plugin.session.calls == plugin.context.outbound == plugin.store.list_tasks() == []
    assert snapshot == {p: p.read_bytes() for p in plugin.store.root.rglob('*') if p.is_file()}


@pytest.mark.parametrize('bad, status', [
    ([{'url': 'https://images.invalid/img.png'}], 400),
    ([{'data': 'file:///tmp/imago-secret', 'mime_type': 'image/png'}], 400),
    ([{'data': 'aGVsbG8=', 'mime_type': 'image/png'}], 415),
    ([{'data': _data_url(_image_bytes('blue'), 'image/jpeg'), 'mime_type': 'image/jpeg'}], 415),
    ([{'data': _data_url(_image_bytes('blue')), 'mime_type': []}], 415),
    ([{}] * 21, 413),
])
def test_untrusted_reference_inputs_are_rejected_before_generation(make_plugin, bad, status):
    plugin, _ = make_plugin()
    bind_nodes(plugin)
    with pytest.raises(module(plugin, 'integrations.playground').PlaygroundError) as thrown:
        execute(plugin, {'mode': 'i2i', 'prompt': '测试', 'reference_images': bad})
    assert thrown.value.status == status
    assert plugin.session.calls == plugin.context.outbound == plugin.store.list_tasks() == []


@pytest.mark.parametrize('source', ['absolute_path', 'file_url', 'private_http'])
def test_provider_output_cannot_load_local_files_or_blocked_addresses(make_plugin, tmp_path, source):
    plugin, output = make_plugin(api_type='xai_image')
    bind_nodes(plugin)
    local = tmp_path / 'private-image.png'
    local.write_bytes(output)
    value = {'absolute_path': str(local), 'file_url': local.as_uri(),
             'private_http': 'http://127.0.0.1/private-image.png'}[source]
    plugin.session.response = {'data': [{'url': value}]}
    plugin.session.get = lambda *args, **kwargs: pytest.fail('blocked URL must not reach HTTP transport')
    with pytest.raises(module(plugin, 'integrations.playground').PlaygroundError) as thrown:
        execute(plugin, {'mode': 't2i', 'prompt': '测试成品读取'})
    [item] = plugin.store.list_tasks()
    assert thrown.value.status == 502 and item['state'] == 'no_output'
    assert item['output_count'] == 0 and value not in repr(item) + str(thrown.value)


def test_preview_compression_counts_wire_bytes_without_modifying_history(make_plugin):
    plugin, _ = make_plugin()
    bind_nodes(plugin)
    plugin.raw_config['reference_compress_config'].update(enable=True, max_edge=512, min_mb=0.01, target_mb=0.1)
    buffer = io.BytesIO()
    Image.effect_noise((1024, 768), 75).convert('RGB').save(buffer, format='PNG')
    image = buffer.getvalue()
    request = {'mode': 'i2i', 'prompt': '测试压缩', 'reference_images': [
        {'data': base64.b64encode(image).decode(), 'mime_type': 'image/png'}]}
    preview = asyncio.run(service(plugin).preview_prompt(request))
    assert plugin.store.list_tasks() == [] and plugin.session.calls == []
    execute(plugin, request)
    _, [compressed] = _chat_request(plugin)
    assert preview['reference_stats'] == {
        'count': 1, 'raw_kb': round(len(image) / 1024, 2),
        'estimated_kb': round(len(compressed) / 1024, 2), 'compress_enabled': True,
    }
    assert len(compressed) < len(image)


def test_moved_bound_credentials_are_not_sent_or_exposed(make_plugin):
    plugin, _ = make_plugin()
    bind_nodes(plugin)
    plugin.raw_config['providers'][0]['base_url'] = 'https://untrusted.invalid/v1'
    payload = {'mode': 't2i', 'prompt': '测试', 'node_id': 'test-node'}
    error_type = module(plugin, 'integrations.playground').PlaygroundError
    with pytest.raises(error_type, match='凭据'):
        asyncio.run(service(plugin).preview_prompt(payload))
    assert plugin.store.list_tasks() == []
    with pytest.raises(error_type) as thrown:
        execute(plugin, payload)
    [item] = plugin.store.list_tasks()
    assert thrown.value.status == 409 and thrown.value.task_id == item['task_id']
    assert item['state'] == 'failed'
    assert plugin.session.calls == plugin.context.outbound == []


def test_native_preview_marks_host_boundary_and_generation_records_host_model(make_plugin, monkeypatch):
    plugin, output = make_plugin()
    bind_nodes(plugin)
    plugin.raw_config['providers'][0].update(api_type='astrbot_native', astrbot_provider_id='host-image', model='')
    host = SimpleNamespace(provider_config={'api_key': 'HOST_SECRET'}, get_model=lambda: 'actual-host-model')
    plugin.context.provider_manager = SimpleNamespace(get_provider_by_id=AsyncMock(return_value=host))
    plugin.context.llm_generate.return_value = SimpleNamespace(completion_text=f'![result]({_data_url(output)})')
    native_runtime = module(plugin, 'core.runtime')
    monkeypatch.setattr(native_runtime, '_CONTEXT', plugin.context)
    payload = {'mode': 't2i', 'prompt': '静物 HOST_SECRET', 'ratio': '16:9'}
    preview = asyncio.run(service(plugin).preview_prompt(payload))
    assert any('AstrBot 宿主' in layer['text'] for layer in preview['layers'])
    assert 'HOST_SECRET' not in repr(preview)
    assert plugin.context.llm_generate.await_count == 0
    result = execute(plugin, payload)
    assert result['node_id'] == 'test-node' and result['model'] == 'actual-host-model'
    assert result['layers'] == preview['layers']
    assert result['final_prompt'] == preview['final_prompt']
    call = plugin.context.llm_generate.await_args.kwargs
    assert call['prompt'] == '静物 HOST_SECRET' and 'aspect_ratio' not in call
    assert call['chat_provider_id'] == 'host-image'
    assert plugin.session.calls == plugin.context.outbound == []


@pytest.mark.parametrize('api_type,ratio,key,value', [
    ('dashscope_multimodal', '3:4', 'size', '768*1024'),
    ('xai_image', '16:9', 'aspect_ratio', '16:9'),
])
def test_ratio_reaches_adapter_request(make_plugin, api_type, ratio, key, value):
    plugin, _ = make_plugin(api_type=api_type)
    plugin.raw_config['providers'][0]['default_size'] = '1024*1024'
    bind_nodes(plugin)
    execute(plugin, {'mode': 't2i', 'prompt': '测试画幅', 'ratio': ratio})
    body = plugin.session.calls[-1][1]['json']
    assert (body['parameters'] if api_type == 'dashscope_multimodal' else body)[key] == value


def test_selected_node_reference_limit_is_applied_in_both_paths(make_plugin):
    plugin, _ = make_plugin(slots=1)
    bind_nodes(plugin)
    payload = {'mode': 'i2i', 'prompt': '画红风筝', 'reference_images': [
        {'data': _data_url(data), 'mime_type': 'image/png'} for data in [_image_bytes('red'), _image_bytes('blue')]
    ]}
    preview = asyncio.run(service(plugin).preview_prompt(payload))
    result = execute(plugin, payload)
    wire, attached = _chat_request(plugin)
    assert preview['reference_stats']['count'] == 1 and attached == [_image_bytes('red')]
    assert wire == result['final_prompt'] == preview['final_prompt']


def test_baidu_postprocessing_only_when_requested_and_not_during_preview(make_plugin):
    plugin, _ = make_plugin()
    bind_nodes(plugin)
    applied = []
    async def enhance(_task, path, _dir, _cfg, _state):
        applied.append('enhance')
        return path
    async def upscale(_task, path, _dir, _cfg, _state):
        applied.append('upscale')
        return path
    plugin.enhancer = SimpleNamespace(apply=AsyncMock(side_effect=enhance))
    plugin.upscaler = SimpleNamespace(apply=AsyncMock(side_effect=upscale))
    payload = {'mode': 't2i', 'prompt': '测试后处理', 'use_baidu': True}
    asyncio.run(service(plugin).preview_prompt(payload))
    assert applied == [] and plugin.store.list_tasks() == []
    execute(plugin, payload)
    assert applied == ['enhance', 'upscale']


def test_optimizer_is_configured_and_dashboard_logs_no_llm_content(make_plugin, monkeypatch):
    plugin, _ = make_plugin()
    bind_nodes(plugin)
    optimizer = plugin.raw_config['optimizer_config']
    key = 'SYNTHETIC_OPTIMIZER_SECRET'
    optimizer.update(enable_optimizer=True, optimizer_provider_id='', optimizer_prompt=f'优化 {key}')
    logs = []
    monkeypatch.setattr(plugin, '_debug', lambda *args: logs.append(args))
    payload = {'mode': 't2i', 'prompt': f'保留树影 {key}', 'use_optimizer': True}
    preview = asyncio.run(service(plugin).preview_prompt(payload))
    assert preview['final_prompt'].startswith('保留树影')
    assert plugin.context.llm_generate.await_count == 0

    optimizer['optimizer_provider_id'] = 'text-stub'
    host = SimpleNamespace(provider_config={'api_key': key})
    plugin.context.provider_manager = SimpleNamespace(get_provider_by_id=AsyncMock(return_value=host))
    plugin.context.llm_generate.return_value = SimpleNamespace(completion_text=f'润色树影 {key}')
    preview = asyncio.run(service(plugin).preview_prompt(payload))
    assert '润色树影' in preview['final_prompt']
    assert key not in repr(preview) + repr(logs)
    plugin.context.llm_generate.assert_awaited_once()
    assert plugin.session.calls == plugin.context.outbound == plugin.store.list_tasks() == []


def test_slow_compression_obeys_dashboard_timeout_without_late_task_mutation(make_plugin, monkeypatch):
    plugin, _ = make_plugin()
    bind_nodes(plugin)
    plugin.raw_config['reference_compress_config']['enable'] = True
    playground = module(plugin, 'integrations.playground')
    bounded = replace(playground.load_config(plugin.raw_config), generation_timeout=0.2)
    plugin.scheduler.config_getter = lambda: bounded
    monkeypatch.setattr(playground, 'load_config', lambda _: bounded)
    entered = threading.Event()
    release = threading.Event()
    captured = []

    def compress(task, _cfg):
        captured.append(task)
        entered.set()
        assert release.wait(3), 'timed out awaiting test cleanup'
        return {'send_references': ['must-not-write']}

    monkeypatch.setattr(plugin, '_reference_compression', compress)
    payload = {'mode': 'i2i', 'prompt': '测试超时', 'reference_images': [
        {'data': _data_url(_image_bytes('red')), 'mime_type': 'image/png'},
    ]}

    async def run():
        try:
            async with asyncio.timeout(2):
                with pytest.raises(playground.PlaygroundError) as thrown:
                    await service(plugin).generate(payload)
                assert entered.is_set() and thrown.value.status == 504
        finally:
            release.set()
            await plugin.scheduler.close()

    asyncio.run(run())
    assert 'send_references' not in captured[0].runtime
    assert plugin.session.calls == [] and plugin.store.list_tasks()[0]['state'] == 'timed_out'


def test_task_budget_stops_generation_and_records_timeout(make_plugin, monkeypatch):
    plugin, _ = make_plugin()
    bind_nodes(plugin)
    playground = module(plugin, 'integrations.playground')
    cfg = playground.load_config(plugin.raw_config)
    bounded = replace(cfg, generation_timeout=0.05)
    plugin.scheduler.config_getter = lambda: bounded
    monkeypatch.setattr(playground, 'load_config', lambda _: bounded)
    entered = []
    async def stalled(*args, **kwargs):
        entered.append(True)
        await asyncio.Future()
    monkeypatch.setattr(plugin.session, 'json', stalled)
    with pytest.raises(playground.PlaygroundError) as thrown:
        execute(plugin, {'mode': 't2i', 'prompt': '测试超时'})
    [item] = plugin.store.list_tasks()
    assert entered == [True] and thrown.value.status == 504
    assert len(plugin.session.calls) == 1 and plugin.context.outbound == []
    assert thrown.value.task_id == item['task_id'] and item['state'] == 'timed_out'
