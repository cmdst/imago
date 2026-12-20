"""Asset store → prepare → per-node wire → preview and durable task evidence."""
from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from test_v150_entry import (
    HOST, GUEST, Event, _add_refs, _chat_request, _command, _data_url, _finish_one, _image_bytes,
    app, make_plugin,  # noqa: F401 - pytest fixtures
)
from test_v154_playground import bind_nodes, execute, module, service

ROOT = Path(__file__).resolve().parents[1]
GROUP = 'reference_decision_config'


def _library(plugin, *, enable=True, limit=1, all_pinned=False):
    from astrbot.api.provider import DecisionBooleanAnswer

    def decide(questions, *, state, provider_id):
        # The decision never sees a filename, a pinned asset, system prompt or a raw image.
        assert provider_id is None
        assert state['prompt'] == '婚纱'
        assert all(set(row) == {'index', 'tags', 'note'} for row in state['candidates'])
        return {f"ref_{row['index']}": DecisionBooleanAnswer(0.9 if '婚纱' in row['tags'] else 0.2)
                for row in state['candidates']}

    plugin.raw_config[GROUP] = {'enable': enable, 'max_dynamic': limit}
    plugin.context.decision = SimpleNamespace(ask=AsyncMock(side_effect=decide))
    _add_refs(plugin, HOST, 'yellow', 'red', 'blue', 'green')
    entries = plugin.store.list_references(HOST)
    for i, entry in enumerate(entries):
        plugin.store.update_reference(HOST, entry['name'], {
            'pinned': all_pinned or i in (1, 3), 'tags': [['休闲服'], ['三视图'], ['婚纱'], ['人设']][i],
            'note': '蓝色礼服' if i == 2 else '',
        })
    bind_nodes(plugin)
    return [entry['name'] for entry in entries]


def _payload(**kwargs):
    return {'mode': 'persona', 'main_persona_id': HOST, 'prompt': '婚纱', **kwargs}


def _names(decision, key):
    return [row['name'] for row in decision[key]]


def test_pins_do_not_consume_dynamic_slots_and_dry_run_is_read_only(make_plugin):
    plugin, _ = make_plugin(slots=3)
    names = _library(plugin)
    root = plugin.store.root
    before = {path: path.read_bytes() for path in root.rglob('*') if path.is_file()}
    preview = asyncio.run(service(plugin).preview_prompt(_payload()))
    assert plugin.session.calls == plugin.store.list_tasks() == []
    assert before == {path: path.read_bytes() for path in root.rglob('*') if path.is_file()}
    decision = preview['reference_decision']
    assert _names(decision, 'pinned') == [names[1], names[3]]
    assert _names(decision, 'selected') == [names[2]]
    assert decision['selected'][0]['tags'] == ['婚纱'] and decision['selected'][0]['reason']
    assert decision['skipped'] == 1 and decision['truncated'] == 0
    assert preview['reference_stats']['count'] == 3
    result = execute(plugin, _payload())
    assert plugin.context.decision.ask.await_count == 2
    assert _chat_request(plugin)[1] == [before[plugin.store.persona_dir(HOST) / names[i]] for i in (1, 3, 2)]
    assert result['reference_decision'] == decision
    plugin.store.update_reference(HOST, names[2], {'tags': ['最新编辑']})
    detail = plugin.store.task_detail(result['task_id'])
    assert detail['reference_decision'] == decision and detail['reference_count'] == 3
    assert '蓝色礼服' not in repr(detail['reference_decision'])


@pytest.mark.parametrize('slots, all_pinned, status', [(1, False, 'capacity'), (2, True, 'no_candidates'),
                                                        (0, True, 'no_candidates')])
def test_no_model_work_without_candidates_or_remaining_capacity(make_plugin, slots, all_pinned, status):
    plugin, _ = make_plugin(slots=slots)
    names = _library(plugin, all_pinned=all_pinned)
    plugin.scheduler.warn = Mock()
    plugin.raw_config[GROUP]['provider_id'] = 'unused-decision'
    lookup = AsyncMock(return_value=None)
    plugin.context.provider_manager = SimpleNamespace(get_provider_by_id=lookup)
    asyncio.run(service(plugin).preview_prompt(_payload()))
    result = execute(plugin, _payload())
    lookup.assert_not_awaited()
    plugin.context.decision.ask.assert_not_awaited()
    plugin.context.llm_generate.assert_not_awaited()
    decision = result['reference_decision']
    anchors = names if all_pinned else names[1::2]
    expected = anchors[:slots or None]
    assert decision['status'] == status and decision['selected'] == []
    assert _names(decision, 'pinned') == expected
    assert decision['truncated'] == len(anchors) - len(expected)
    assert _chat_request(plugin)[1] == [plugin.store.read_reference(HOST, name) for name in expected]
    assert plugin.scheduler.warn.call_count == int(bool(decision['truncated']))


@pytest.mark.parametrize('enable', [True, False])
def test_pins_reserve_capacity_before_external_images_even_with_switch_off(make_plugin, enable):
    plugin, _ = make_plugin(slots=3)
    names = _library(plugin, enable=enable)
    sources = [_image_bytes('pink'), _image_bytes('purple')]
    result = execute(plugin, _payload(reference_images=[{'data': _data_url(p), 'mime_type': 'image/png'} for p in sources]))
    assert _chat_request(plugin)[1] == [sources[0], *(plugin.store.read_reference(HOST, n) for n in names[1::2])]
    assert result['reference_decision']['skipped'] == 2
    plugin.context.decision.ask.assert_not_awaited()


def test_chat_photo_uses_pinned_and_no_match_does_not_fill_slots(make_plugin):
    plugin, _ = make_plugin()
    names = _library(plugin)
    from astrbot.api.provider import DecisionBooleanAnswer
    plugin.context.decision.ask.side_effect = lambda questions, **kw: {
        key: DecisionBooleanAnswer(0.01) for key in questions
    }

    async def run():
        assert '正在' in await _command(plugin.photo_shortcut(Event(), '码头'))
        return await _finish_one(plugin)

    task = asyncio.run(run())
    plugin.context.decision.ask.assert_awaited_once()
    assert _chat_request(plugin)[1] == [plugin.store.read_reference(HOST, n) for n in names[1::2]]
    assert plugin.store.task_detail(task.id)['reference_decision']['status'] == 'no_match'


def test_collage_same_basename_different_roles_repeatable_across_nodes(make_plugin):
    plugin, _ = make_plugin(slots=2)
    names = _library(plugin)
    guest = plugin.store.local_persona_id(GUEST)
    _add_refs(plugin, GUEST, 'yellow', 'red', 'blue', 'green')
    plugin.store.update_reference(guest, names[2], {'pinned': True})
    plugin.raw_config['providers'].append(dict(plugin.raw_config['providers'][0], id='wide', reference_image_limit=5))
    bind_nodes(plugin)
    cfg = plugin.scheduler.config_getter()
    pg = service(plugin)

    async def prepare():
        task, main, others = await pg._task(_payload(companion_ids=[GUEST]), cfg, dry_run=True)
        await pg._prepare(task, main, others, cfg, provider=cfg.providers[0])
        return task

    task = asyncio.run(prepare())
    narrow, wide = [plugin.scheduler._plan_attempt_request(task, node, cfg) for node in cfg.providers]
    assert narrow.total == 2 and narrow.decision['truncated'] == 1 and narrow.decision['skipped'] == 5
    assert wide.total == 4 and wide.decision['truncated'] == 0 and wide.decision['skipped'] == 4
    assert wide.persona_groups == ((HOST, 3), (GUEST, 1))
    assert _names(wide.decision, 'pinned') == [names[1], names[3], names[2]]
    assert _names(wide.decision, 'selected') == [names[2]]
    plugin.context.decision.ask.assert_awaited_once()


def test_defaults_runtime_and_studio_validation():
    from imago_fusion.core.config import load_config
    from imago_fusion.integrations.web_settings import SettingsError, settings_snapshot, save_settings
    schema = json.loads((ROOT / '_conf_schema.json').read_text())[GROUP]['items']
    expected = dict(enable=False, provider_id='', mode='tags', max_dynamic=2, skip_with_external=True)
    # The prompt lives in prompt_config; it is projected into runtime only, never double-saved.
    assert asdict(load_config({}).reference_decision) == {**expected, 'prompt': ''}
    assert expected == settings_snapshot({}, [])["settings"][GROUP]
    assert {key: field['default'] for key, field in schema.items()} == expected
    assert schema['skip_with_external']['type'] == 'bool'
    raw = type('Local', (dict,), {'save_config': lambda self: None})()
    for bad in ({'mode': 'unknown'}, {'max_dynamic': 0}, {'max_dynamic': 9}, {'max_dynamic': True},
                {'provider_id': '********'}, {'enable': 'false'}, {'skip_with_external': 'false'},
                {'skip_with_external': 0}, {'skip_with_external': None}):
        with pytest.raises(SettingsError):
            save_settings(raw, {GROUP: bad}, [])
        assert raw == {}
    for enabled in (True, False):
        fields = dict(enable=enabled, provider_id='decision-1', mode='vision', max_dynamic=8)
        raw.clear()
        saved = save_settings(raw, {GROUP: fields}, [])['settings'][GROUP]  # 1.6.0 group without the new key.
        assert raw[GROUP] == fields
        assert saved == {**fields, 'skip_with_external': True}
        assert asdict(load_config(raw).reference_decision) == {**saved, 'prompt': ''}
        for skip in (False, True):
            saved = save_settings(raw, {GROUP: {'skip_with_external': skip}}, [])['settings'][GROUP]
            assert saved == raw[GROUP] == {**fields, 'skip_with_external': skip}
            assert asdict(load_config(raw).reference_decision) == {**saved, 'prompt': ''}


def test_host_auto_registration_features_and_reload(tmp_path, monkeypatch):
    from astrbot.core.message.interactive_ui import ViewSpec
    from astrbot.core.star.base import star_map
    from astrbot.core.star.context import Context
    from imago_fusion import main

    metadata = yaml.safe_load((ROOT / 'metadata.yaml').read_text())
    assert metadata['astrbot_version'] == '>=4.30.3,<5' and metadata['name'] == 'imago_fusion'
    assert (ROOT / 'pages/webui/index.html').exists() and not (ROOT / 'views').exists()
    assert star_map[main.ImagoFusion.__module__].star_cls_type is main.ImagoFusion
    view = ViewSpec.model_validate(metadata['pages'][0])
    config = type('Local', (dict,), {})(providers=[])
    config.schema = json.loads((ROOT / '_conf_schema.json').read_text())
    context = SimpleNamespace(registered_web_apis=[], get_registered_star=lambda name: SimpleNamespace(views=[view]))
    context.register_web_api = Context.register_web_api.__get__(context)
    monkeypatch.setattr(main.StarTools, 'get_data_dir', lambda *args: tmp_path)

    async def reload():
        for _ in range(2):
            instance = main.ImagoFusion(context, config)
            await instance.initialize()
            try:
                [(route, dispatch, _, _)] = context.registered_web_apis
                assert route == '/imago_fusion/<path:subpath>' and dispatch.__self__.plugin is instance
            finally:
                await instance.terminate()
    asyncio.run(reload())
    selector = config.schema[GROUP]['items']['provider_id']['_special']
    if 'icon' in ViewSpec.model_fields:
        assert selector == 'select_provider_decision' and view.icon == 'logo.png'
    else:
        assert selector == 'select_provider' and not hasattr(view, 'icon')
