"""The Studio, AstrBot schema and runtime must agree without rewriting v1.7.1."""
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from imago_fusion.core.config import load_config
from imago_fusion.integrations.web_settings import (
    SettingsError,
    save_settings,
    settings_snapshot,
)


class Config(dict):
    save_config = Mock()


def test_additive_defaults_and_partial_updates():
    schema = json.loads((Path(__file__).parents[1] / '_conf_schema.json').read_text())
    cfg = Config(optimizer_config={'optimizer_prompt': '保留旧规则'},
                 reference_fallback_config={'caption_prompt': '旧识图规则'},
                 reference_compress_config={'target_mb': .23712})
    before = repr(cfg)
    settings = settings_snapshot(cfg, [])['settings']
    runtime = load_config(cfg)
    for key in ('finished_library_config', 'prompt_config'):
        assert settings[key] == {name: spec['default'] for name, spec in schema[key]['items'].items()}
    assert not runtime.smart_parameters and not runtime.finished_library.enable
    assert runtime.finished_library.cooldown_seconds == 3600 and before == repr(cfg)
    assert runtime.prompt_rules == settings['prompt_config']
    assert all(rule == '' for rule in runtime.prompt_rules.values())
    for flag in (True, False):
        save_settings(cfg, {'finished_library_config': {'enable': flag, 'cooldown_seconds': 0},
                            'optimizer_config': {'smart_parameters': flag},
                            'prompt_config': {'decision': '规则 {{scene}}'}}, [])
        updated = load_config(cfg)
        assert updated.finished_library.enable is updated.smart_parameters is flag
        assert updated.finished_library.cooldown_seconds == 0
        assert updated.reference_decision.prompt == '规则 {{scene}}'
        assert updated.optimizer_prompt == '保留旧规则'
        assert updated.reference_fallback.caption_prompt == '旧识图规则'
        assert updated.reference_compress.target_mb == .23712
    for patch in ({'finished_library_config': {'cooldown_seconds': 604801}},
                  {'finished_library_config': {'enable': 'true'}}, {'prompt_config': {'decision': []}},
                  {'prompt_config': {'decision': 'x' * 16001}}):
        with pytest.raises(SettingsError):
            save_settings(cfg, patch, [])
    assert load_config(cfg).reference_decision.prompt == '规则 {{scene}}'
