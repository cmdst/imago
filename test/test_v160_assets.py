"""Synthetic local fixtures only; no web framework, real provider or outbound request."""
from __future__ import annotations

import asyncio
import base64
import json
import os
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from imago_fusion.integrations import reference_assets as assets
from imago_fusion.services.persona_store import REFERENCE_STATUS_ERROR, PersonaStore

_DEFAULT = {"pinned": False, "tags": [], "note": ""}
_SUGGESTED = {"tags": ["半身", "室内"], "note": "浅色背景下的侧面构图。"}


def _reply(fields=None):
    return SimpleNamespace(role="assistant", completion_text=json.dumps(_SUGGESTED if fields is None else fields))


def _png(index=0):
    image = Image.new("RGBA", (640, 320), (index, 42, 255, 128))
    stream = BytesIO()
    exif = Image.Exif()
    exif[270] = "metadata-must-not-leave"
    image.save(stream, format="PNG", exif=exif.tobytes())
    return stream.getvalue()


@pytest.fixture
def plugin(tmp_path):
    return SimpleNamespace(
        store=PersonaStore(tmp_path),
        raw_config={"optimizer_config": {"vision_provider_id": "vision-fixture"}},
        context=SimpleNamespace(llm_generate=AsyncMock(return_value=_reply())),
    )


def _add(plugin, persona_id="fixture", index=0):
    return plugin.store.add_reference(persona_id, _png(index), "image/png")["name"]


def _edit(plugin, name, fields, persona_id="fixture"):
    return asyncio.run(assets.update_asset(plugin, persona_id, name, fields))["reference"]


def test_legacy_scan_writes_nothing_partial_edits_survive_reopen(plugin, tmp_path):
    store = plugin.store
    directory = store.persona_dir("fixture")
    directory.mkdir(parents=True)
    name = "旧图 甲.png"
    original = _png()
    (directory / name).write_bytes(original)
    store.set_summary("fixture", "persona", "手写摘要", manual=True, reference_names=[name])
    before = set(tmp_path.rglob("*"))
    summary_bytes = store.summaries.read_bytes()
    expected = {"name": name, "size": len(original), **_DEFAULT}
    assert store.list_references("fixture") == [expected]
    assert store.scan_references("fixture").entries == (expected,)
    assert set(tmp_path.rglob("*")) == before
    assert _edit(plugin, name, {"pinned": True}) == {"name": name, **_DEFAULT, "pinned": True}
    assert _edit(plugin, name, {"tags": [" 半身 ", "半身", "侧面"], "note": "浅色  外套"}) == {
        "name": name, "pinned": True, "tags": ["半身", "侧面"], "note": "浅色 外套",
    }
    _edit(plugin, name, {"pinned": False, "tags": []})
    assert PersonaStore(tmp_path).list_references("fixture") == [{**expected, "note": "浅色 外套"}]
    assert _edit(plugin, name, {"note": ""}) == {"name": name, **_DEFAULT}
    assert list(directory.iterdir()) == [directory / name]  # rollback scanner sees no sidecars
    assert (directory / name).read_bytes() == original
    assert store.summaries.read_bytes() == summary_bytes
    plugin.context.llm_generate.assert_not_awaited()


def test_delete_and_reupload_never_restore_stale_metadata_or_cross_pools(plugin, tmp_path):
    store = plugin.store
    store.create_local_persona("fixture")
    local_id = store.local_persona_id("fixture")
    name = _add(plugin)
    assert _add(plugin, local_id) == name
    _edit(plugin, name, {"note": "宿主"})
    _edit(plugin, name, {"note": "本地"}, local_id)
    assert store.list_references(local_id)[0]["note"] == "本地"
    assert store.list_references("fixture")[0]["note"] == "宿主"
    store.delete_local_persona("fixture")
    assert not store.persona_dir(local_id).parent.exists()
    store.create_local_persona("fixture")
    _add(plugin, local_id)
    assert store.list_references(local_id)[0]["note"] == ""
    assert store.list_references("fixture")[0]["note"] == "宿主"
    store.delete_reference("fixture", name)
    assert not list(tmp_path.rglob("*.json"))
    _add(plugin)
    _edit(plugin, name, {"pinned": True})
    store.reference_path("fixture", name).unlink()  # simulate a pre-sidecar release deleting a file
    _add(plugin)
    assert not store.list_references("fixture")[0]["pinned"]


@pytest.mark.parametrize("patch", [
    {}, {"other": 1}, {"pinned": 1}, {"tags": "文字"}, {"tags": [None]}, {"tags": [" "]},
    {"tags": ["甲"] * 13}, {"tags": ["乙" * 25]}, {"note": None}, {"note": "长" * 161},
    {"note": "\ud800"}, {"note": "x\x00y"}, {"note": "https://fixture.invalid/path"},
    {"note": "data:image/jpeg;base64,AAAA"}, {"tags": ["Bearer fixture-token"]},
])
def test_invalid_patch_cannot_write(plugin, tmp_path, patch):
    name = _add(plugin)
    with pytest.raises(assets.AssetError) as caught:
        _edit(plugin, name, patch)
    assert (caught.value.status, caught.value.code) == (400, "invalid_reference_metadata")
    assert caught.value.message == str(caught.value)
    assert not list(tmp_path.rglob("*.json"))


def test_limits_are_inclusive_and_failed_replace_preserves_previous_record(plugin, tmp_path, monkeypatch):
    name = _add(plugin)
    fields = {"tags": [chr(65 + i) + "甲" * 23 for i in range(12)], "note": "好" * 160}
    _edit(plugin, name, fields)
    path, = tmp_path.rglob("*.json")
    raw = path.read_bytes()
    assert path.stat().st_mode & 0o077 == 0
    assert json.loads(raw) == {**_DEFAULT, **fields}

    def refuse(src, dst, *, src_dir_fd, dst_dir_fd):
        assert src != dst and src_dir_fd == dst_dir_fd
        raise PermissionError("fixture-private-error")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", refuse)
        with pytest.raises(assets.AssetError) as error:
            _edit(plugin, name, {"pinned": True})
    assert error.value.status == 500 and "fixture-private-error" not in str(error.value)
    assert path.read_bytes() == raw and list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("name", ["", "..", "../image.png", "/image.png", "dir\\image.png", "a\x00", "\ud800", "missing.png"])
def test_invalid_or_missing_image_cannot_trigger_batch(plugin, name):
    _add(plugin)
    with pytest.raises(assets.AssetError):
        _edit(plugin, name, {"pinned": True})
    with pytest.raises(assets.AssetError):
        asyncio.run(assets.auto_tag(plugin, "fixture", name))
    plugin.context.llm_generate.assert_not_awaited()


@pytest.mark.parametrize("mode", ["image_link", "image_hardlink", "sidecar_link", "sidecar_hardlink", "parent_link", "bad_json"])
def test_link_and_corruption_rejection_preserves_originals(plugin, tmp_path, mode):
    name = _add(plugin)
    store = plugin.store
    image = store.reference_path("fixture", name)
    _edit(plugin, name, {"note": "不可覆写"})
    path, = tmp_path.rglob("*.json")
    target = image if mode.startswith("image_") else path
    if mode == "bad_json":
        path.write_bytes(b"{")
    elif mode == "parent_link":
        parent = path.parent
        moved = parent.rename(tmp_path / "moved")
        parent.symlink_to(moved, target_is_directory=True)
    else:
        original = target.rename(tmp_path / "moved")
        if mode.endswith("hardlink"):
            target.hardlink_to(original)
        else:
            target.symlink_to(original)
    before = (image.read_bytes(), path.read_bytes())
    with pytest.raises(assets.AssetError):
        _edit(plugin, name, {"note": "尝试替换"})
    with pytest.raises(assets.AssetError):
        asyncio.run(assets.auto_tag(plugin, "fixture", name))
    if not mode.startswith("image_"):
        assert store.scan_references("fixture").status == REFERENCE_STATUS_ERROR
    assert (image.read_bytes(), path.read_bytes()) == before
    plugin.context.llm_generate.assert_not_awaited()


def test_single_vision_only_receives_metadata_free_jpeg_and_preserves_pin(plugin):
    name = _add(plugin)
    _add(plugin, index=1)
    _edit(plugin, name, {"pinned": True})
    original = plugin.store.read_reference("fixture", name)
    result = asyncio.run(assets.auto_tag(plugin, "fixture", name))
    assert result == {"updated": [{"name": name, "pinned": True, **_SUGGESTED}], "failed": 0, "remaining": 0, "skipped": 0}
    call = plugin.context.llm_generate.await_args.kwargs
    assert call["chat_provider_id"] == "vision-fixture" and call["request_max_retries"] == 1
    assert name not in call["prompt"] and "fixture" not in call["system_prompt"]
    url, = call["image_urls"]
    assert url.startswith("data:image/jpeg;base64,")
    jpeg = base64.b64decode(url.split(",", 1)[1], validate=True)
    assert b"metadata-must-not-leave" not in jpeg and len(jpeg) <= 128 * 1024
    with Image.open(BytesIO(jpeg)) as image:
        assert image.format == "JPEG" and image.size == (280, 140) and not image.getexif()
    assert plugin.store.read_reference("fixture", name) == original
    assert asyncio.run(assets.auto_tag(plugin, "fixture", name))["skipped"] == 1
    plugin.context.llm_generate.assert_awaited_once()


def test_batch_partial_failure_and_bounded_remainder(plugin, monkeypatch):
    names = sorted(_add(plugin, index=i) for i in range(6))
    _edit(plugin, names[0], {"tags": ["手写标签"]})
    _edit(plugin, names[1], {"note": "手写备注"})
    monkeypatch.setattr(assets, "_BATCH_LIMIT", 3)
    plugin.context.llm_generate.side_effect = [RuntimeError("private-provider-payload"), _reply(), _reply({"tags": []})]
    result = asyncio.run(assets.auto_tag(plugin, "fixture"))
    assert result == {"updated": [{"name": names[3], "pinned": False, **_SUGGESTED}], "skipped": 2, "failed": 2, "remaining": 1}
    assert plugin.context.llm_generate.await_count == 3
    rows = plugin.store.list_references("fixture")
    assert rows[0]["tags"] == ["手写标签"] and rows[1]["note"] == "手写备注"
    assert all(not rows[i]["tags"] and not rows[i]["note"] for i in (2, 4, 5))


@pytest.mark.parametrize("response", [
    "not-json", "```json\n{}\n```", "x" * 4097, '{"tags":["x"],"note":"first","note":"second"}',
    '{"tags":["x"],"note":"valid","pinned":true}', '{"tags":["x"],"note":"/home/private/file"}',
    '{"tags":[],"note":"no tags"}', '{"tags":["x"],"note":""}', '{"tags":[true],"note":"wrong type"}',
    '{"tags":["x"],"note":"https://fixture.invalid/"}', '{"tags":["x"],"note":"provider-private"}',
    '{"tags":["x"],"note":"local-private"}', '{"tags":["x"],"note":"data:image/jpeg;base64,AAAA"}',
])
def test_untrusted_model_response_is_not_returned_or_stored(plugin, tmp_path, response):
    name = _add(plugin)
    plugin.raw_config["baidu_config"] = {"api_key": "local-private"}
    host = SimpleNamespace(provider_config={"key": ["provider-private"], "modalities": ["text", "image"]})
    plugin.context.provider_manager = SimpleNamespace(get_provider_by_id=AsyncMock(return_value=host))
    plugin.context.llm_generate.return_value = SimpleNamespace(role="assistant", completion_text=response)
    assert asyncio.run(assets.auto_tag(plugin, "fixture", name)) == {"updated": [], "failed": 1, "skipped": 0, "remaining": 0}
    plugin.context.llm_generate.assert_awaited_once()
    assert not list(tmp_path.rglob("*.json"))


def test_no_provider_and_bad_images_never_call_vision(plugin):
    name = plugin.store.add_reference("fixture", b"broken raster", "image/png")["name"]
    with pytest.raises(ValueError):
        assets.thumbnail_url(b"broken raster")
    assert asyncio.run(assets.auto_tag(plugin, "fixture", name))["failed"] == 1
    plugin.raw_config = {}
    with pytest.raises(assets.AssetError) as error:
        asyncio.run(assets.auto_tag(plugin, "fixture"))
    assert error.value.code == "vision_not_configured" and error.value.status == 400
    plugin.context.llm_generate.assert_not_awaited()


@pytest.mark.parametrize("provider,code", [
    (None, "vision_unavailable"),
    (SimpleNamespace(provider_config={"modalities": ["text"]}), "vision_unsupported"),
])
def test_unavailable_or_text_only_provider_rejected_before_image_dispatch(plugin, provider, code):
    _add(plugin)
    plugin.context.provider_manager = SimpleNamespace(get_provider_by_id=AsyncMock(return_value=provider))
    with pytest.raises(assets.AssetError) as error:
        asyncio.run(assets.auto_tag(plugin, "fixture"))
    assert error.value.code == code
    plugin.context.llm_generate.assert_not_awaited()


@pytest.mark.parametrize("change", ["edit", "edit_then_clear", "replace"])
def test_late_suggestion_cannot_overwrite_concurrent_manual_changes(plugin, change):
    name = _add(plugin)

    async def intervene(**_kwargs):
        if change == "replace":
            plugin.store.delete_reference("fixture", name)
            assert _add(plugin) == name
        else:
            await assets.update_asset(plugin, "fixture", name, {"note": "人工修改"})
            if change == "edit_then_clear":
                await assets.update_asset(plugin, "fixture", name, {"note": ""})
        return _reply()

    plugin.context.llm_generate.side_effect = intervene
    result = asyncio.run(assets.auto_tag(plugin, "fixture"))
    assert result == {"updated": [], "failed": 0, "skipped": 1, "remaining": 0}
    item, = plugin.store.list_references("fixture")
    assert item["tags"] == [] and item["note"] == ("人工修改" if change == "edit" else "")


def test_provider_timeout_is_bounded_and_external_cancellation_propagates(plugin, monkeypatch):
    name = _add(plugin)

    async def stalled(**_kwargs):
        await asyncio.Event().wait()

    plugin.context.llm_generate.side_effect = stalled
    monkeypatch.setattr(assets, "_IMAGE_SECONDS", 0.1)
    assert asyncio.run(assets.auto_tag(plugin, "fixture", name))["failed"] == 1
    plugin.context.llm_generate.side_effect = asyncio.CancelledError()
    monkeypatch.setattr(assets, "_IMAGE_SECONDS", 10)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(assets.auto_tag(plugin, "fixture", name))
    assert plugin.store.list_references("fixture")[0]["tags"] == []
