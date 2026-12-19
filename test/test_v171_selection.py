"""Collage allocation through Studio, the actual adapter payload and task history."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import test_v150_entry
from test_v150_entry import (
    GUEST,
    HOST,
    OTHER,
    Event,
    _chat_request,
    _data_url,
    _decode,
    _finish_one,
    _image_bytes,
)
from test_v154_playground import bind_nodes, execute, service
from test_v161_pipeline import _persona, _setup
from test_v170_pipeline import backend

app = test_v150_entry.app
make_plugin = test_v150_entry.make_plugin


def _gallery(plugin, role, *colors, pinned=True):
    key = role if role in (HOST, OTHER) else plugin.store.local_persona_id(role)
    for color in colors:
        plugin.store.add_reference(key, _image_bytes(color), 'image/png')
    names = [row['name'] for row in plugin.store.list_references(key)]
    if pinned:
        for name in names:
            plugin.store.update_reference(key, name, {'pinned': True})
    return [plugin.store.read_reference(key, name) for name in names]


def _payload(*companions):
    return {'mode': 'persona', 'main_persona_id': HOST, 'companion_ids': list(companions), 'prompt': '海边合照'}


@pytest.mark.parametrize('enable', [False, True])
@pytest.mark.parametrize('slots', [6, 8, 0])
def test_each_role_gets_its_first_pin_before_extra_pins(make_plugin, enable, slots):
    plugin, _ = make_plugin(slots=slots, max_companions=5)
    plugin.raw_config['reference_decision_config'] = {'enable': enable}
    for name in ('甲', '乙', '丙'):
        plugin.store.create_local_persona(name)
    host = _gallery(plugin, HOST, 'red', 'pink', 'orange')
    guest = _gallery(plugin, GUEST, 'blue', 'cyan')
    rest = [_gallery(plugin, name, color)[0] for name, color in
            [(OTHER, 'green'), ('甲', 'yellow'), ('乙', 'gray'), ('丙', 'white')]]
    bind_nodes(plugin)
    body = _payload(GUEST, OTHER, '甲', '乙', '丙')
    preview = asyncio.run(service(plugin).preview_prompt(body))
    result = execute(plugin, body)
    detail = plugin.store.task_detail(result['task_id'])
    expected = {6: [host[0], guest[0]], 8: [*host[:2], *guest], 0: [*host, *guest]}[slots] + rest
    assert _chat_request(plugin)[1] == expected
    assert preview['reference_buckets'] == result['reference_buckets'] == detail['reference_buckets']
    assert [row['character'] for row in detail['reference_buckets']] == [HOST, GUEST, OTHER, '甲', '乙', '丙']
    assert detail['reference_decision']['truncated'] == 9 - len(expected)
    assert detail['reference_decision']['skipped'] == 0


@pytest.mark.parametrize('enable', [False, True])
@pytest.mark.parametrize('slots', [3, 4, 5, 0])
def test_first_pins_then_explicit_prefix_then_legacy_identity_before_extras(make_plugin, enable, slots):
    plugin, _ = make_plugin(slots=slots)
    plugin.raw_config['reference_decision_config'] = {'enable': enable}
    host = _gallery(plugin, HOST, 'red', 'pink')
    [guest] = _gallery(plugin, GUEST, 'blue', pinned=False)
    [other] = _gallery(plugin, OTHER, 'green')
    external = [_image_bytes('orange'), _image_bytes('purple')]
    body = _payload(GUEST, OTHER)
    body['reference_images'] = [{'data': _data_url(img), 'mime_type': 'image/png'} for img in external]
    bind_nodes(plugin)
    result = execute(plugin, body)
    expected = {
        3: [external[0], host[0], other],
        4: [*external, host[0], other],
        5: [*external, host[0], guest, other],
        0: [*external, *host, guest, other],
    }
    assert _chat_request(plugin)[1] == expected[slots]
    decision = result['reference_decision']
    assert decision['status'] == ('external' if enable else 'disabled')
    assert decision['truncated'] == int(slots != 0)
    assert decision['skipped'] == int(slots in (3, 4))
    assert [row['character'] for row in result['reference_buckets'] if row['kind'] == 'identity'] == (
        [HOST, OTHER] if slots in (3, 4) else [HOST, GUEST, OTHER]
    )


def _wire(content):
    return [_decode(part['image_url']['url']) for part in content[1:]]


def test_retry_rebudgets_identities_and_scene_from_one_decision(make_plugin):
    plugin, _ = make_plugin(slots=3)
    primary = plugin.raw_config['providers'][0]
    plugin.raw_config['providers'].append(dict(primary, id='wide', reference_image_limit=6))
    _setup(plugin)
    host = _gallery(plugin, HOST, 'red', 'pink')
    [guest] = _gallery(plugin, GUEST, 'blue', pinned=False)
    other, outfit = _gallery(plugin, OTHER, 'orange', 'cyan')
    last = plugin.store.list_references(OTHER)[-1]['name']
    plugin.store.update_reference(OTHER, last, {'pinned': False, 'tags': ['礼服']})
    calls = backend(plugin, (503, {'error': {'code': 'unavailable'}}))

    async def run():
        reply = await plugin.generate_fusion_persona_image(Event(), '海边礼服', companions=f'{GUEST},{OTHER}')
        assert '已创建' in reply
        return await _finish_one(plugin)

    task = asyncio.run(run())
    narrow, wide = calls
    assert _wire(narrow) == [host[0], guest, other]
    assert _wire(wide) == [*host, guest, other, outfit, _image_bytes('green')]
    assert '夕阳倒映' not in narrow[0]['text'] and '夕阳倒映' in wide[0]['text']
    plugin.context.decision.ask.assert_awaited_once()
    detail = plugin.store.task_detail(task.id)
    assert [row['reference_count'] for row in detail['timeline']] == [3, 6]
    assert [(row['kind'], row['character']) for row in detail['reference_buckets']] == [
        ('identity', HOST), ('identity', GUEST), ('identity', OTHER), ('outfit', OTHER), ('scene', ''),
    ]


@pytest.mark.parametrize('summary', [False, True])
def test_empty_pool_and_unmatched_outfit_are_not_identity_evidence(make_plugin, summary):
    plugin, _ = make_plugin(slots=4, max_companions=3)
    plugin.raw_config['task_config']['inject_identity_summary'] = summary
    plugin.raw_config['reference_fallback_config'] = {'enable': True}
    plugin.raw_config['reference_decision_config'] = {'enable': True}
    plugin.store.create_local_persona('空库')
    [host] = _gallery(plugin, HOST, 'red')
    [guest] = _gallery(plugin, GUEST, 'blue', pinned=False)
    _gallery(plugin, OTHER, 'orange', pinned=False)
    plugin.store.update_reference(OTHER, plugin.store.list_references(OTHER)[0]['name'], {'note': '礼服'})
    from astrbot.api.provider import DecisionBooleanAnswer

    plugin.context.decision = SimpleNamespace(ask=AsyncMock(side_effect=lambda questions, **kw: {
        key: DecisionBooleanAnswer(0.1) for key in questions
    }))
    bind_nodes(plugin)
    responses = [(400, {'error': {'code': 'invalid_image'}})] if summary else []
    calls = backend(plugin, *responses)
    result = execute(plugin, _payload('空库', GUEST, OTHER))
    assert _wire(calls[0]) == [host, guest]
    prompt = calls[0][0]['text']
    assert '空库' in prompt and OTHER in prompt
    assert ('路人外貌_唯一' in prompt) == summary
    plugin.context.decision.ask.assert_awaited_once()
    if summary:
        assert len(calls) == 2 and isinstance(calls[1], str)
        assert '会话角色外貌_唯一' in calls[1] and '路人外貌_唯一' not in calls[1]
        assert result['reference_decision']['status'] == 'text_only'
        assert result['reference_buckets'] == []
    else:
        assert len(calls) == 1
        assert result['reference_decision']['status'] == 'no_match'
        assert result['reference_decision']['skipped'] == 1


@pytest.mark.parametrize('slots', [2, 4])
def test_all_outfits_filtered_is_no_candidates_not_capacity(make_plugin, slots):
    plugin, _ = make_plugin(slots=slots)
    _setup(plugin, candidate=False)
    host, _ = _persona(plugin)
    guest, _ = _persona(plugin, GUEST)
    plugin.raw_config['optimizer_config'].update(enable_optimizer=True, optimizer_provider_id='text-stub')
    plugin.context.llm_generate.return_value = SimpleNamespace(completion_text=json.dumps({
        'scene': 'Beach', 'characters': [{'name': name, 'action': '', 'outfit': ''} for name in [HOST, GUEST]],
        'external_uses': [],
    }))
    result = execute(plugin, dict(_payload(GUEST), use_optimizer=True))
    assert _chat_request(plugin)[1] == [host, guest]
    plugin.context.decision.ask.assert_not_awaited()
    assert result['reference_decision']['status'] == 'no_candidates'
    assert result['reference_decision']['skipped'] == 2
