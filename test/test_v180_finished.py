"""Delivered output → Studio library → secondary request, with no real model or bot."""
from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
import test_v150_entry as entry
from test_v154_playground import bind_nodes, module, service
from web_client import page_call

app = entry.app
make_plugin = entry.make_plugin


def _gallery(plugin, cast=()):
    bind_nodes(plugin)
    payload = {'mode': 't2i', 'prompt': '雨中看海'}
    if cast:
        payload.update(mode='persona', main_persona_id=cast[0], companion_ids=list(cast[1:]))
    asyncio.run(service(plugin).generate(payload))
    [task] = plugin.store.list_tasks()
    return {'task_id': task['task_id'], 'filename': task['output_name']}


def _api(plugin):
    return module(plugin, 'integrations.web_api').PageAPI(plugin)


def _add(api, record):
    status, payload = page_call(api, 'POST', 'finished/add', record)
    assert status == 200, payload
    return payload['item']


def test_archive_is_independent_and_only_accepts_confirmed_gallery_outputs(make_plugin):
    plugin, _ = make_plugin()
    record = _gallery(plugin, [entry.HOST, entry.GUEST])
    api = _api(plugin)
    for bad in (dict(record, filename='../bad.png'), dict(record, cast=[]), dict(record, filename='not-delivered.png')):
        assert page_call(api, 'POST', 'finished/add', bad)[0] in (400, 404)
    assert page_call(api, 'GET', 'finished')[1]['items'] == []
    item = _add(api, record)
    assert item['cast'] == [entry.HOST, entry.GUEST] and item['cast_known'] and item['enabled']
    assert _add(api, record) == item
    with (plugin.store.task_dir(record['task_id']) / 'padding').open('wb') as f:
        f.truncate(17 * 1024 * 1024)  # exercise the actual 16 MiB eviction floor
    plugin.store.prune_task_cache(16 * 1024 * 1024)
    assert not plugin.store.list_tasks()
    key = {'id': item['id']}
    status, thumb = page_call(api, 'GET', 'finished/thumbnail', query=key)
    assert status == 200 and thumb['data_url'].startswith('data:image/jpeg;base64,')
    assert base64.b64decode(thumb['data_url'].split(',')[1]).startswith(b'\xff\xd8')
    for patch in ({'enabled': 1}, {'cast': []}, {'tags': ['bad' * 10]}, {'note': 'SYNTHETIC_KEY'}, {'note': '备注token=DEMO'}, {}):
        assert page_call(api, 'POST', 'finished/update', {**key, **patch})[0] == 400
    patch = {'tags': ['海边'], 'note': '雨天', 'enabled': False}
    assert page_call(api, 'POST', 'finished/update', {**key, **patch})[0] == 200
    assert page_call(api, 'GET', 'finished')[1]['items'] == [{**item, **patch}]
    assert page_call(api, 'POST', 'finished/delete', key)[0] == 200
    assert page_call(api, 'GET', 'finished/thumbnail', query=key)[0] == 404


def _ready(plugin, cast=(), score=.99):
    from astrbot.api.provider import DecisionBooleanAnswer

    api = _api(plugin)
    item = _add(api, _gallery(plugin, cast))
    assert page_call(api, 'POST', 'finished/update', {'id': item['id'], 'tags': ['看海'], 'note': '雨中'})[0] == 200
    plugin.raw_config['finished_library_config'] = {'enable': True}
    plugin.session.calls.clear()
    plugin.context.decision = NS(ask=AsyncMock(side_effect=lambda questions, **kw: {
        name: DecisionBooleanAnswer(score) for name in questions
    }))
    return item['id']


async def _submit(plugin, text='雨中看海', event=None, **kwargs):
    ident = await plugin._submit(event or entry.Event(), text, **kwargs)
    task, handle = plugin.scheduler.tasks[ident]
    await asyncio.wait_for(handle, timeout=5)
    return task


@pytest.mark.parametrize('cast,pregen', [((), False), ((entry.HOST, entry.GUEST), True)])
def test_delivered_hit_refunds_quota_skips_drawing_and_keeps_current_caption(make_plugin, cast, pregen):
    plugin, output = make_plugin(caption=True)
    ident = _ready(plugin, cast)
    plugin.raw_config['task_config']['llm_caption_pregen'] = pregen
    plugin.raw_config['optimizer_config'].update(enable_optimizer=True, optimizer_provider_id='unused')
    plugin.enhancer = plugin.upscaler = NS(apply=AsyncMock(side_effect=AssertionError('paid processing')))
    task = asyncio.run(_submit(plugin, persona=bool(cast), companions=entry.GUEST if cast else ''))
    assert task.state.value == 'succeeded' and not plugin.session.calls
    assert task.runtime['provider_output_count'] == 0 and entry._balance(plugin, '1001') == 5
    plugin.enhancer.apply.assert_not_called()
    plugin.context.decision.ask.assert_awaited_once()
    state = plugin.context.decision.ask.call_args.kwargs['state']
    assert state == {'prompt': '雨中看海', 'cast': list(cast), 'candidates': [{'index': 0, 'tags': ['看海'], 'note': '雨中'}]}
    assert ident not in str(state)
    plugin.context.llm_generate.assert_awaited_once()
    assert entry.HOST_PROMPT in plugin.context.llm_generate.call_args.kwargs['system_prompt']
    [(umo, sent)] = plugin.context.outbound
    assert umo == entry.UMO and any(isinstance(c, entry.Plain) and '合成测试配文' in c.text for c in sent)
    row = next(row for row in plugin.store.list_tasks() if row['task_id'] == task.id)
    assert row['finished_hit'] and plugin.store.read_task_output(task.id, row['output_name']) == output
    status, response = page_call(_api(plugin), 'GET', 'tasks/detail', query={'task_id': task.id})
    detail = response['task']
    assert status == 200 and detail['finished_hit'] and detail['timeline'][0]['trigger'] == 'finished_reuse'
    assert detail['replay']['prompt'] == '雨中看海'
    if cast:
        assert detail['replay']['main_persona_id'] == entry.HOST
        assert detail['replay']['companion_ids'] == [entry.GUEST]


@pytest.mark.parametrize('text', ['重新画', '重 绘', '换一张', '换个姿势', '换衣服', '新画一张', '别复用',
                                  '不要用旧图', '再出一张', '换套衣裳', 'different pose', 'draw a new one'])
def test_original_request_bypasses_even_when_agent_simplifies_prompt(make_plugin, text):
    plugin, _ = make_plugin()
    _ready(plugin)
    event = entry.Event(entry.Plain(text))
    task = asyncio.run(_submit(plugin, event=event, plain_draw_tool=True))
    assert task.state.value == 'succeeded' and len(plugin.session.calls) == 1
    plugin.context.decision.ask.assert_not_called()


@pytest.mark.parametrize('text', ['雨中看海，画幅3:4', '雨中看海，思考强度最高', '雨中看海，1280x960'])
def test_explicit_parameters_in_chat_bypass_library_even_with_smart_off(make_plugin, text):
    plugin, _ = make_plugin()
    _ready(plugin)
    task = asyncio.run(_submit(plugin, event=entry.Event(entry.Plain(text)), plain_draw_tool=True))
    assert task.state.value == 'succeeded' and len(plugin.session.calls) == 1
    plugin.context.decision.ask.assert_not_called()


@pytest.mark.parametrize('case', ['off', 'disabled', 'untagged', 'wrong-cast', 'wrong-guest', 'image',
                                  'low', 'nonfinite', 'error', 'malformed', 'changed', 'corrupted'])
def test_only_verified_matches_can_replace_generation(make_plugin, tmp_path, case):
    plugin, _ = make_plugin()
    ident = _ready(plugin, [entry.HOST, entry.GUEST] if case == 'wrong-guest' else [],
                   score={'low': .9499, 'nonfinite': float('nan')}.get(case, .999))
    api = _api(plugin)
    opts = {}
    if case == 'off':
        plugin.raw_config['finished_library_config'] = {'enable': False}
    elif case == 'disabled':
        assert page_call(api, 'POST', 'finished/update', {'id': ident, 'enabled': False})[0] == 200
    elif case == 'untagged':
        assert page_call(api, 'POST', 'finished/update', {'id': ident, 'tags': [], 'note': ''})[0] == 200
    elif case in ('wrong-cast', 'wrong-guest'):
        opts.update(persona=True)
    elif case == 'image':
        path = tmp_path / 'scene.png'
        path.write_bytes(entry._image_bytes('red'))
        opts.update(event=entry.Event(entry.Image.fromFileSystem(str(path))))
    elif case == 'error':
        plugin.context.decision.ask.side_effect = TimeoutError
    elif case == 'malformed':
        plugin.context.decision.ask.side_effect = lambda *a, **kw: {}
    elif case == 'changed':
        original = plugin.context.decision.ask.side_effect
        def change(*args, **kwargs):
            module(plugin, 'services.finished_library').FinishedLibrary(plugin.store).update(ident, {'enabled': False})
            return original(*args, **kwargs)
        plugin.context.decision.ask.side_effect = change
    elif case == 'corrupted':
        (plugin.store.root / 'finished_library' / ident).write_bytes(b'bad')
    task = asyncio.run(_submit(plugin, **opts))
    assert task.state.value == 'succeeded' and len(plugin.session.calls) == 1
    assert not task.runtime.get('finished_hit') and entry._balance(plugin, '1001') == 4
    if case in ('off', 'disabled', 'untagged', 'wrong-cast', 'wrong-guest', 'image'):
        plugin.context.decision.ask.assert_not_called()


def test_same_group_cooldown_survives_store_reopen_private_and_group_are_separate(make_plugin):
    from dataclasses import replace
    plugin, _ = make_plugin()
    ident = _ready(plugin)
    lib = module(plugin, 'services.finished_library').FinishedLibrary
    first = asyncio.run(_submit(plugin))
    identity = first.runtime['route_identity']
    library = lib(type(plugin.store)(plugin.store.root))
    item = library.list()[0]
    assert item['id'] == ident
    here = library.scope(identity)
    assert here == library.scope(replace(identity, sender_user_id='1002', umo=identity.umo + ':another'))
    assert not library.candidates(here, [], 3600)
    assert library.candidates(here, [], 0) == [item]
    there = library.scope(replace(identity, group_id='other'))
    assert library.candidates(there, [], 3600) == [item]
    assert library.reserve(there, item, 3600) and not library.reserve(there, item, 3600)
    library.settle(there, item['digest'], 3600, sent=False)
    assert library.candidates(there, [], 3600) == [item]
    private = replace(identity, message_type='FriendMessage', group_id='')
    assert library.scope(private) not in (here, there, library.scope(replace(private, umo='another-session')))
    assert identity.umo not in (library.directory / 'cooldown.json').read_text()


def test_reused_images_cannot_bypass_review_or_force_a_paid_redraw(make_plugin):
    from test_v170_pipeline import review_setup
    plugin, _ = make_plugin()
    _ready(plugin)
    reviews, repairs = review_setup(plugin, {'safety': 3}, max_redraws=2, final_policy='warn', provider_id='vision')
    plugin.raw_config['reference_decision_config'].clear()
    task = asyncio.run(_submit(plugin))
    assert task.runtime['finished_hit'] and task.state.value == 'no_output'
    assert reviews[0]['scene'] == '雨中看海' and not repairs and not plugin.session.calls
    assert not any(isinstance(c, entry.Image) for _, sent in plugin.context.outbound for c in sent)
    assert plugin.store.task_detail(task.id)['timeline'][0]['error_code'] == 'review_safety'
    assert not plugin.store.finished_pending and not plugin.store.finished_sent


@pytest.mark.parametrize('reply,hit', [('{"index":0,"score":0.95}', True), ('{"index":0,"score":0.949}', False),
                                       ('{"index":true,"score":1}', False), ('{"index":0,"score":1,"score":1}', False)])
def test_chat_decision_one_text_call_and_strict_output(make_plugin, reply, hit):
    from unittest.mock import Mock

    from astrbot.api.provider import Provider
    plugin, _ = make_plugin()
    _ready(plugin)
    model = Mock(spec=Provider)
    model.provider_config = {}
    plugin.context.provider_manager = NS(get_provider_by_id=AsyncMock(return_value=model))
    plugin.raw_config['reference_decision_config'] = {'provider_id': 'selected', 'mode': 'vision'}
    plugin.context.llm_generate.return_value = NS(completion_text=reply)
    task = asyncio.run(_submit(plugin))
    plugin.context.llm_generate.assert_awaited_once()
    call = plugin.context.llm_generate.await_args.kwargs
    assert call['chat_provider_id'] == 'selected' and call['image_urls'] == []
    assert json.loads(call['prompt'])['cast'] == []
    assert bool(task.runtime.get('finished_hit')) == hit and len(plugin.session.calls) == int(not hit)


def test_multi_output_selection_excludes_intermediates_and_can_archive_second(make_plugin):
    plugin, _ = make_plugin()
    record = _gallery(plugin)
    task_id = record['task_id']
    directory = plugin.store.task_output_dir(task_id)
    second = directory / 'second.png'
    data = entry._image_bytes('blue')
    second.write_bytes(data)
    (directory / 'intermediate.png').write_bytes(data)
    plugin.store.record_task_outputs(task_id, [directory / record['filename'], second])
    api = _api(plugin)
    [task] = page_call(api, 'GET', 'tasks')[1]['tasks']
    assert task['output_names'] == [task['output_name'], 'second.png']
    selected = _add(api, dict(record, filename=task['output_names'][1]))
    assert (plugin.store.root / 'finished_library' / selected['id']).read_bytes() == data
    assert page_call(api, 'POST', 'finished/add', dict(record, filename='intermediate.png'))[0] == 404


def test_ambiguous_legacy_cast_is_archive_only(make_plugin):
    plugin, _ = make_plugin()
    record = _gallery(plugin, [entry.HOST, entry.GUEST])
    manifest = plugin.store.task_dir(record['task_id']) / 'task.json'
    old = json.loads(manifest.read_bytes())
    old.pop('cast_aliases')
    manifest.write_text(json.dumps(old))
    plugin.context.persona_manager.personas_v3.append(NS(persona_id=entry.GUEST, prompt='同名宿主人设'))
    api = _api(plugin)
    item = _add(api, record)
    assert not item['enabled'] and not item['cast_known']
    assert page_call(api, 'POST', 'finished/update', {'id': item['id'], 'enabled': True})[0] == 400
