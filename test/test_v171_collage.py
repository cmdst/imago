"""Exercise structured cast binding through the actual bot and Studio pipelines."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import test_v150_entry
from imago_fusion.core.config import load_config
from imago_fusion.core.models import RuntimeConfig
from imago_fusion.core.persona_lookup import split_photo_target
from imago_fusion.core.prompting import parse_collage_reply
from imago_fusion.core.security import redact
from imago_fusion.integrations.web_settings import (
    SettingsError,
    save_settings,
    settings_snapshot,
)
from test_v150_entry import (
    GUEST,
    HOST,
    HOST_PROMPT,
    OTHER,
    OTHER_PROMPT,
    Event,
    _add_refs,
    _chat_request,
    _command,
    _finish_one,
)
from test_v154_playground import bind_nodes, execute, module, service
from test_v161_pipeline import _payload, _persona, _setup

app = test_v150_entry.app
make_plugin = test_v150_entry.make_plugin


def test_exact_first_token_only_and_json_credentials():
    names = [GUEST, 'ABC', 'X Y']
    for text in (GUEST, GUEST + '   ', '来 回头', '来客人 回头', 'abc 回头', 'X Y 回头', '来客， 回头'):
        assert split_photo_target(text, names) is None
    assert split_photo_target(' 来客\u3000看向 镜头 ', names) == (GUEST, '看向 镜头')
    data = {'auth': [{'accessToken': 'TEST A', 'clientSecret': 'TEST B', 'refreshToken': 'TEST C',
                      'secretKey': 'TEST D', 'apiKeys': ['TEST E', 'TEST F']}], 'max_tokens': 15}
    for value in (data, json.dumps(data)):
        clean = json.loads(redact(value))
        assert set(clean['auth'][0].values()) == {'<redacted>'} and clean['max_tokens'] == 15


@pytest.mark.parametrize('subject', [HOST, OTHER, GUEST])
def test_session_voice_when_explicitly_naming_self_or_another(make_plugin, subject):
    plugin, _ = make_plugin(caption=True)
    local = plugin.store.local_persona_id(GUEST)
    plugin.store.set_summary(local, asyncio.run(plugin.get_persona_prompt(local)), '来客的独立摘要', manual=True)
    for persona, color in [(HOST, 'red'), (GUEST, 'green'), (OTHER, 'blue')]:
        _add_refs(plugin, persona, color)

    async def run():
        await _command(plugin.photo_command(Event(), f'{subject} 站在桥上'))
        await _finish_one(plugin)

    asyncio.run(run())
    wire, images = _chat_request(plugin)
    assert len(images) == 1
    assert {HOST: '会话角色外貌_唯一', OTHER: '路人外貌_唯一', GUEST: '来客的独立摘要'}[subject] in wire
    system = plugin.context.llm_generate.call_args.kwargs['system_prompt']
    assert HOST_PROMPT in system and OTHER_PROMPT not in system
    assert ('不是说话人本人' in system) == (subject != HOST)


def test_companion_defaults_and_legacy_opt_out_are_not_written_back():
    schema = json.loads((Path(__file__).parents[1] / '_conf_schema.json').read_text())
    assert schema['persona_config']['items']['max_companions']['default'] == RuntimeConfig(()).max_companions == 3
    class Local(dict):
        save_config = Mock()

    for value, expected in [(None, 3), (0, 0), (1, 1), (2, 2), ('5', 5), (-1, 1), (9, 5), (False, 3), (2.5, 3)]:
        raw = Local(persona_config={'max_companions': value}) if value is not None else Local()
        assert load_config(raw).max_companions == expected == settings_snapshot(raw, [])['settings']['persona_config']['max_companions']
    for value in [True, 0, -1, 6, 2.5, '3']:
        with pytest.raises(SettingsError):
            save_settings(raw, {'persona_config': {'max_companions': value}}, [])
    raw.save_config.assert_not_called()
    for value in [1, 3, 5]:
        save_settings(raw, {'persona_config': {'max_companions': value}}, [])
        assert raw['persona_config']['max_companions'] == load_config(raw).max_companions == value


def _role(name, action='', outfit=''):
    return {'name': name, 'action': action, 'outfit': outfit}


def _reply(*cast, scene='Beach at dusk'):
    return json.dumps({'scene': scene, 'characters': list(cast), 'external_uses': ['Use lighting only.']}, ensure_ascii=False)


def _optimizer(plugin, answer):
    bind_nodes(plugin)
    plugin.raw_config['optimizer_config'].update(enable_optimizer=True, optimizer_provider_id='text-stub')
    plugin.context.llm_generate.return_value = SimpleNamespace(completion_text=answer)


@pytest.mark.parametrize('wearing', [set(), {HOST}, {GUEST}, {HOST, GUEST}])
@pytest.mark.parametrize('external', [False, True])
def test_local_lead_cast_order_per_role_outfit_and_actual_receipts(make_plugin, wearing, external):
    plugin, _ = make_plugin()
    _add_refs(plugin, HOST, 'red')
    _add_refs(plugin, GUEST, 'blue')
    local = plugin.store.local_persona_id(GUEST)
    plugin.store.set_summary(local, asyncio.run(plugin.get_persona_prompt(local)), '银发蓝眼', manual=True)
    answer = _reply(_role(HOST, f'right, holds umbrella over {GUEST}', 'blue dress' if HOST in wearing else ''),
                    _role(GUEST, 'left, seated', 'swimsuit' if GUEST in wearing else ''))
    _optimizer(plugin, '```json\n' + answer + '\n```')
    payload = dict(_payload(external), main_persona_id=GUEST, companion_ids=[HOST], use_optimizer=True)
    preview = asyncio.run(service(plugin).preview_prompt(payload))
    assert not plugin.session.calls and not plugin.store.list_tasks()
    result = execute(plugin, payload)
    detail = plugin.store.task_detail(result['task_id'])
    wire, images = _chat_request(plugin)
    assert wire == preview['final_prompt'] == result['final_prompt'] == detail['outbound_prompt']
    assert preview['collage'] == result['collage'] == detail['collage'] == {
        'optimizer': 'structured', 'roles': [
            {'name': name, 'count': 1, 'outfit_changed': name in wearing} for name in (GUEST, HOST)
        ]}
    assert detail['reference_buckets'] == preview['reference_buckets']
    assert len(images) == 2 + int(external) and ('Use lighting only.' in wire) == external
    assert 'Current scene: Beach at dusk' in wire and '"characters"' not in wire and 'local:' not in wire
    assert wire.index(f'"{GUEST}": left, seated') < wire.index(f'"{HOST}": right, holds umbrella over {GUEST}')
    for name, outfit in [(GUEST, 'swimsuit'), (HOST, 'blue dress')]:
        [line] = [s for s in wire.splitlines() if f'identity references only for "{name}"' in s]
        assert ('Ignore default clothing' in line) == ('outfit: ' + outfit in wire) == (name in wearing)
        assert ('Keep this character' in line) == (name not in wearing)
    assert plugin.context.llm_generate.await_count == 2
    for call in plugin.context.llm_generate.await_args_list:
        assert not call.kwargs['image_urls']
        assert all(word in call.kwargs['prompt'] for word in (GUEST, HOST, '银发蓝眼', '会话角色外貌_唯一', '<cast>'))
        assert all(word in call.kwargs['system_prompt'] for word in ('characters', 'outfit', '站位', '互动'))


@pytest.mark.parametrize('bad', [
    _reply(_role(HOST)), _reply(_role(HOST), _role(HOST)), _reply(_role(HOST), _role(OTHER)),
    _reply(_role(HOST), _role(GUEST, outfit=True)), _reply(_role(HOST), _role(GUEST, 'Image 7: copied')),
    '{"scene":"ok","characters":[],"characters":[]}', '```json\n{"characters":[',
])
def test_bad_cast_is_discarded_as_a_unit_and_no_false_clothing_claim(make_plugin, bad):
    plugin, _ = make_plugin()
    _add_refs(plugin, HOST, 'red')
    _optimizer(plugin, bad)
    payload = dict(_payload(), companion_ids=[GUEST], use_optimizer=True)
    result = asyncio.run(service(plugin).preview_prompt(payload))
    assert result['collage']['optimizer'] == 'fallback'
    assert result['collage']['roles'][-1] == {'name': GUEST, 'count': 0, 'outfit_changed': None}
    assert payload['prompt'] in result['final_prompt'] and 'characters"' not in result['final_prompt']
    assert 'Ignore default clothing' not in result['reference_relation']
    assert not plugin.store.list_tasks()


def test_whitespace_in_names_and_hidden_summary_do_not_break_cast(make_plugin):
    plugin, _ = make_plugin()
    name = 'Guest  2'
    plugin.context.personas[name] = SimpleNamespace(persona_id=name, prompt='Guest voice')
    plugin.context.persona_manager.personas_v3.append(plugin.context.personas[name])
    _add_refs(plugin, HOST, 'red')
    _optimizer(plugin, _reply(_role(HOST), _role(name, outfit='coat')))
    plugin.raw_config['task_config'].update(inject_reference_note=False, inject_identity_summary=False)
    result = asyncio.run(service(plugin).preview_prompt(dict(_payload(), companion_ids=[name], use_optimizer=True)))
    assert result['collage']['optimizer'] == 'structured' and result['reference_relation'] == ''
    assert 'Current scene:' in result['final_prompt'] and name in result['final_prompt']
    assert '会话角色外貌' not in result['final_prompt'] + plugin.context.llm_generate.call_args.kwargs['prompt']
    assert '角色外观' not in [layer['tag'] for layer in result['layers']]


def test_dynamic_outfit_candidates_do_not_leak_across_cast(make_plugin):
    plugin, _ = make_plugin()
    _setup(plugin, candidate=False)
    _persona(plugin, HOST)
    _persona(plugin, GUEST)
    _optimizer(plugin, _reply(_role(HOST), _role(GUEST, outfit='evening dress')))
    body = dict(_payload(), companion_ids=[GUEST], use_optimizer=True)
    result = execute(plugin, body)
    assert [(r['character'], r['kind']) for r in result['reference_buckets']] == [
        (HOST, 'identity'), (GUEST, 'identity'), (GUEST, 'outfit')]
    assert result['reference_relation'].count('Ignore default clothing') == 1
    assert 'Do not override the requested outfit' in result['reference_relation']


def test_joint_decision_binds_each_candidate_to_its_own_target_without_role_ids(make_plugin):
    from astrbot.api.provider import DecisionBooleanAnswer

    plugin, _ = make_plugin()
    _setup(plugin, candidate=False)
    _persona(plugin, HOST)
    _persona(plugin, GUEST)
    _optimizer(plugin, _reply(_role(GUEST, outfit='礼服'), _role(HOST, outfit='雨衣')))
    # Both libraries contain a dress. Only the second role requested one.
    def choose(questions, *, state, provider_id):
        return {f"ref_{row['index']}": DecisionBooleanAnswer(0.9 if row['target_outfit'] in row['tags'] else 0.1)
                for row in state['candidates']}

    plugin.context.decision.ask.side_effect = choose
    result = execute(plugin, dict(_payload(), companion_ids=[GUEST], use_optimizer=True, prompt='一个穿雨衣，另一个穿礼服'))
    candidates = plugin.context.decision.ask.await_args.kwargs['state']['candidates']
    assert [item['target_outfit'] for item in candidates] == ['雨衣', '礼服']
    assert all(set(item) == {'index', 'tags', 'note', 'target_outfit'} for item in candidates)
    assert [r['character'] for r in result['reference_buckets'] if r['kind'] == 'outfit'] == [GUEST]
    assert result['reference_relation'].count('Ignore default clothing') == 2


@pytest.mark.parametrize('limit', [None, 1, 5])
def test_chat_and_dry_run_share_limit_and_cast(make_plugin, limit):
    plugin, _ = make_plugin()
    if limit is None:
        plugin.raw_config.pop('persona_config')
    else:
        plugin.raw_config['persona_config']['max_companions'] = limit
    guests = [GUEST, OTHER, '丙', '丁', '戊', '己']
    for name in guests[2:]:
        plugin.store.create_local_persona(name)
    names = guests[:limit or 3]
    for i, name in enumerate([HOST, *names]):
        key = name if name in (HOST, OTHER) else plugin.store.local_persona_id(name)
        _add_refs(plugin, key, (i * 30, 30, 50))
    _optimizer(plugin, _reply(_role(HOST), *[_role(name, 'standing', 'coat') for name in names]))

    async def run():
        excess = guests[:len(names) + 1]
        with pytest.raises(module(plugin, 'integrations.playground').PlaygroundError):
            await service(plugin).preview_prompt(dict(_payload(), companion_ids=excess))
        await plugin.generate_fusion_persona_image(Event(), '合影', companions=','.join(excess))
        assert not plugin.scheduler.tasks and not plugin.session.calls
        preview = await service(plugin).preview_prompt(dict(_payload(), companion_ids=names, use_optimizer=True))
        await plugin.generate_fusion_persona_image(Event(), '合影', companions='、'.join(names))
        task = await _finish_one(plugin)
        assert plugin.store.task_detail(task.id)['collage'] == preview['collage']
        assert preview['collage']['optimizer'] == 'structured'
        assert len(_chat_request(plugin)[1]) == len(names) + 1
        assert _chat_request(plugin)[0].count('Ignore default clothing') == len(names)

    asyncio.run(run())


def test_legacy_optimizer_envelope_or_prose_does_not_assign_outfits():
    assert parse_collage_reply('ok', 0, [HOST, GUEST]) == ('ok', (), None)
    assert parse_collage_reply('{"scene":"ok","external_uses":["light"]}', 1, [HOST, GUEST]) == ('ok', ('light',), None)
