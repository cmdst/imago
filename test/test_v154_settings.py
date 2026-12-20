"""v1.5.4 settings contract with local config only; no AstrBot/upstream calls."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from web_client import page_client

from imago_fusion.integrations import web_settings


@pytest.fixture
def config(tmp_path):
    class LocalConfig(dict):
        path = tmp_path / "settings.json"
        writes = 0
        fail_on_write = set()

        def save_config(self):
            self.writes += 1
            if self.writes == 2 and 2 in self.fail_on_write:
                raise OSError("synthetic private config path")
            self.path.write_text(json.dumps(self), encoding="utf-8")
            if self.writes in self.fail_on_write:
                raise OSError("synthetic private config path")

    raw = LocalConfig(
        providers=[{"id": "bound", "base_url": "https://example.test", "api_keys": ["node-key"]}],
        proxy_url="http://proxy-user:proxy-password@proxy.example.test:8080",
        baidu_config={"api_key": "baidu-api-key", "secret_key": "baidu-secret-key"},
    )
    raw.path.write_text(json.dumps(raw), encoding="utf-8")
    return raw


def test_snapshot_returns_named_groups_and_masks_credentials(config):
    chat = [{"id": "vision", "model": "vision-model", "type": "openai", "key": "chat-key"}]
    result = web_settings.settings_snapshot(config, chat)
    assert result["chat_providers"] == [{"id": "vision", "model": "vision-model", "type": "openai"}]
    settings = result["settings"]
    assert set(settings) == {
        "proxy_url", "log_with_bot_id", "template_override", "optimizer_config", "task_config",
        "persona_config", "storage_config", "reference_compress_config", "reference_fallback_config",
        "baidu_config", "quota_config", "reference_decision_config", "image_review_config",
        "finished_library_config", "prompt_config",
    }
    assert settings["task_config"]["inject_reference_note"] is True
    assert settings["task_config"]["inject_identity_summary"] is True
    assert settings["optimizer_config"]["optimizer_style"] == "default(通用)"
    assert settings["quota_config"]["daily_checkin_quota_min"] == 1
    assert settings["proxy_url"] == settings["baidu_config"]["api_key"] == settings["baidu_config"]["secret_key"] == "********"
    for credential in ("node-key", "proxy-user", "proxy-password", "baidu-api-key", "baidu-secret-key", "chat-key"):
        assert credential not in json.dumps(result)
    assert config.writes == 0


def test_partial_save_keeps_bound_node_and_unsubmitted_configuration(config, tmp_path):
    from imago_fusion.core.credential_binding import CredentialBindings

    bindings = CredentialBindings(tmp_path)
    assert bindings.remember("bound", "https://example.test", ["node-key"]) == (True, "")
    before_binding = (tmp_path / "node_credentials.json").read_bytes()
    before_providers = config["providers"]
    config["baidu_config"]["old_setting"] = "preserve"
    config["not_exposed"] = {"preserve": True}
    result = web_settings.save_settings(config, {"settings": {
        "log_with_bot_id": True,
        "optimizer_config": {"optimizer_style": "realistic", "vision_provider_id": "vision"},
        "baidu_config": {"api_key": "********", "secret_key": "", "enable_enhance": True},
        "proxy_url": "********",
        "quota_config": {"blacklist_ids": [" test-user ", "test-user", ""]},
        "reference_compress_config": {"target_mb": 0.1234567, "min_mb": 0},
    }}, [{"id": "vision", "model": "vision-model", "type": "openai"}])
    assert config.writes == 1
    assert config["providers"] is before_providers
    assert config["not_exposed"] == {"preserve": True}
    assert (tmp_path / "node_credentials.json").read_bytes() == before_binding
    assert config["proxy_url"] == "http://proxy-user:proxy-password@proxy.example.test:8080"
    assert config["baidu_config"] == {
        "api_key": "baidu-api-key", "secret_key": "baidu-secret-key", "old_setting": "preserve",
        "enable_enhance": True,
    }
    assert json.loads(config.path.read_text(encoding="utf-8")) == config
    assert result["settings"]["proxy_url"] == "********"
    assert result["settings"]["optimizer_config"]["optimizer_style"] == "realistic(真人实拍)"
    assert result["settings"]["optimizer_config"]["vision_provider_id"] == "vision"
    assert result["settings"]["quota_config"]["blacklist_ids"] == ["test-user"]
    assert result["settings"]["reference_compress_config"]["target_mb"] == 0.1234567
    assert result["settings"]["reference_compress_config"]["min_mb"] == 0


@pytest.mark.parametrize("field", ["enable_color_enhance", "enable_contrast_enhance", "enable_dehaze"])
def test_baidu_extensions_roundtrip_one_at_a_time(config, field):
    fields = {"enable_color_enhance", "enable_contrast_enhance", "enable_dehaze"}
    before = dict(config["baidu_config"])
    for name in fields:
        assert web_settings.settings_snapshot(config, [])["settings"]["baidu_config"][name] is False
    for value in (True, False):
        saved = web_settings.save_settings(config, {"baidu_config": {field: value}}, [])["settings"]["baidu_config"]
        assert config["baidu_config"] == {**before, field: value}
        assert json.loads(config.path.read_bytes())["baidu_config"] == {**before, field: value}
        assert saved[field] is value
        assert all(saved[name] is False for name in fields - {field})
        assert saved["api_key"] == saved["secret_key"] == "********"
    assert config.writes == 2


def test_explicit_clear_replacement_and_unmasked_proxy(config):
    result = web_settings.save_settings(config, {
        "proxy_url": "https://[::1]:8080", "baidu_config": {"clear_api_key": True, "secret_key": "new-secret"},
    }, [])
    assert result["settings"]["proxy_url"] == "https://[::1]:8080"
    assert result["settings"]["baidu_config"]["api_key"] == ""
    assert result["settings"]["baidu_config"]["secret_key"] == "********"
    assert config["baidu_config"]["secret_key"] == "new-secret"
    result = web_settings.save_settings(config, {"proxy_url": ""}, [])
    assert result["settings"]["proxy_url"] == config["proxy_url"] == ""


@pytest.mark.parametrize(("patch", "code"), [
    ({"task_config": {"llm_retry": 2.5}}, "invalid_settings"),
    ({"task_config": {"llm_retry": 6}}, "invalid_settings"),
    ({"persona_config": {"max_companions": True}}, "invalid_settings"),
    ({"optimizer_config": {"optimizer_style": "nonexistent"}}, "invalid_settings"),
    ({"reference_compress_config": {"min_mb": float("nan")}}, "invalid_settings"),
    ({"reference_fallback_config": {"caption_max_chars": 79}}, "invalid_settings"),
    ({"baidu_config": {"clear_api_key": "true"}}, "invalid_settings"),
    ({"baidu_config": {"enable_color_enhance": "true"}}, "invalid_settings"),
    ({"baidu_config": {"enable_contrast_enhance": 1}}, "invalid_settings"),
    ({"baidu_config": {"enable_dehaze": None}}, "invalid_settings"),
    ({"quota_config": {"blacklist_ids": ["user", 1]}}, "invalid_settings"),
    ({"quota_config": {"daily_checkin_quota_min": 4}}, "invalid_settings"),
    ({"quota_config": None}, "invalid_settings"),
    ({"proxy_url": "socks5://proxy.example.test:8080"}, "invalid_proxy_url"),
    ({"proxy_url": "http://proxy.example.test:65536"}, "invalid_proxy_url"),
    ({"proxy_url": "http://secret:secret@proxy.example.test/?token=secret"}, "invalid_proxy_url"),
    ({"proxy_url": "http://********@proxy.example.test:8080"}, "invalid_proxy_url"),
    ({"providers": [{"id": "bound", "base_url": "https://evil.example.test"}]}, "unknown_settings_field"),
    ({"primary_provider_id": "bound"}, "unknown_settings_field"),
    ({"optimizer_config": {"base_url": "https://evil.example.test"}}, "unknown_settings_field"),
])
def test_invalid_patch_does_not_apply_any_field(config, patch, code):
    before = config.path.read_bytes()
    with pytest.raises(web_settings.SettingsError) as caught:
        web_settings.save_settings(config, {"settings": {"log_with_bot_id": True, **patch}}, [])
    assert caught.value.status == 400
    assert caught.value.code == code
    assert "secret" not in str(caught.value)
    assert config == json.loads(before)
    assert config.path.read_bytes() == before
    assert config.writes == 0


@pytest.mark.parametrize("fail_rollback", [False, True])
def test_save_failure_restores_memory_and_reports_disk_outcome(config, fail_rollback):
    before = config.path.read_bytes()
    config["task_config"] = None  # explicit null versus absent must survive rollback
    config.fail_on_write = {1, 2} if fail_rollback else {1}
    with pytest.raises(web_settings.SettingsError) as caught:
        web_settings.save_settings(config, {"log_with_bot_id": True, "task_config": {"generation_timeout": 120}}, [])
    assert caught.value.status == 500
    assert caught.value.code == "config_write_failed"
    assert "synthetic private" not in str(caught.value)
    assert caught.value.extra == {"rollback": "failed" if fail_rollback else "ok", "config_restored": not fail_rollback}
    assert config == {**json.loads(before), "task_config": None}
    assert config.writes == 2
    persisted = json.loads(config.path.read_bytes())
    assert persisted["task_config"] == ({"generation_timeout": 120} if fail_rollback else None)
    assert ("log_with_bot_id" in persisted) is fail_rollback


def test_legacy_credentials_or_unrecognized_fields_never_echo(config):
    config["proxy_url"] = "bad://very-secret@proxy.example.test/?s=another-secret"
    config["baidu_config"]["another_legacy_secret"] = "undocumented-secret"
    result = web_settings.settings_snapshot(config, [])
    assert result["settings"]["proxy_url"] == "********"
    assert "secret" not in json.dumps(result).replace("secret_key", "")
    with pytest.raises(web_settings.SettingsError) as caught:
        web_settings.save_settings(config, {"baidu_config": {"undocumented-secret": "x"}}, [])
    assert "undocumented-secret" not in str(caught.value)
    assert caught.value.field == "baidu_config"


def test_noop_patch_does_not_require_persistence():
    raw = {"baidu_config": {"secret_key": "private"}}
    assert web_settings.save_settings(raw, {"baidu_config": {"secret_key": "********"}}, [])["settings"]["baidu_config"]["secret_key"] == "********"
    with pytest.raises(web_settings.SettingsError) as caught:
        web_settings.save_settings(raw, {"proxy_url": "http://proxy.example.test:8080"}, [])
    assert caught.value.code == "config_unsupported"
    assert "proxy_url" not in raw


def test_pageapi_get_and_post_bridge_responses(config):
    from imago_fusion.integrations.web_api import PageAPI

    provider = SimpleNamespace(meta=lambda: SimpleNamespace(id="chat", model="chat-model", type="openai"))
    decision = SimpleNamespace(meta=lambda: SimpleNamespace(id="decide", model="boolean", type="native"))
    context = SimpleNamespace(
        get_all_providers=lambda: [provider], provider_manager=SimpleNamespace(decision_provider_insts=[decision]),
    )
    api = PageAPI(SimpleNamespace(raw_config=config, context=context))

    async def exercise():
        async with page_client(api) as client:
            get = await client.get("/settings")
            save = await client.post("/settings/save", json={"settings": {"task_config": {"generation_timeout": 120}}})
            invalid = await client.post("/settings/save", json={"settings": {"task_config": {"generation_timeout": 20}}})
            malformed = await client.post("/settings/save", content="{not json", headers={"Content-Type": "application/json"})
        for response, expected_timeout in ((get, 300), (save, 120)):
            assert response.status_code == 200
            body = response.json()
            assert body["data"] == {key: value for key, value in body.items() if key != "data"}
            view = body["data"]
            assert view["success"] is view["ok"] is True
            assert view["settings"]["task_config"]["generation_timeout"] == expected_timeout
            assert view["chat_providers"] == [{"id": "chat", "model": "chat-model", "type": "openai"}]
            assert view["decision_providers"] == [
                {"id": "decide", "model": "boolean", "type": "native"}, *view["chat_providers"],
            ]
            assert "providers" not in view
        assert invalid.status_code == malformed.status_code == 400
        error = invalid.json()
        assert error["success"] is error["ok"] is False
        assert error["error"]["field"] == "task_config.generation_timeout"
        assert config.writes == 1

    asyncio.run(exercise())
