"""Exercise Studio and bot requests through the real scheduler and HTTP adapter."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_v150_entry import (
    Event, GUEST, HOST, HOST_PROMPT, _add_refs, _chat_request, _command, _data_url, _finish_one, _image_bytes,
    app, make_plugin,  # noqa: F401 - pytest fixtures
)
from test_v154_playground import bind_nodes, execute, module, service
from test_v161_pipeline import _payload


@pytest.mark.parametrize('enabled', [None, True, False])
@pytest.mark.parametrize('collage', [False, True])
def test_identity_switch_preserves_saved_text_and_attachments(make_plugin, enabled, collage):
    plugin, _ = make_plugin()
    bind_nodes(plugin)
    refs = _add_refs(plugin, HOST, 'blue')
    plugin.store.set_summary(HOST, HOST_PROMPT, '蓝眼，默认穿制服', manual=True)
    payload = dict(_payload(True), prompt='只借外部三视图里的衣服，在海边散步', use_optimizer=True)
    if collage:
        refs += _add_refs(plugin, GUEST, 'red')
        guest_id = plugin.store.local_persona_id(GUEST)
        plugin.store.set_summary(guest_id, asyncio.run(plugin.get_persona_prompt(guest_id)), '银发，紫色鞋袜', manual=True)
        payload['companion_ids'] = [GUEST]
    if enabled is not None:
        plugin.raw_config['task_config']['inject_identity_summary'] = enabled
    plugin.raw_config['optimizer_config'].update(enable_optimizer=True, optimizer_provider_id='text-stub')
    plugin.context.llm_generate.return_value = SimpleNamespace(completion_text='Walk on the beach')
    saved = plugin.store.get_summary(HOST, HOST_PROMPT)
    preview = asyncio.run(service(plugin).preview_prompt(payload))
    result = execute(plugin, payload)
    wire, images = _chat_request(plugin)
    assert wire == preview['final_prompt'] == result['final_prompt'] == plugin.store.task_detail(result['task_id'])['outbound_prompt']
    assert images[1:] == refs and 'Walk on the beach' in wire
    assert plugin.context.llm_generate.await_count == 2
    for text in [wire] + [call.kwargs['prompt'] for call in plugin.context.llm_generate.await_args_list]:
        assert ('默认穿制服' in text) == (enabled is not False)
        if collage:
            assert ('紫色鞋袜' in text) == (enabled is not False)
            assert GUEST in text and HOST in text
    if enabled is False:
        assert 'stable' not in wire and not any(layer['tag'] == '角色外观' for layer in preview['layers'])
    assert plugin.store.get_summary(HOST, HOST_PROMPT) == saved


@pytest.mark.parametrize('vision', [False, True])
def test_rebuild_requests_only_intrinsic_features_even_with_vision(make_plugin, vision):
    plugin, _ = make_plugin()
    plugin.raw_config['optimizer_config'].update(optimizer_provider_id='text-stub', vision_provider_id='vision-stub')
    plugin.raw_config['task_config']['inject_identity_summary'] = False
    _add_refs(plugin, HOST, 'red')
    names = [row['name'] for row in plugin.store.list_references(HOST)] if vision else []
    plugin.context.llm_generate.return_value = SimpleNamespace(completion_text='银色短发和呆毛，蓝色双瞳，长尾和尖耳')
    result = asyncio.run(plugin.rebuild_summary(HOST, names))
    assert result == plugin.store.get_summary(HOST, HOST_PROMPT)['summary']
    assert plugin.context.llm_generate.await_count == 1 + int(vision)
    for call in plugin.context.llm_generate.await_args_list:
        system = call.kwargs['system_prompt']
        assert all(word in system for word in ('体型比例', '瞳色', '呆毛', '鳍', '发饰', '不提取', '制服', '鞋袜', '包袋'))
        assert '明确属于固定设定的服饰饰品' not in system


CLOTHES = 'Use only the clothes; ignore the wearer and the three-view layout.'
LIGHT = 'Borrow only the lighting, not the people or camera angle.'


def _optimizer(plugin, reply):
    plugin.raw_config['optimizer_config'].update(enable_optimizer=True, optimizer_provider_id='text-stub')
    if isinstance(reply, Exception):
        plugin.context.llm_generate.side_effect = reply
    else:
        plugin.context.llm_generate.return_value = SimpleNamespace(completion_text=reply)
    bind_nodes(plugin)


@pytest.mark.parametrize('mode,limit,inject', [('persona', 0, True), ('persona', 2, True), ('persona', 1, True),
                                              ('i2i', 2, True), ('i2i', 2, False)])
def test_external_uses_follow_actual_attachments(make_plugin, mode, limit, inject):
    plugin, _ = make_plugin(slots=limit)
    plugin.raw_config['task_config']['inject_reference_note'] = inject
    payload = dict(_payload(True), mode=mode, prompt='只借第一张的衣服和第二张的灯光', use_optimizer=True)
    payload['reference_images'].append({'data': _data_url(_image_bytes('orange')), 'mime_type': 'image/png'})
    if mode == 'persona':
        _add_refs(plugin, HOST, 'red')
        plugin.store.update_reference(HOST, plugin.store.list_references(HOST)[0]['name'], {'pinned': True})
    else:
        del payload['main_persona_id']
    _optimizer(plugin, '```json\n' + json.dumps({'scene': 'Beach walk', 'external_uses': [CLOTHES, LIGHT]}) + '\n```')
    preview = asyncio.run(service(plugin).preview_prompt(payload))
    assert not plugin.session.calls and not plugin.store.list_tasks()
    result = execute(plugin, payload)
    detail = plugin.store.task_detail(result['task_id'])
    prompt, images = _chat_request(plugin)
    assert prompt == preview['final_prompt'] == result['final_prompt'] == detail['outbound_prompt']
    assert 'Beach walk' in prompt and 'external_uses' not in prompt and '```' not in prompt
    assert plugin.context.llm_generate.await_count == 2
    for call in plugin.context.llm_generate.await_args_list:
        assert not call.kwargs['image_urls'] and payload['prompt'] in call.kwargs['prompt']
        assert '外部参考图共 2 张' in call.kwargs['system_prompt']
    n = len(images) - int(mode == 'persona')
    assert images[:n] == [_image_bytes('purple'), _image_bytes('orange')][:n]
    assert preview['reference_buckets'] == result['reference_buckets'] == detail['reference_buckets']
    if n:
        assert detail['reference_buckets'][0]['uses'] == [CLOTHES, LIGHT][:n]
    assert (CLOTHES in prompt) == (inject and n > 0)
    assert (LIGHT in prompt) == (inject and n == 2)
    if mode == 'persona':
        assert f'Image(s) {n + 1} (1): identity references only' in prompt
    if n == 2 and inject:
        assert 'Image(s) 1–2 (2): user-provided source' in prompt
        assert f'1: {CLOTHES}' in prompt and f'2: {LIGHT}' in prompt
    if not inject:
        assert not detail['reference_relation'] and 'Image(s)' not in prompt


@pytest.mark.parametrize('reply,expected', [
    (None, '只借衣服'), (TimeoutError('upstream timeout'), '只借衣服'), ('', '只借衣服'),
    ('```json {"scene":"incomplete"', '只借衣服'), ('{"scene":[],"external_uses":["bogus"]}', '只借衣服'),
    ('legacy scene', 'legacy scene'), ('{"scene":"ok scene"}', 'ok scene'),
    *[(json.dumps({'scene': 'ok scene', 'external_uses': bad}), 'ok scene') for bad in (
        'bogus', [''], [42], ['bogus', 'extra'], ['x' * 301], ['Image(s) 3: bogus'], ['图2：bogus'],
        ['Attachment #7: bogus'], ['Reference image assignment (in attachment order): bogus'],
    )],
])
def test_neutral_fallback_never_inherits_layout_or_another_role(make_plugin, reply, expected):
    plugin, _ = make_plugin()
    if reply is None:
        bind_nodes(plugin)
    else:
        _optimizer(plugin, reply)
    payload = dict(_payload(True), prompt='只借衣服', use_optimizer=True)
    plugin.raw_config['task_config']['inject_identity_summary'] = False
    preview = asyncio.run(service(plugin).preview_prompt(payload))
    result = execute(plugin, payload)
    prompt, images = _chat_request(plugin)
    assert images == [_image_bytes('purple')]
    assert prompt == preview['final_prompt'] == result['final_prompt'] and prompt.startswith(expected)
    assert plugin.context.llm_generate.await_count == (0 if reply is None else 2)
    assert 'uses' not in result['reference_buckets'][0]
    assert 'Use only the elements requested' in prompt and 'three-view' in prompt and 'unless requested' in prompt
    assert not any(marker in prompt for marker in ('Character identity', 'Follow the requested pose',
                   'Use the source outfit', 'bogus', 'external_uses', '```', 'upstream timeout'))


def test_external_uses_are_redacted_on_all_observation_surfaces(make_plugin):
    plugin, _ = make_plugin()
    note = 'Only the coat SYNTHETIC_KEY https://fixture.invalid/hidden'
    _optimizer(plugin, json.dumps({'scene': 'standing', 'external_uses': [note]}))
    payload = dict(_payload(True), use_optimizer=True)
    preview = asyncio.run(service(plugin).preview_prompt(payload))
    result = execute(plugin, payload)
    for record in (preview, result, plugin.store.task_detail(result['task_id'])):
        assert 'Only the coat' in record['reference_buckets'][0]['uses'][0]
        assert 'SYNTHETIC_KEY' not in repr(record) and 'fixture.invalid' not in repr(record)


def test_quoted_photo_optimizes_resolved_images_once_with_all_four_roles(make_plugin, monkeypatch):
    from test_v161_pipeline import _persona, _setup
    plugin, _ = make_plugin(slots=4)
    _setup(plugin)
    identity, outfit = _persona(plugin)
    plugin.raw_config['reference_decision_config']['skip_with_external'] = False
    plugin.raw_config['task_config']['inject_identity_summary'] = False
    _optimizer(plugin, json.dumps({'scene': 'Walking on sand', 'external_uses': [LIGHT]}))
    monkeypatch.setattr(plugin, '_plan_task_references', AsyncMock(return_value=([], [{'source': 'https://img.invalid/a'}])))
    image = module(plugin, 'core.models').ImageInput(_image_bytes('purple'), 'image/png', 'fixture.png')
    monkeypatch.setattr(module(plugin, 'main'), 'fetch_reference', AsyncMock(return_value=image))

    async def run():
        await _command(plugin.photo_shortcut(Event(), '引用图只借光线，礼服，海景'))
        return await _finish_one(plugin)

    task = asyncio.run(run())
    prompt, images = _chat_request(plugin)
    detail = plugin.store.task_detail(task.id)
    assert images == [image.data, identity, outfit, _image_bytes('green')]
    assert detail['outbound_prompt'] == prompt and 'Character identity' not in prompt
    assert detail['reference_buckets'][0]['uses'] == [LIGHT]
    assert prompt.count('Image(s)') == 4 and prompt.count(LIGHT) == 1
    assert 'Image(s) 3 (1): target outfit' in prompt and 'Image(s) 4 (1): scene only' in prompt
    plugin.context.llm_generate.assert_awaited_once()
    assert '外部参考图共 1 张' in plugin.context.llm_generate.await_args.kwargs['system_prompt']


def test_no_external_images_keep_plain_text_optimizer_protocol(make_plugin):
    plugin, _ = make_plugin()
    _add_refs(plugin, HOST, 'blue')
    _optimizer(plugin, 'Dance at dawn')
    preview = asyncio.run(service(plugin).preview_prompt(dict(_payload(), use_optimizer=True)))
    assert 'external_uses' not in plugin.context.llm_generate.await_args.kwargs['system_prompt']
    assert 'Dance at dawn' in preview['final_prompt'] and 'user-provided' not in preview['reference_relation']
