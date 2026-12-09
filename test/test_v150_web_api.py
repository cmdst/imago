from __future__ import annotations

import asyncio
import base64
import copy
import io
import json
from types import SimpleNamespace

import pytest
from PIL import Image
from quart import Quart

from imago_fusion.core.credential_binding import CredentialBindings
from imago_fusion.integrations import web_api
from imago_fusion.services.persona_store import PersonaStore
from imago_fusion.services.quota_store import QuotaStore


class Config(dict):
    writes = 0
    on_save = None

    def save_config(self):
        self.writes += 1
        if self.on_save:
            self.on_save()
        self.persisted = copy.deepcopy(dict(self))


class Plugin:
    def __init__(self, root):
        self.store = PersonaStore(root)
        self.quota_store = QuotaStore(root, today_provider=lambda: "2026-01-01")
        self.bindings = CredentialBindings(root)
        self.raw_config = Config()
        self.context = SimpleNamespace(get_all_providers=lambda: [])
        self.host = {"宿主人设": "说明", "空人设": ""}
        self.rebuild_calls = []

    async def list_persona_ids(self):
        return list(self.host)

    async def get_persona_prompt(self, persona_id):
        return self.host.get(persona_id, "")

    async def rebuild_summary(self, persona_id, reference_names=None):
        self.rebuild_calls.append((persona_id, reference_names))
        return "重建摘要"


@pytest.fixture
def env(tmp_path):
    plugin = Plugin(tmp_path / "new-data")
    api = web_api.PageAPI(plugin)
    app = Quart(__name__)
    for path, method, handler in (
        ("personas", "GET", api.personas), ("personas/create", "POST", api.create_local_persona),
        ("personas/delete", "POST", api.delete_local_persona), ("detail", "GET", api.detail),
        ("upload", "POST", api.upload), ("delete", "POST", api.delete), ("preview", "GET", api.preview),
        ("summary", "POST", api.set_summary), ("rebuild", "POST", api.rebuild),
        ("tasks", "GET", api.tasks), ("task-image", "GET", api.task_image),
        ("providers", "GET", api.providers), ("providers/save", "POST", api.save_providers),
        ("providers/rename", "POST", api.rename_provider),
        ("quotas", "GET", api.quotas), ("quotas/save", "POST", api.save_quotas),
    ):
        app.add_url_rule(f"/imago_fusion/{path}", path, handler, methods=[method])

    def call(path, *, query=None, body=None):
        async def run():
            client = app.test_client()
            route = f"/imago_fusion/{path}"
            result = await (client.get(route, query_string=query) if body is None else client.post(route, json=body))
            return result.status_code, await result.get_json()
        return asyncio.run(run())

    return plugin, call


def image_bytes(size=(640, 320), format="PNG"):
    with Image.new("RGB", size, "blue") as image, io.BytesIO() as buffer:
        image.save(buffer, format)
        return buffer.getvalue()


def upload(name, data, mime="image/png"):
    return {"persona_id": name, "images": [{"data": base64.b64encode(data).decode("ascii"), "mime_type": mime}]}


def task_image(plugin, task_id, filename, data, *, state="succeeded", delivered=True):
    result = plugin.store.task_output_dir(task_id) / filename
    result.write_bytes(data)
    plugin.store.update_task_manifest(
        task_id, state=state, kind="draw", stage="delivery", output_count=99,
        outputs=[{"file": filename, "size": len(data)}], persona_id="not-for-web",
        image_delivery={"attempted": True, "success": delivered},
        persona_reference_allocation={"names": ["not-for-web"]},
    )
    return result


def test_read_only_empty_paths_do_not_create_directories(env):
    plugin, call = env
    assert call("personas")[1]["sources"] == {"宿主人设": "persona", "空人设": "persona"}
    assert call("detail", query={"persona_id": "空人设"})[1]["references"] == []
    assert call("detail", query={"persona_id": "未创建"})[0] == 404
    assert call("preview", query={"persona_id": "宿主人设", "filename": "404.png"})[0] == 404
    assert call("tasks")[1]["tasks"] == []
    assert call("task-image", query={"task_id": "a" * 32, "name": "404.png"})[0] == 404
    assert call("quotas")[1]["quotas"] == []
    assert not plugin.store.root.exists()


def test_local_lifecycle_and_selected_summary_uses_internal_id(env):
    plugin, call = env
    post = {"name": "本地角色"}
    assert call("personas/create", body=post)[1]["created"] is True
    assert call("personas/create", body=post)[1]["created"] is False
    assert call("personas")[1]["sources"]["本地角色"] == "local"
    result = call("upload", body=upload("本地角色", image_bytes()))[1]
    filename = result["references"][0]["name"]
    assert call("summary", body={"persona_id": "本地角色", "summary": "手工摘要"})[0] == 200
    detail = call("detail", query={"persona_id": "本地角色"})[1]
    assert (detail["source"], detail["prompt"], detail["summary"], detail["summary_manual"]) == (
        "local", "", "手工摘要", True,
    )
    assert call("rebuild", body={"persona_id": "本地角色", "reference_names": [filename]})[0] == 200
    assert plugin.rebuild_calls == [("local:本地角色", [filename])]
    assert call("delete", body={"persona_id": "本地角色", "filename": filename})[0] == 200
    assert call("personas/delete", body={"persona_id": "本地角色"})[0] == 200
    assert call("personas/delete", body={"persona_id": "本地角色"})[0] == 404
    assert call("detail", query={"persona_id": "本地角色"})[0] == 404
    assert plugin.store.list_local_names() == []


def test_host_collision_and_reference_ownership_fail_closed(env):
    plugin, call = env
    plugin.store.create_local_persona("空人设")
    data = image_bytes()
    local = plugin.store.add_reference("local:空人设", data, "image/png")["name"]
    host = plugin.store.add_reference("宿主人设", data, "image/png")["name"]
    assert call("personas")[1]["sources"]["空人设"] == "persona"
    assert call("personas/create", body={"name": "空人设"})[0] == 409
    assert call("personas/delete", body={"persona_id": "空人设"})[0] == 409
    assert call("detail", query={"persona_id": "空人设"})[1]["references"] == []
    for target, expected in (("空人设", 404), ("不存在", 404), ("LOCAL:空人设", 400)):
        assert call("preview", query={"persona_id": target, "filename": host})[0] == expected
        assert call("delete", body={"persona_id": target, "filename": host})[0] == expected
        assert call("rebuild", body={"persona_id": target, "reference_names": [host]})[0] == expected
    assert call("rebuild", body={"persona_id": "宿主人设", "reference_names": ["../other.png"]})[0] == 400
    assert plugin.rebuild_calls == []
    assert plugin.store.reference_path("local:空人设", local).is_file()
    assert plugin.store.reference_path("宿主人设", host).is_file()


def test_host_name_reserves_local_casefold_without_redirecting_material_access(env):
    plugin, call = env
    plugin.host["Alice"] = "host prompt"

    async def case_insensitive_lookup(name):
        return next((prompt for key, prompt in plugin.host.items() if key.casefold() == name.casefold()), "")

    plugin.get_persona_prompt = case_insensitive_lookup
    plugin.store.create_local_persona("ALICE")
    listed = call("personas")[1]["sources"]
    assert listed["Alice"] == "persona" and "ALICE" not in listed
    assert call("personas/create", body={"name": "alice"})[0] == 409
    assert call("detail", query={"persona_id": "ALICE"})[0] == 404
    assert call("personas/delete", body={"persona_id": "ALICE"})[0] == 404
    assert plugin.store.list_local_names() == ["ALICE"]


def test_preview_and_delete_never_follow_a_cross_persona_directory(env):
    plugin, call = env
    data = image_bytes()
    filename = plugin.store.add_reference("宿主人设", data, "image/png")["name"]
    host_directory = plugin.store.persona_dir("宿主人设")
    plugin.store.persona_dir("空人设").symlink_to(host_directory, target_is_directory=True)
    params = {"persona_id": "空人设", "filename": filename}
    assert call("preview", query=params)[0] == 404
    assert call("delete", body=params)[0] == 404
    assert plugin.store.reference_path("宿主人设", filename).read_bytes() == data


def test_preview_default_360_jpeg_and_full_uses_actual_image_type(env):
    plugin, call = env
    png = image_bytes((640, 320))
    filename = call("upload", body=upload("宿主人设", png))[1]["references"][0]["name"]
    query = {"persona_id": "宿主人设", "filename": filename}
    status, result = call("preview", query=query)
    assert status == 200
    assert result["mime_type"] == "image/jpeg"
    assert result["data_url"] == f"data:image/jpeg;base64,{result['base64_data']}"
    with Image.open(io.BytesIO(base64.b64decode(result["base64_data"]))) as image:
        assert image.size == (360, 180)
        assert image.format == "JPEG"
    path = plugin.store.reference_path("宿主人设", filename)
    # The MIME response comes from content rather than the file suffix.
    mislabelled = path.with_suffix(".jpg")
    mislabelled.write_bytes(png)
    status, result = call("preview", query={**query, "filename": mislabelled.name, "size": "full"})
    assert status == 200 and result["mime_type"] == "image/png"
    assert base64.b64decode(result["base64_data"]) == png
    assert call("preview", query={**query, "size": "unexpected"})[0] == 400


def test_upload_and_preview_fail_closed_on_bytes_pixels_and_mime(env, monkeypatch):
    plugin, call = env
    png = image_bytes()
    body = upload("宿主人设", png)
    body["images"] += upload("宿主人设", png, "image/jpeg")["images"]
    assert call("upload", body=body)[0] == 415
    assert plugin.store.list_references("宿主人设") == []
    assert call("upload", body=upload("宿主人设", b"<svg onload='x'/>", "image/svg+xml"))[0] == 415
    filename = plugin.store.add_reference("宿主人设", png, "image/png")["name"]
    query = {"persona_id": "宿主人设", "filename": filename, "size": "full"}
    with monkeypatch.context() as limited:
        limited.setattr(web_api, "MAX_PANEL_IMAGE_PIXELS", 100)
        assert call("preview", query=query)[0] == 413
        assert call("upload", body=upload("宿主人设", png))[0] == 413
    with monkeypatch.context() as limited:
        limited.setattr(web_api, "MAX_PANEL_IMAGE_BYTES", 100)
        assert call("preview", query=query)[0] == 413
        assert call("upload", body=upload("宿主人设", png))[0] == 413
    path = plugin.store.reference_path("宿主人设", filename)
    path.write_bytes(b"\x89PNG\r\n\x1a\ninvalid")
    assert call("preview", query=query)[0] == 415
    assert call("preview", query={**query, "size": "thumb"})[0] == 415


def test_task_listing_limit_only_delivered_outputs_and_sanitized_projection(env):
    plugin, call = env
    task_image(plugin, "a" * 32, "final.bmp", image_bytes(format="BMP"))
    task_image(plugin, "b" * 32, "early.png", image_bytes(), delivered=False)
    status, result = call("tasks", query={"limit": "not-an-int"})
    assert status == 200
    assert "not-for-web" not in json.dumps(result)
    rows = {row["task_id"]: row for row in result["tasks"]}
    assert (rows["a" * 32]["output_name"], rows["a" * 32]["output_count"]) == ("final.bmp", 1)
    assert (rows["b" * 32]["output_name"], rows["b" * 32]["output_count"]) == ("", 0)
    assert len(call("tasks", query={"limit": "0"})[1]["tasks"]) == 1
    query = {"task_id": "a" * 32, "name": "final.bmp"}
    assert call("task-image", query=query)[1]["mime_type"] == "image/jpeg"
    assert call("task-image", query={**query, "size": "full"})[1]["mime_type"] == "image/bmp"
    assert call("task-image", query={"task_id": "b" * 32, "name": "early.png"})[0] == 404


def test_task_image_checks_allowlist_symlink_and_size(env, monkeypatch):
    plugin, call = env
    task_id = "a" * 32
    path = task_image(plugin, task_id, "delivered.png", image_bytes())
    other = path.with_name("not-listed.png")
    other.write_bytes(path.read_bytes())
    query = {"task_id": task_id, "name": path.name}
    assert call("task-image", query={**query, "name": other.name})[0] == 404
    assert call("task-image", query={**query, "task_id": "../../etc"})[0] == 404
    assert call("task-image", query={**query, "name": "../delivered.png"})[0] == 400
    with monkeypatch.context() as limited:
        limited.setattr(web_api, "MAX_PANEL_IMAGE_BYTES", 8)
        assert call("task-image", query=query)[0] == 413
    path.unlink()
    path.symlink_to(other)
    assert call("task-image", query=query)[0] == 404


def node(id="main", **overrides):
    return {
        "id": id, "enabled": True, "api_type": "openai_image", "base_url": "https://base.invalid/v1",
        "api_keys": ["KEY_TEST"], "model": "model-test", **overrides,
    }


def test_disabled_node_is_visible_and_can_be_deleted_with_receipt(env):
    plugin, call = env
    plugin.raw_config["providers"] = [node("disabled", enabled=False), node("live")]
    plugin.store.set_primary_provider_id("disabled")
    assert plugin.bindings.remember("disabled", "https://base.invalid/v1", ["KEY_TEST"])[0]
    view = call("providers")[1]
    assert view["data"] == {key: value for key, value in view.items() if key != "data"}
    assert view["data"]["success"] is True
    assert any(row["id"] == "disabled" and not row["enabled"] for row in view["providers"])
    assert view["primary_provider_id"] == "live"
    status, result = call("providers/save", body={"deleted_provider_ids": ["disabled"]})
    assert status == 200
    assert result["bindings"]["forgotten"] == ["disabled"]
    assert result["data"] == {key: value for key, value in result.items() if key != "data"}
    assert result["data"]["success"] is True
    assert plugin.store.get_primary_provider_id() == "live"
    assert [row["id"] for row in result["providers"]] == ["live"]


def test_rename_preserves_row_and_binding_history_without_authorizing_new_origin(env):
    plugin, call = env
    old_url, changed_url = "https://base.invalid/v1", "https://host-panel.invalid/v1"
    raw = plugin.raw_config
    raw.update(providers=[node(base_url=changed_url, extra={"unchanged": True})], template_override=True)
    plugin.store.set_primary_provider_id("main/model-test")
    assert plugin.bindings.remember("main", old_url, ["KEY_TEST"])[0]
    before = copy.deepcopy(plugin.bindings.entries["main"])
    result = call("providers/rename", body={"id": "main", "new_id": "renamed"})
    assert result[0] == 200, result
    assert result[1]["renamed_provider_id"] == "renamed"
    assert result[1]["bindings"]["state"] == "renamed"
    assert result[1]["data"] == {key: value for key, value in result[1].items() if key != "data"}
    assert result[1]["data"]["success"] is True
    assert "KEY_TEST" not in json.dumps(result)
    assert plugin.raw_config.persisted["providers"] == [node("renamed", base_url=changed_url, extra={"unchanged": True})]
    assert plugin.store.get_primary_provider_id() == "renamed/model-test"
    reloaded = CredentialBindings(plugin.store.root)
    assert reloaded.entries == {"renamed": before}
    assert reloaded.check(SimpleNamespace(**node("renamed", base_url=changed_url)))[0] is False
    assert reloaded.check(SimpleNamespace(**node("renamed", base_url=old_url)))[0] is True


def test_disabled_rename_keeps_its_key_binding_and_does_not_activate_it(env):
    plugin, call = env
    plugin.raw_config["providers"] = [node("disabled", enabled=False), node("live")]
    plugin.store.set_primary_provider_id("disabled")
    assert plugin.bindings.remember("disabled", "https://base.invalid/v1", ["KEY_TEST"])[0]
    status, body = call("providers/rename", body={"id": "disabled", "new_id": "still-disabled"})
    assert status == 200 and body["bindings"]["state"] == "renamed"
    assert plugin.raw_config.persisted["providers"][0] == node("still-disabled", enabled=False)
    assert body["stored_primary_provider_id"] == "still-disabled"
    assert body["primary_provider_id"] == "live"
    assert body["providers"][0]["primary_disabled"] is True
    assert plugin.bindings.check(SimpleNamespace(**node("still-disabled")))[0] is True
    assert "disabled" not in plugin.bindings.entries


def test_disabled_template_primary_can_be_renamed_and_then_deleted(env):
    plugin, call = env
    plugin.raw_config.update(providers=[node("live"), node("template")], template_override=True)
    plugin.store.set_primary_provider_id("template/model-override")
    view = call("providers")[1]
    assert view["primary_provider_id"] == view["stored_primary_node_id"] == "template"
    plugin.raw_config["providers"][1]["enabled"] = False
    status, body = call("providers/rename", body={"id": "template", "new_id": "renamed"})
    assert status == 200, body
    assert body["stored_primary_provider_id"] == "renamed/model-override"
    assert body["stored_primary_node_id"] == "renamed"
    assert body["primary_provider_id"] == "live"
    assert body["providers"][1]["primary_disabled"] is True
    status, body = call("providers/save", body={"deleted_provider_ids": ["renamed"]})
    assert status == 200, body
    assert body["stored_primary_provider_id"] == "live"
    assert body["primary_provider_id"] == "live"


def test_rename_preflight_never_writes_on_unsafe_changes_or_stale_destination(env):
    plugin, call = env
    plugin.raw_config["providers"] = [node(), node("ambiguous/model")]
    assert plugin.bindings.remember("stale", "https://base.invalid/v1", ["KEY_TEST"])[0]
    assert call("providers/rename", body={"id": "main", "new_id": "else", "base_url": "https://host.invalid"})[0] == 400
    assert call("providers/rename", body={"id": "main", "new_id": "ambiguous"})[0] == 409
    assert call("providers/rename", body={"id": "main", "new_id": "stale"})[1]["error"]["code"] == "binding_rename_conflict"
    assert plugin.raw_config.writes == 0
    assert [row["id"] for row in plugin.raw_config["providers"]] == ["main", "ambiguous/model"]


def test_rename_without_binding_stays_unregistered(env):
    plugin, call = env
    plugin.raw_config["providers"] = [node()]
    status, result = call("providers/rename", body={"id": "main", "new_id": "renamed"})
    assert status == 200 and result["bindings"]["state"] == "absent"
    assert plugin.bindings.check(SimpleNamespace(**node("renamed")))[0] is False
    assert not plugin.store.root.exists()


@pytest.mark.parametrize("stage", ["config_write_failed", "primary_store_failed", "binding_rename_failed"])
def test_rename_failure_preserves_persisted_config_primary_and_binding(env, monkeypatch, stage):
    plugin, call = env
    raw = plugin.raw_config
    raw["providers"] = [node()]
    raw.save_config()
    plugin.store.set_primary_provider_id("main")
    assert plugin.bindings.remember("main", "https://base.invalid/v1", ["KEY_TEST"])[0]
    path = plugin.store.root / "node_credentials.json"
    before = path.read_bytes()

    def fail_once(callback):
        fired = False
        def wrapped(*args):
            nonlocal fired
            if not fired:
                fired = True
                raise OSError("test failure")
            return callback(*args)
        return wrapped

    if stage == "config_write_failed":
        monkeypatch.setattr(raw, "save_config", fail_once(raw.save_config))
    elif stage == "primary_store_failed":
        monkeypatch.setattr(plugin.store, "set_primary_provider_id", fail_once(plugin.store.set_primary_provider_id))
    else:
        monkeypatch.setattr(plugin.bindings, "rename", fail_once(plugin.bindings.rename))
    status, result = call("providers/rename", body={"id": "main", "new_id": "renamed"})
    assert (status, result["error"]["code"], result["error"]["rollback"]) == (500, stage, "ok")
    assert raw["providers"] == raw.persisted["providers"] == [node()]
    assert plugin.store.get_primary_provider_id() == "main"
    assert path.read_bytes() == before


def test_quota_delete_is_explicit_and_protected_rows_reject_atomically(env):
    plugin, call = env
    plugin.raw_config["quota_config"] = {"blacklist_ids": ["blocked"], "unlimited_whitelist_ids": ["unlimited"]}
    assert call("quotas/save", body={"quotas": [{"user_id": "a", "quota": 2}, {"user_id": "b", "quota": 3}]})[0] == 200
    status, updated = call("quotas/save", body={"quotas": [{"user_id": "b", "quota": 5}], "deleted_user_ids": ["blocked"]})
    assert status == 400 and updated["error"]["code"] == "quota_policy_row"
    assert call("quotas/save", body={"quotas": [{"user_id": "b", "quota": 5}], "deleted_user_ids": ["b"]})[0] == 400
    assert call("quotas/save", body={"deleted_user_ids": 1})[0] == 400
    assert {row["user_id"]: row["quota"] for row in call("quotas")[1]["quotas"]}["b"] == 3
    assert call("quotas/save", body={"quotas": [{"user_id": "b", "quota": 5}]})[0] == 200
    assert any(row["user_id"] == "a" for row in call("quotas")[1]["quotas"])
    status, result = call("quotas/save", body={"deleted_user_ids": ["a"]})
    assert status == 200
    assert {row["user_id"]: row["quota"] for row in result["quotas"]} == {"b": 5, "blocked": 0, "unlimited": 0}
