"""IMAGO 1.5.3 WebAPI contract: Quart requests, fake upstream and local synthetic config."""
from __future__ import annotations

import asyncio
import copy
import json
import socket
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from quart import Quart

from imago_fusion.core.config import load_config
from imago_fusion.core.credential_binding import CredentialBindings, group_fingerprint, origin_of
from imago_fusion.integrations import node_probe
from imago_fusion.integrations.web_api import MASKED_SECRET, PageAPI


NEW_KEY = "synthetic-new-test-key"
SAVED_KEY = "synthetic-stored-test-key"
BASE = "https://models.example.test/v1"
OTHER_BASE = "https://other.example.test/v1"


class LocalConfig(dict):
    def __init__(self, path, **data):
        super().__init__(data)
        self.path = path
        self.writes = 0
        self.fail_on_write = set()
        self.path.write_text(json.dumps(self), encoding="utf-8")

    def save_config(self):
        self.writes += 1
        if self.writes == 2 and 2 in self.fail_on_write:
            raise OSError("private-disk-error")
        self.path.write_text(json.dumps(self), encoding="utf-8")
        if self.writes in self.fail_on_write:
            raise OSError("private-disk-error")

    def persisted(self):
        return json.loads(self.path.read_text(encoding="utf-8"))


class FakeUpstream:
    def __init__(self):
        self.status = 200
        self.chunks = [b'{"data":[{"id":"sample-model"}]}']
        self.content_length = None
        self.resolutions = []
        self.sessions = []
        self.requests = []
        self.reads = 0

    async def resolve(self, url, *, block_private):
        self.resolutions.append((url, block_private))
        return url, None

    async def iter_chunked(self, _size):
        self.reads += 1
        for chunk in self.chunks:
            yield chunk

    @asynccontextmanager
    async def session(self, **options):
        self.sessions.append(options)
        yield SimpleNamespace(get=self.get)

    @asynccontextmanager
    async def get(self, url, **options):
        self.requests.append((url, options))
        yield SimpleNamespace(
            status=self.status, content_length=self.content_length, content=self,
            headers={"Location": f"https://redirect.example.test/{NEW_KEY}"},
        )


def provider(**overrides):
    return {
        "id": "saved", "api_type": "openai_chat", "base_url": BASE,
        "api_keys": [SAVED_KEY], "enabled": False, "arbitrary_legacy_data": {"preserve": 1},
        **overrides,
    }


@pytest.fixture
def env(tmp_path, monkeypatch):
    def unexpected_io(*args, **kwargs):
        pytest.fail("unexpected non-mocked HTTP or DNS in WebAPI test")

    monkeypatch.setattr(node_probe.aiohttp, "ClientSession", unexpected_io)
    monkeypatch.setattr(socket, "getaddrinfo", unexpected_io)
    native = provider(id="native", api_type="astrbot_native", base_url="", api_keys=[], astrbot_provider_id="stub")
    config = LocalConfig(
        tmp_path / "config.json", providers=[provider(), native],
        proxy_url="http://proxy.example.test:8080", arbitrary={"keep": True},
        task_config={"generation_timeout": 99, "max_concurrent_tasks": 3},
        reference_compress_config={"target_mb": 0.1234567},
        baidu_config={"api_key": "synthetic-baidu-key", "secret_key": "synthetic-baidu-secret"},
    )
    bindings = CredentialBindings(tmp_path)
    store = SimpleNamespace(get_primary_provider_id=lambda: "saved")
    context = SimpleNamespace(get_all_providers=lambda: [])
    plugin = SimpleNamespace(raw_config=config, bindings=bindings, store=store, context=context)
    upstream = FakeUpstream()
    api = PageAPI(plugin, probe_session_factory=upstream.session, probe_resolver=upstream.resolve)
    app = Quart(__name__)
    app.add_url_rule("/providers", view_func=api.providers)
    app.add_url_rule("/providers/test", view_func=api.test_provider, methods=["POST"])
    app.add_url_rule("/providers/toggle", view_func=api.toggle_setting, methods=["POST"])

    def call(route, body=None):
        async def run():
            client = app.test_client()
            response = await (client.get(route) if body is None else client.post(route, json=body))
            return response.status_code, await response.get_json()
        return asyncio.run(run())

    return SimpleNamespace(config=config, bindings=bindings, upstream=upstream, api=api, call=call)


def probe(env, **overrides):
    body = {"api_type": "openai_chat", "base_url": BASE, "api_keys": [NEW_KEY], "enable_proxy": False}
    status, result = env.call("/providers/test", {**body, **overrides})
    assert status == 200
    assert result["data"] == {key: value for key, value in result.items() if key != "data"}
    assert set(result) - {"code"} == {"success", "message", "models", "elapsed_ms", "data"}
    assert type(result["success"]) is bool and isinstance(result["models"], list)
    assert isinstance(result["elapsed_ms"], int) and result["elapsed_ms"] >= 0
    text = json.dumps(result, ensure_ascii=False)
    assert NEW_KEY not in text and SAVED_KEY not in text
    return result


@pytest.mark.parametrize("api_type", ["openai_chat", "openai_image", "xai_image", "gemini_official"])
def test_standard_read_only_model_get(env, api_type):
    gemini = api_type == "gemini_official"
    if gemini:
        env.upstream.chunks = [b'{"models":[{"name":"models/gemini-test"},{"name":"models/gemini-test"}],"nextPageToken":"unused"}']
    result = probe(env, api_type=api_type, base_url=f"{BASE}/", api_keys=[NEW_KEY, SAVED_KEY + "-rotation"])
    assert result["success"] is True
    assert result["models"] == (["gemini-test"] if gemini else ["sample-model"])
    [(url, options)] = env.upstream.requests
    assert url == f"{BASE}/models"
    assert options["allow_redirects"] is False and "proxy" not in options
    auth = options["headers"]
    assert auth["x-goog-api-key" if gemini else "Authorization"] == (NEW_KEY if gemini else f"Bearer {NEW_KEY}")
    assert ("Authorization" in auth) == (not gemini)
    assert env.upstream.sessions[0]["trust_env"] is False
    assert env.upstream.sessions[0]["timeout"].total == node_probe.TIMEOUT_SECONDS
    assert not env.bindings.path.exists() and env.config.writes == 0


def test_envelope_handles_empty_lists_and_sanitizes_models(env):
    env.config["proxy_url"] = "http://fixture:my%2Dproxy%2Dpassword@proxy.example.test:8080"
    env.upstream.chunks = [json.dumps({"data": [
        {"id": "openai/release:2026"}, {"id": "openai/release:2026"},
        {"id": NEW_KEY}, {"id": "prefix/" + NEW_KEY}, {"id": "html<script>"},
        {"id": "ok-model", "api_key": NEW_KEY}, {"id": SAVED_KEY},
        {"id": "prefix/synthetic-baidu-key"}, {"id": "synthetic-baidu-secret"},
        {"id": "my-proxy-password"}, {"id": "prefix/sk-project-mock-value-only"},
        {"id": "xai-synthetic-fixture-only"}, {"id": "eyJmockPayload.fixture.signature"},
    ]}).encode()]
    assert probe(env)["models"] == ["openai/release:2026", "ok-model"]
    env.upstream.chunks = [b'{"data":[]}']
    assert probe(env)["models"] == []
    assert probe(env)["success"] is True


@pytest.mark.parametrize("api_type", ["astrbot_native", "custom_endpoint", "dashscope_multimodal"])
def test_unsupported_types_never_request(env, api_type):
    assert probe(env, api_type=api_type, base_url="")["code"] == "unsupported"
    assert env.upstream.requests == []


@pytest.mark.parametrize("overrides,code", [
    ({"id": "new-draft"}, "node_not_found"),
    ({"id": False}, "invalid_id"),
    ({"api_type": "unknown"}, "invalid_api_type"),
    ({"enable_proxy": "true"}, "invalid_request"),
    ({"api_keys": NEW_KEY}, "invalid_api_keys"),
    ({"api_keys": ["bad\r\nkey"]}, "invalid_api_keys"),
    ({"api_keys": [MASKED_SECRET, " "]}, "api_keys_required"),
    ({"base_url": "https://user@example.test"}, "invalid_base_url"),
    ({"base_url": "https://example.test/path?query"}, "invalid_base_url"),
    ({"base_url": "https://example.test/path#fragment"}, "invalid_base_url"),
    ({"base_url": "https://[::1]bad.example.test/path"}, "invalid_base_url"),
    ({"base_url": "file:///ignored"}, "invalid_base_url"),
    ({"unexpected": True}, "invalid_request"),
])
def test_probe_invalid_inputs_are_200_without_network(env, overrides, code):
    result = probe(env, **overrides)
    assert result["code"] == code and result["success"] is False
    assert not env.upstream.resolutions and not env.upstream.requests


def test_saved_key_requires_persisted_binding_and_same_node_origin_protocol(env):
    assert probe(env, id="saved", api_keys=[])["code"] == "credential_binding_unregistered"
    assert not env.upstream.requests
    assert env.bindings.remember("saved", BASE, [SAVED_KEY]) == (True, "")
    binding_data = env.bindings.path.read_bytes()
    status, result = env.call("/providers/test", {
        "id": "saved", "api_type": "openai_chat", "base_url": BASE.replace("/v1", "/compatible"),
        "enable_proxy": False,
    })
    assert status == 200 and result["data"]["success"]
    assert SAVED_KEY not in json.dumps(result)
    assert env.upstream.requests[0][1]["headers"]["Authorization"] == f"Bearer {SAVED_KEY}"
    for base_url in (OTHER_BASE, BASE.replace("https", "http"), BASE.replace("/v1", ":8443/v1")):
        assert probe(env, id="saved", base_url=base_url, api_keys=[MASKED_SECRET])["code"] == "cross_host_requires_keys"
    assert probe(env, id="saved", api_type="gemini_official", api_keys=[])["code"] == "protocol_changed_requires_keys"
    assert probe(env, id="saved", base_url=OTHER_BASE)["success"] is True
    assert env.upstream.requests[-1][1]["headers"]["Authorization"] == f"Bearer {NEW_KEY}"
    assert len(env.upstream.requests) == 2
    assert env.bindings.path.read_bytes() == binding_data and env.config.writes == 0


@pytest.mark.parametrize("damage,code", [
    ("missing", "credential_binding_unregistered"), ("invalid", "credential_binding_unreadable"),
    ("different-origin-on-disk", "credential_origin_changed"),
])
def test_in_memory_binding_never_substitutes_for_disk(env, damage, code):
    assert env.bindings.remember("saved", BASE, [SAVED_KEY]) == (True, "")
    path = env.bindings.path
    if damage == "missing":
        path.unlink()
    elif damage == "invalid":
        path.write_text("not valid json", encoding="utf-8")
    else:
        path.write_text(path.read_text(encoding="utf-8").replace("models.example.test", "other.example.test"),
                        encoding="utf-8")
    assert probe(env, id="saved", api_keys=[])["code"] == code
    assert not env.upstream.requests


def test_resubmitting_old_key_as_new_or_rotating_cannot_cross_origin(env):
    assert env.bindings.remember("saved", BASE, [SAVED_KEY]) == (True, "")
    assert probe(env, base_url=OTHER_BASE, api_keys=[SAVED_KEY])["code"] == "cross_host_requires_keys"
    assert probe(env, api_type="openai_image", api_keys=[SAVED_KEY])["code"] == "protocol_changed_requires_keys"
    assert env.bindings.remember("saved", BASE, ["synthetic-rotated-key"]) == (True, "")
    env.config["providers"][0]["api_keys"] = ["synthetic-rotated-key"]
    assert probe(env, base_url=OTHER_BASE, api_keys=[SAVED_KEY])["code"] == "cross_host_requires_keys"
    assert not env.upstream.requests


def test_legacy_bound_fingerprint_is_not_a_cross_origin_credential(env):
    path = env.bindings.path
    path.write_text(json.dumps({"version": 1, "nodes": {"saved": {
        "origin": origin_of(BASE), "key_fingerprint": group_fingerprint([SAVED_KEY]),
    }}}), encoding="utf-8")
    unchanged = path.read_bytes()
    assert probe(env, id="saved", api_keys=[])["success"]
    env.config["providers"][0]["api_keys"] = []  # Only the legacy fingerprint now knows the old key.
    assert probe(env, base_url=OTHER_BASE, api_keys=[SAVED_KEY])["code"] == "cross_host_requires_keys"
    assert probe(env, base_url=OTHER_BASE, api_keys=[NEW_KEY, SAVED_KEY])["code"] == "cross_host_requires_keys"
    assert path.read_bytes() == unchanged and len(env.upstream.requests) == 1


def test_proxy_and_network_flags_are_independent(env):
    assert probe(env, enable_proxy=True)["success"]
    assert env.upstream.requests[-1][1]["proxy"] == env.config["proxy_url"]
    assert env.upstream.resolutions[-1] == (f"{BASE}/models", True)
    env.config["storage_config"] = {"block_private_networks": False}
    assert probe(env, enable_proxy=False)["success"]
    assert "proxy" not in env.upstream.requests[-1][1]
    assert env.upstream.resolutions[-1] == (f"{BASE}/models", False)


@pytest.mark.parametrize("status,code", [
    (302, "redirect_blocked"), (401, "authentication_failed"), (403, "authentication_failed"),
    (404, "models_unavailable"), (405, "models_unavailable"), (429, "rate_limited"), (503, "upstream_failed"),
])
def test_errors_never_read_or_return_upstream_body(env, status, code):
    env.upstream.status = status
    env.upstream.chunks = [f"upstream-secret-body {NEW_KEY}".encode()]
    result = probe(env)
    assert not result["success"] and result["code"] == code and result["models"] == []
    assert "upstream-secret-body" not in json.dumps(result)
    assert env.upstream.reads == 0 and len(env.upstream.requests) == 1


def test_real_address_guard_with_synthetic_dns_and_mock_transport(env, monkeypatch):
    env.api._probe_resolver = None
    queried = []
    addresses = ["93.184.216.34"]  # Synthetic resolution; fake session never connects.

    async def fake_getaddrinfo(self, host, port, *, type):
        queried.append((host, port))
        return [(socket.AF_INET, type, 0, "", (address, port)) for address in addresses]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", fake_getaddrinfo)
    assert probe(env, enable_proxy=True)["success"]
    [(url, options)] = env.upstream.requests
    assert queried == [("models.example.test", 443)]
    assert url == "https://93.184.216.34:443/v1/models"
    assert options["headers"]["Host"] == "models.example.test"
    assert options["server_hostname"] == "models.example.test"
    assert options["proxy"] == env.config["proxy_url"]
    addresses.append("127.0.0.1")
    assert probe(env, enable_proxy=True)["code"] == "network_blocked"
    addresses.clear()
    assert probe(env, base_url="http://models.example.test/v1")["code"] == "network_blocked"
    assert len(env.upstream.requests) == 1


def test_ipv6_literal_guard_and_canonical_host_header(env, monkeypatch):
    env.api._probe_resolver = None
    address = "2606:4700:4700::1111"  # Not contacted.

    async def fake_getaddrinfo(self, host, port, *, type):
        return [(socket.AF_INET6, type, 0, "", (host, port, 0, 0))]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", fake_getaddrinfo)
    assert probe(env, base_url="https://[::1]:8443/v1")["code"] == "network_blocked"
    assert probe(env, base_url=f"https://[{address}]:8443/v1")["success"]
    [(url, options)] = env.upstream.requests
    assert url == f"https://[{address}]:8443/v1/models"
    assert options["headers"]["Host"] == f"[{address}]:8443"
    assert "server_hostname" not in options


def test_parse_body_limits_and_timeout_are_safe(env, monkeypatch):
    env.upstream.chunks = [b"invalid upstream text"]
    assert probe(env)["code"] == "invalid_response"
    env.upstream.content_length = node_probe.MAX_RESPONSE_BYTES + 1
    assert probe(env)["code"] == "response_too_large"
    assert env.upstream.reads == 1
    env.upstream.content_length = None
    env.upstream.chunks = [b"x" * node_probe.MAX_RESPONSE_BYTES, b"y"]
    assert probe(env)["code"] == "response_too_large"

    async def stalled_resolver(*args, **kwargs):
        await asyncio.Future()

    env.api._probe_resolver = stalled_resolver
    monkeypatch.setattr(node_probe, "TIMEOUT_SECONDS", 0.01)
    assert probe(env)["code"] == "timeout"
    assert len(env.upstream.requests) == 3


def test_catalog_exposes_supported_types_and_task_debug(env):
    status, body = env.call("/providers")
    assert status == 200
    types = {item["value"] for item in body["catalog"]["api_types"] if item["supports_model_probe"]}
    assert types == {"openai_chat", "openai_image", "gemini_official", "xai_image"}
    group = next(group for group in body["catalog"]["groups"] if group["key"] == "task_config")
    assert group["payload"] == "task"
    assert [(field["key"], field["type"], field["default"]) for field in group["fields"]] == [
        ("debug_mode", "bool", False),
    ]
    assert body["task"] == {"debug_mode": False}


@pytest.mark.parametrize("body,key,index", [
    ({"id": "saved", "field": "enabled", "value": True}, "providers", 0),
    ({"id": "saved", "field": "enable_proxy", "value": True}, "providers", 0),
    ({"id": "native", "field": "stream", "value": True}, "providers", 1),
    ({"group": "task", "field": "debug_mode", "value": True}, "task_config", None),
    ({"group": "baidu", "field": "enable_enhance", "value": True}, "baidu_config", None),
    ({"group": "baidu", "field": "enable_color_enhance", "value": True}, "baidu_config", None),
    ({"group": "baidu", "field": "enable_contrast_enhance", "value": False}, "baidu_config", None),
    ({"group": "baidu", "field": "enable_dehaze", "value": True}, "baidu_config", None),
    ({"group": "reference_compress", "field": "enable", "value": False}, "reference_compress_config", None),
    ({"group": "reference_fallback", "field": "notify_user", "value": False}, "reference_fallback_config", None),
])
def test_toggle_persists_exactly_one_field_without_touching_binding(env, body, key, index):
    config = env.config
    assert env.bindings.remember("saved", BASE, [SAVED_KEY]) == (True, "")
    bindings_before = env.bindings.path.read_bytes()
    expected = copy.deepcopy(dict(config))
    group = expected.setdefault(key, {}) if index is None else expected[key][index]
    group[body["field"]] = body["value"]
    status, result = env.call("/providers/toggle", body)
    assert status == 200 and result["value"] is body["value"]
    assert result["data"]["value"] is body["value"] and result["data"]["success"] is True
    assert config == expected == config.persisted() and config.writes == 1
    assert env.bindings.path.read_bytes() == bindings_before
    assert SAVED_KEY not in json.dumps(result) and "synthetic-baidu" not in json.dumps(result)
    if key == "task_config":
        assert load_config(config).debug_mode is True


@pytest.mark.parametrize("body,code", [
    ({"id": "saved", "field": "enabled", "value": 1}, "invalid_request"),
    ({"id": "saved", "field": "enabled", "value": "true"}, "invalid_request"),
    ({"id": "saved", "field": "enabled", "value": True, "group": "task"}, "invalid_request"),
    ({"id": "saved", "field": "api_keys", "value": True}, "invalid_field"),
    ({"id": "saved", "field": "stream", "value": True}, "stream_unsupported"),
    ({"id": "unknown", "field": "enabled", "value": False}, "node_not_found"),
    ({"group": "baidu", "field": "secret_key", "value": False}, "invalid_field"),
    ({"group": "reference_compress", "field": "max_edge", "value": False}, "invalid_field"),
    ({"group": "task_config", "field": "debug_mode", "value": True}, "invalid_field"),
])
def test_toggle_rejects_invalid_requests_without_changing_config(env, body, code):
    before = copy.deepcopy(dict(env.config))
    status, result = env.call("/providers/toggle", body)
    assert 400 <= status < 500 and result["error"]["code"] == code
    assert env.config == before == env.config.persisted() and env.config.writes == 0


def test_enable_requires_existing_complete_saved_node_and_unique_id(env):
    env.config["providers"][0]["api_keys"] = []
    body = {"id": "saved", "field": "enabled", "value": True}
    assert env.call("/providers/toggle", body)[1]["error"]["code"] == "node_incomplete"
    env.config["providers"].append(provider())
    assert env.call("/providers/toggle", body)[1]["error"]["code"] == "duplicate_id"
    assert probe(env, id="saved", api_keys=[])["code"] == "duplicate_id"
    assert env.config.writes == 0


@pytest.mark.parametrize("fail_rollback", [False, True])
def test_toggle_restores_absent_group_on_persist_failure(env, fail_rollback):
    before = copy.deepcopy(dict(env.config))
    env.config.fail_on_write = {1, 2} if fail_rollback else {1}
    status, result = env.call("/providers/toggle", {
        "group": "reference_fallback", "field": "notify_user", "value": False,
    })
    assert status == 500 and result["error"]["code"] == "config_write_failed"
    assert result["error"]["rollback"] == ("failed" if fail_rollback else "ok")
    assert result["error"]["config_restored"] is (not fail_rollback)
    assert "private-disk-error" not in json.dumps(result)
    assert env.config == before and env.config.writes == 2
    assert (env.config.persisted() == before) is (not fail_rollback)
