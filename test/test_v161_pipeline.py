"""Regression: attachment bytes, prompt, preview and immutable receipt must agree."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from test_v150_entry import (
    Event, GUEST, HOST, _add_refs, _chat_request, _command, _data_url, _finish_one, _image_bytes,
    app, make_plugin,  # noqa: F401 - pytest fixtures
)
from test_v154_playground import bind_nodes, execute, module, service


def _setup(plugin, *, image=True, candidate=True, score=0.96, enable=True):
    from astrbot.api.provider import DecisionBooleanAnswer

    def choose(questions, *, state, provider_id):
        return {f"ref_{r['index']}": DecisionBooleanAnswer(score if r.get('kind') == 'scene' else 0.85)
                for r in state['candidates']}

    plugin.raw_config['reference_decision_config'] = {'enable': enable, 'max_dynamic': 1}
    plugin.context.decision = SimpleNamespace(ask=AsyncMock(side_effect=choose))
    fields = dict(name='海边', mode='persona', prompt='夕阳倒映', candidate=candidate,
                  main_persona_id='无关角色', ratio='1:2', tags=['海景'], note='勿带入原文')
    if image:
        fields['scene_image'] = module(plugin, 'core.models').ImageInput(_image_bytes('green'), 'image/png', 'scene.png')
    row = plugin.store.save_scene_preset('', fields)
    bind_nodes(plugin)
    return row


def _persona(plugin, name=HOST):
    _add_refs(plugin, name, 'red', 'blue')
    key = plugin.store.local_persona_id(name) if name == GUEST else name
    first, second = plugin.store.list_references(key)
    plugin.store.update_reference(key, first['name'], {'pinned': True})
    plugin.store.update_reference(key, second['name'], {'tags': ['礼服']})
    return [plugin.store.read_reference(key, r['name']) for r in (first, second)]


def _payload(external=False):
    data = {'mode': 'persona', 'main_persona_id': HOST, 'prompt': '海景礼服'}
    if external:
        data['reference_images'] = [{'data': _data_url(_image_bytes('purple')), 'mime_type': 'image/png'}]
    return data


def _roles(result):
    return [r['kind'] for r in result['reference_buckets']]


@pytest.mark.parametrize('external, skip, enabled, roles', [
    (False, True, True, ['identity', 'outfit', 'scene']),
    (True, True, True, ['external', 'identity']),
    (True, False, True, ['external', 'identity', 'outfit', 'scene']),
    (True, False, False, ['external', 'identity', 'outfit', 'scene']),
])
def test_preview_to_wire_to_history(make_plugin, monkeypatch, external, skip, enabled, roles):
    plugin, _ = make_plugin(slots=4)
    row = _setup(plugin)
    identity, outfit = _persona(plugin)
    if not skip:
        plugin.raw_config['reference_decision_config']['skip_with_external'] = False
    if external and skip:
        monkeypatch.setattr(plugin.store, 'list_scene_presets', Mock(side_effect=AssertionError('must not enumerate')))
    plugin.raw_config['task_config']['inject_reference_note'] = enabled
    payload = _payload(external)
    root = plugin.store.root
    before = {p: p.read_bytes() for p in root.rglob('*') if p.is_file()}
    preview = asyncio.run(service(plugin).preview_prompt(payload))
    assert before == {p: p.read_bytes() for p in root.rglob('*') if p.is_file()}
    assert plugin.session.calls == []
    result = execute(plugin, payload)
    prompt, wire = _chat_request(plugin)
    original = {'external': _image_bytes('purple'), 'identity': identity, 'outfit': outfit, 'scene': _image_bytes('green')}
    assert wire == [original[k] for k in roles]
    assert plugin.context.decision.ask.await_count == (0 if external and skip else 2)
    if not (external and skip):
        candidates = plugin.context.decision.ask.await_args.kwargs['state']['candidates']
        assert len(candidates) == 2 and candidates[-1]['kind'] == 'scene'
        assert not any(s in repr(candidates) for s in (row['image'], '无关角色', '1:2', 'base64'))
    assert prompt == result['final_prompt'] == preview['final_prompt']
    assert ('夕阳倒映' in prompt) == ('scene' in roles)
    assert '无关角色' not in prompt and '勿带入原文' not in prompt
    plugin.store.delete_scene_preset(row['id'])
    detail = plugin.store.task_detail(result['task_id'])
    assert detail['outbound_prompt'] == prompt
    assert [r['source'] for r in detail['reference_thumbnails']] == roles
    assert _roles(detail) == roles
    for field in ('reference_buckets', 'reference_relation', 'reference_decision'):
        assert preview[field] == result[field] == detail[field]
    relation = result['reference_relation']
    assert [r['first'] for r in detail['reference_buckets']] == list(range(1, len(roles) + 1))
    assert [r['text'] for r in preview['layers'] if r.get('kind') == 'reference_relation'] == ([relation] if enabled else [])
    if enabled:
        assert prompt.endswith(relation) and 'Ignore default clothing' in relation
        assert relation.count('Image(s)') == len(roles)
        if external:
            assert 'Use only the elements requested' in relation and 'three-view' in relation
            assert 'Use the source outfit' not in relation and 'Use the pose' not in relation
            assert ('defer to the dedicated outfit' in relation) == ('outfit' in roles)
        assert ('scene only' in relation) == ('scene' in roles)
        assert ('target outfit.' in relation and 'Copy the garments' in relation) == ('outfit' in roles)
    else:
        assert not relation and 'Image(s)' not in prompt


@pytest.mark.parametrize('image, candidate, score', [(True, True, 0.5), (True, False, 1.0), (False, True, 0.9)])
def test_plain_text_zero_hit_or_text_scene_without_attachments(make_plugin, image, candidate, score):
    plugin, _ = make_plugin()
    _setup(plugin, image=image, candidate=candidate, score=score)
    result = execute(plugin, {'mode': 't2i', 'prompt': '海边'})
    assert not result['reference_relation'] and not result['reference_buckets']
    assert result['reference_stats']['count'] == 0
    assert ('夕阳倒映' in result['final_prompt']) == (not image)
    assert plugin.context.decision.ask.await_count == int(candidate)
    if not image:
        assert result['reference_decision']['scene'] == dict(name='海边', manual=False, has_image=False, applied=True)
    else:
        assert 'scene' not in result['reference_decision']


@pytest.mark.parametrize('enable', [True, False])
def test_manual_scene_pins_image_without_reinserting_prompt_or_switching_role(make_plugin, enable):
    plugin, _ = make_plugin()
    row = _setup(plugin, enable=enable)
    payload = {'mode': 't2i', 'prompt': '自定画面', 'scene_preset_id': row['id'], 'scene_revision': row['image']}
    result = execute(plugin, payload)
    assert _chat_request(plugin)[1] == [_image_bytes('green')]
    assert '夕阳倒映' not in result['final_prompt'] and _roles(result) == ['scene']
    assert result['reference_decision']['scene']['manual']
    plugin.context.decision.ask.assert_not_awaited()


@pytest.mark.parametrize('revision', ['removed', 'changed', 'missing_file'])
def test_manual_invalid_revision_never_replaced_by_another_image(make_plugin, revision):
    plugin, _ = make_plugin()
    row = _setup(plugin)
    if revision == 'removed':
        plugin.store.delete_scene_preset(row['id'])
    elif revision == 'missing_file':
        (plugin.store.root / 'scene_images' / row['image']).unlink()
    else:
        row['image'] = 'stale'
    with pytest.raises(module(plugin, 'integrations.playground').PlaygroundError) as raised:
        asyncio.run(service(plugin).preview_prompt(dict(mode='t2i', prompt='海边', scene_preset_id=row['id'],
                                                        scene_revision=row['image'])))
    assert raised.value.status == 409
    plugin.context.decision.ask.assert_not_awaited()
    assert not plugin.session.calls


@pytest.mark.parametrize('score, third', [(0.7, 'outfit'), (0.95, 'scene')])
def test_node_rebudgeting_preserves_collage_roles_and_reuses_one_decision(make_plugin, score, third):
    plugin, _ = make_plugin(slots=2)
    _setup(plugin, score=score)
    _persona(plugin)
    _persona(plugin, GUEST)
    for slots in (3, 4):
        plugin.raw_config['providers'].append(dict(plugin.raw_config['providers'][0], id=str(slots), reference_image_limit=slots))
    bind_nodes(plugin)
    cfg = plugin.scheduler.config_getter()
    pg = service(plugin)

    async def prepare():
        body = dict(_payload(), companion_ids=[GUEST])
        task, main, others = await pg._task(body, cfg, dry_run=True)
        await pg._prepare(task, main, others, cfg, provider=cfg.providers[0])
        return task

    task = asyncio.run(prepare())
    small, mid, full = [plugin.scheduler._plan_attempt_request(task, node, cfg) for node in cfg.providers]
    assert small.total == 2 and '夕阳倒映' not in small.request.prompt and 'scene only' not in small.relation
    assert [r[0] for r in small.buckets] == ['identity', 'identity']
    assert 'Ignore default clothing' not in small.relation
    assert mid.total == 3 and third in _roles(mid.assignment(()))
    assert ('夕阳倒映' in mid.request.prompt) == (third == 'scene')
    assert full.buckets == (('identity', HOST, 1, 1), ('outfit', HOST, 2, 2), ('identity', GUEST, 3, 3), ('scene', '', 4, 4))
    assert 'Ignore default clothing' in full.relation and 'Keep each person' in full.relation
    assert full.as_record(node='wide', model='fixture')['scene_sent'] == 1
    plugin.context.decision.ask.assert_awaited_once()


@pytest.mark.parametrize('deferred', [True, False])
def test_bot_entry_uses_resolved_external_not_scene_as_skip_signal(make_plugin, monkeypatch, deferred):
    plugin, _ = make_plugin()
    _setup(plugin)
    if deferred:
        identity, _ = _persona(plugin)
        monkeypatch.setattr(plugin, '_plan_task_references', AsyncMock(return_value=([], [{'source': 'https://img.invalid/a'}])))
        image = module(plugin, 'core.models').ImageInput(_image_bytes('purple'), 'image/png', 'fixture.png')
        monkeypatch.setattr(module(plugin, 'main'), 'fetch_reference', AsyncMock(return_value=image))

    async def run():
        submit = plugin.photo_shortcut if deferred else plugin.draw_shortcut
        assert '正在' in await _command(submit(Event(), '海景礼服'))
        return await _finish_one(plugin)

    task = asyncio.run(run())
    prompt, images = _chat_request(plugin)
    receipt = plugin.store.task_detail(task.id)
    assert prompt == receipt['outbound_prompt']
    if deferred:
        assert images == [image.data, identity] and _roles(receipt) == ['external', 'identity']
        assert receipt['reference_decision']['status'] == 'external'
        plugin.context.decision.ask.assert_not_awaited()
    else:
        assert images == [_image_bytes('green')] and _roles(receipt) == ['scene']
        plugin.context.decision.ask.assert_awaited_once()


def test_scene_layer_and_debug_positions_match_wire(make_plugin):
    plugin, _ = make_plugin(slots=4)
    _setup(plugin)
    _persona(plugin)
    plugin.raw_config['reference_decision_config']['skip_with_external'] = False
    plugin.raw_config['optimizer_config']['fallback_style_injection'] = True
    plugin.raw_config['task_config']['debug_mode'] = True
    plugin.scheduler.prompt_log = Mock()
    payload = dict(_payload(True), style_override='realistic')
    preview = asyncio.run(service(plugin).preview_prompt(payload))
    result = execute(plugin, payload)
    layers = {part['tag']: part['text'] for part in result['layers']}
    assert preview['layers'] == result['layers']
    assert '夕阳倒映' not in layers['风格基准'] and layers['场景预设'].endswith('夕阳倒映')
    assert result['final_prompt'].endswith(layers['场景预设'] + '\n\n' + layers['参考图声明'])
    log = plugin.scheduler.prompt_log.call_args.args[1]
    assert f'[用户图 1] [角色参考图 2: {HOST}] [角色参考图 3: {HOST}] [场景图 4]' in log
