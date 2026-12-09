"""删除主节点与同名重建的端到端保存回归。"""
from unittest import mock

from imago_fusion.core.credential_binding import CredentialBindings
from imago_fusion.test.test_v143_panel import (
    RawConfig, FlakyStore, _plugin, base_config, build_app, node, save, snapshot,
)


def test_delete_primary_falls_back_and_recreation_has_no_old_binding(tmp_path):
    raw = RawConfig(base_config())
    raw['providers'] = [node(), node(id='disabled', enabled=False, fallback_order=-2),
                        node(id='incomplete', api_keys=[], fallback_order=-1),
                        node(id='later', fallback_order=9), node(id='next', fallback_order=2)]
    bindings = CredentialBindings(tmp_path)
    assert bindings.remember('main', 'https://api.invalid/v1', ['sk-main']) == (True, '')
    plugin = _plugin(raw, bindings)
    app = build_app(raw, plugin)
    status, body = save(app, {'deleted_provider_ids': ['main']})
    assert status == 200
    assert plugin.store.primary == 'next'
    assert body['data']['stored_primary_provider_id'] == 'next'
    assert body['data']['primary_provider_id'] == 'next'
    assert 'main' not in CredentialBindings(tmp_path).entries
    status, body = save(app, {'providers': [node(id='main', base_url='https://new.invalid/v1', api_keys=['sk-new'])]})
    assert status == 200
    assert body['data']['stored_primary_provider_id'] == 'next'
    assert CredentialBindings(tmp_path).origin_change_blocked('main', 'https://other.invalid/v1', ['sk-new'])


def test_delete_last_primary_clears_stored_reference():
    raw = RawConfig(base_config())
    plugin = _plugin(raw)
    app = build_app(raw, plugin)
    status, body = save(app, {'deleted_provider_ids': ['main']})
    assert status == 200
    assert plugin.store.primary == ''
    assert body['data']['stored_primary_provider_id'] == ''


def test_delete_effective_fallback_keeps_disabled_stored_primary():
    raw = RawConfig(base_config())
    raw['providers'] = [node(id='a', enabled=False), node(id='b')]
    plugin = _plugin(raw, primary='a')
    app = build_app(raw, plugin)
    assert snapshot(app)['primary_provider_id'] == 'b'
    status, _ = save(app, {'deleted_provider_ids': ['b']})
    assert status == 200
    assert plugin.store.primary == 'a'
    status, _ = save(app, {'providers': [node(id='a', enabled=True)]})
    assert status == 200
    assert snapshot(app)['primary_provider_id'] == 'a'


def test_delete_with_explicit_choice_preserves_it():
    raw = RawConfig(base_config())
    raw['providers'] = [node(), node(id='first', fallback_order=0), node(id='chosen', fallback_order=9)]
    plugin = _plugin(raw)
    app = build_app(raw, plugin)
    status, _ = save(app, {'deleted_provider_ids': ['main'], 'primary_provider_id': 'chosen'})
    assert status == 200
    assert snapshot(app)['stored_primary_provider_id'] == 'chosen'


def test_delete_primary_store_failure_rolls_back_and_keeps_binding(tmp_path):
    raw = RawConfig(base_config())
    raw['providers'].append(node(id='next'))
    bindings = CredentialBindings(tmp_path)
    assert bindings.remember('main', 'https://api.invalid/v1', ['sk-main']) == (True, '')
    plugin = _plugin(raw, bindings, store=FlakyStore(fail_times=1))
    app = build_app(raw, plugin)
    status, body = save(app, {'deleted_provider_ids': ['main']})
    assert status == 500
    assert body['error']['code'] == 'primary_store_failed'
    assert plugin.store.primary == 'main'
    assert [entry['id'] for entry in raw['providers']] == ['main', 'next']
    assert 'main' in CredentialBindings(tmp_path).entries


def test_failed_forget_cannot_authorize_old_key_at_new_host(tmp_path):
    raw = RawConfig(base_config())
    bindings = CredentialBindings(tmp_path)
    assert bindings.remember('main', 'https://api.invalid/v1', ['sk-main']) == (True, '')
    plugin = _plugin(raw, bindings)
    app = build_app(raw, plugin)
    with mock.patch.object(bindings, 'forget', return_value=('unpersisted', 'credential_binding_unpersisted')):
        status, body = save(app, {'deleted_provider_ids': ['main']})
    assert status == 200
    assert body['bindings']['unforgotten'] == ['main']
    status, body = save(app, {'providers': [node(base_url='https://new.invalid/v1')]})
    assert status == 200
    assert body['bindings']['unpersisted'] == ['main']
    assert CredentialBindings(tmp_path).origin_change_blocked('main', 'https://new.invalid/v1', ['sk-main'])
