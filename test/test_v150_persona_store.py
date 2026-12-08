from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from imago_fusion.core.errors import DuplicateImage
from imago_fusion.core.security import safe_component
from imago_fusion.services.persona_store import (
    MAX_SUMMARY_CHARS,
    REFERENCE_STATUS_EMPTY,
    REFERENCE_STATUS_ERROR,
    REFERENCE_STATUS_MISSING,
    PersonaReferenceError,
    PersonaStore,
)


def test_missing_storage_is_read_only(tmp_path):
    root = tmp_path / "not-created"
    store = PersonaStore(root)
    local_id = store.local_persona_id("未知角色")
    assert store.list_local_names() == []
    assert store.list_references(local_id) == []
    assert store.scan_references("legacy").status == REFERENCE_STATUS_MISSING
    assert store.get_summary(local_id, "") is None
    assert store.get_summary("legacy", "") is None
    assert store.list_tasks() == []
    assert store.get_primary_provider_id() == ""
    with pytest.raises(FileNotFoundError):
        store.reference_path(local_id, "not-created.png")
    with pytest.raises(FileNotFoundError):
        store.task_output_file("a" * 32, "not-created.png")
    with pytest.raises(FileNotFoundError):
        store.delete_local_persona("未知角色")
    with pytest.raises(FileNotFoundError):
        store.add_reference(local_id, b"dummy", "image/png")
    with pytest.raises(FileNotFoundError):
        store.set_summary(local_id, "", "不存在的角色", manual=True)
    assert not root.exists()


def test_local_crud_does_not_reuse_or_erase_host_material(tmp_path):
    store = PersonaStore(tmp_path)
    name = "合成角色 β"
    local_id = store.local_persona_id(name)
    assert local_id == "local:合成角色 β"
    assert store.persona_dir(name) == tmp_path / "persona_references" / safe_component(name)
    host_reference = store.add_reference(name, b"host-only", "image/png")
    store.set_summary(name, "宿主人设", "旧宿主摘要", manual=True)
    host_summary_path = tmp_path / "summaries.json"
    # A historical host record using the newly reserved prefix is not a local record either.
    legacy = json.loads(host_summary_path.read_text("utf-8"))
    legacy[local_id] = {"summary": "不是本地角色的旧摘要"}
    host_summary_path.write_text(json.dumps(legacy, ensure_ascii=False), "utf-8")
    old_internal_host = tmp_path / "persona_references" / safe_component(local_id)
    old_internal_host.mkdir()
    (old_internal_host / "host-only.png").write_bytes(b"reserved-looking historical host")
    raw_host_summary = host_summary_path.read_bytes()

    assert store.list_local_names() == []
    assert store.create_local_persona(f" {name} ") == {"persona_id": name, "created": True}
    assert PersonaStore(tmp_path).create_local_persona(name) == {"persona_id": name, "created": False}
    assert store.list_local_names() == [name]
    assert store.scan_references(local_id).status == REFERENCE_STATUS_EMPTY
    assert store.list_references(local_id) == []
    assert store.get_summary(local_id, "") is None
    local_reference = store.add_reference(local_id, b"local-only", "image/png")
    store.set_summary(local_id, "", "本地摘要", manual=True, reference_names=[local_reference["name"]])
    with pytest.raises(DuplicateImage):
        store.add_reference(local_id, b"local-only", "image/jpeg")
    assert store.read_reference(local_id, local_reference["name"]) == b"local-only"
    assert store.read_reference(name, host_reference["name"]) == b"host-only"
    assert store.get_summary(local_id, "")["summary"] == "本地摘要"

    store.delete_local_persona(name)
    assert store.list_local_names() == []
    assert store.get_summary(local_id, "") is None
    assert store.read_reference(name, host_reference["name"]) == b"host-only"
    assert host_summary_path.read_bytes() == raw_host_summary
    assert (old_internal_host / "host-only.png").read_bytes() == b"reserved-looking historical host"
    assert store.create_local_persona(name)["created"] is True
    assert store.get_summary(local_id, "") is None
    assert store.list_references(local_id) == []


@pytest.mark.parametrize("name", ["", "  ", ".", "..", ".hidden", "a.", "a/b", "a\\b", "a:b", "a\0b", "a\nb", "a  b", "CON", "x" * 61, "\ud800"])
def test_invalid_local_names_do_not_create_data(tmp_path, name):
    root = tmp_path / "absent"
    store = PersonaStore(root)
    with pytest.raises(ValueError):
        store.create_local_persona(name)
    with pytest.raises(ValueError):
        store.delete_local_persona(name)
    assert not root.exists()


def test_reference_reads_and_writes_reject_cross_pool_links(tmp_path):
    store = PersonaStore(tmp_path)
    target_id = store.local_persona_id("本地")
    store.create_local_persona("本地")
    saved = store.add_reference("host", b"fixture", "image/png")["name"]
    host_path = store.reference_path("host", saved)
    local_dir = store.persona_dir(target_id)
    local_dir.mkdir()
    (local_dir / "link.png").symlink_to(host_path)
    (local_dir / "inside.png").write_bytes(b"inside")
    (local_dir / "sibling.png").symlink_to(local_dir / "inside.png")
    assert store.scan_references(target_id).skipped == 2
    for name in ("link.png", "sibling.png"):
        with pytest.raises(FileNotFoundError):
            store.reference_path(target_id, name)
        with pytest.raises(FileNotFoundError):
            store.delete_reference(target_id, name)
    host_impostor = store.persona_dir("second")
    host_impostor.symlink_to(store.persona_dir("host"), target_is_directory=True)
    assert store.scan_references("second").status == REFERENCE_STATUS_ERROR
    with pytest.raises(PersonaReferenceError):
        store.list_references("second")
    with pytest.raises(NotADirectoryError):
        store.add_reference("second", b"different", "image/png")
    (store.local_personas / "冒充").symlink_to(store.persona_dir("host"), target_is_directory=True)
    assert store.list_local_names() == ["本地"]
    with pytest.raises(NotADirectoryError):
        store.delete_local_persona("冒充")
    assert host_path.read_bytes() == b"fixture"


@pytest.mark.parametrize("raw", [b'{"unfinished":', b"\xff\x00", b"[1, 2]", b'{"bad": []}'])
def test_corrupt_summary_preserves_exact_bytes_and_blocks_replacement(tmp_path, raw):
    store = PersonaStore(tmp_path)
    store.summaries.write_bytes(raw)
    with pytest.raises(ValueError, match="原字节已备份"):
        store.set_summary("new", "prompt", "summary", manual=False)
    with pytest.raises(ValueError, match="原字节已备份"):
        store.get_summary("new", "prompt")
    backups = list(tmp_path.glob("summaries.json.corrupt-*"))
    assert [backup.read_bytes() for backup in backups] == [raw]
    assert re.fullmatch(r"summaries\.json\.corrupt-\d{8}T\d{12}Z-[0-9a-f]{12}", backups[0].name)
    assert store.summaries.read_bytes() == raw


def test_corrupt_summary_backup_does_not_follow_existing_symlink(tmp_path):
    store = PersonaStore(tmp_path)
    raw = b"[not a json document]"
    store.summaries.write_bytes(raw)
    other = tmp_path / "other"
    other.write_bytes(raw)
    fake = tmp_path / "summaries.json.corrupt-20261209T010203000000Z-123456abcdef"
    fake.symlink_to(other)
    with pytest.raises(ValueError, match="原字节已备份"):
        store.get_summary("new", "")
    assert fake.is_symlink()
    assert other.read_bytes() == raw
    real, = [item for item in tmp_path.glob("summaries.json.corrupt-*") if item != fake]
    assert real.read_bytes() == raw and not real.is_symlink()


def test_corrupt_local_summary_blocks_deletion_and_preserves_references(tmp_path):
    store = PersonaStore(tmp_path)
    name = "本地"
    local_id = store.local_persona_id(name)
    store.create_local_persona(name)
    saved = store.add_reference(local_id, b"fixture", "image/png")["name"]
    sidecar = store.persona_dir(local_id).parent / "summaries.json"
    sidecar.write_bytes(b"invalid summary")
    with pytest.raises(ValueError, match="原字节已备份"):
        store.delete_local_persona(name)
    assert store.list_local_names() == [name]
    assert store.read_reference(local_id, saved) == b"fixture"
    assert next(sidecar.parent.glob("summaries.json.corrupt-*")).read_bytes() == sidecar.read_bytes()


def test_summary_length_and_failed_atomic_publish(tmp_path, monkeypatch):
    store = PersonaStore(tmp_path)
    text = "长" * MAX_SUMMARY_CHARS
    assert store.set_summary("host", "prompt", text, manual=False)["summary"] == text
    raw = store.summaries.read_bytes()
    with pytest.raises(ValueError, match="过长"):
        store.set_summary("host", "prompt", text + "。", manual=True)

    def refused(source, destination):
        assert Path(source).parent == destination.parent and source != destination
        assert json.loads(Path(source).read_text("utf-8"))["host"]["summary"] == "不会提交"
        raise PermissionError("replace denied")

    with monkeypatch.context() as patch:
        patch.setattr("imago_fusion.services.persona_store.os.replace", refused)
        with pytest.raises(PermissionError):
            store.set_summary("host", "prompt", "不会提交", manual=True)
    assert list(tmp_path.iterdir()) == [store.summaries]
    assert store.summaries.read_bytes() == raw
    assert store.get_summary("host", "changed prompt")["summary"] == text


def test_concurrent_summary_updates_in_one_store_do_not_lose_entries(tmp_path):
    store = PersonaStore(tmp_path)
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda i: store.set_summary(str(i), "prompt", f"summary {i}", manual=False), range(20)))
    assert len(json.loads(store.summaries.read_text("utf-8"))) == 20


def _delivered(store, task_id, filename="final.png", state="succeeded"):
    output = store.task_output_dir(task_id) / filename
    output.write_bytes(b"delivered synthetic image")
    assert store.record_task_outputs(task_id, [output]) == [{"file": filename, "size": output.stat().st_size}]
    store.update_task_manifest(task_id, kind="persona", state=state, stage="done", image_delivery={"attempted": True, "success": True})
    return output


def test_only_delivery_confirmed_manifest_output_is_readable(tmp_path):
    store = PersonaStore(tmp_path)
    task_id = "a" * 32
    output = _delivered(store, task_id, state="partial_success")
    (output.parent / "intermediate.png").write_bytes(b"not sent")
    assert store.task_output_file(task_id, output.name) == output
    assert store.read_task_output(task_id, output.name, max_bytes=4096) == output.read_bytes()
    with pytest.raises(OverflowError):
        store.read_task_output(task_id, output.name, max_bytes=1)
    with pytest.raises(FileNotFoundError):
        store.task_output_file(task_id, "intermediate.png")
    for name in ("../../summaries.json", "../final.png", "/tmp/final.png", "..\\final.png", "task.json", ""):
        with pytest.raises(ValueError):
            store.task_output_file(task_id, name)
    for fields in (
        {"state": "running"},
        {"state": "delivery_failed"},
        {"state": "succeeded", "image_delivery": {"attempted": False, "success": True}},
        {"image_delivery": {"attempted": True, "success": 1}},
        {"image_delivery": {"attempted": True, "success": False}, "notification_delivery": {"success": True}},
        {"image_delivery": None},
    ):
        store.update_task_manifest(task_id, **fields)
        with pytest.raises(FileNotFoundError):
            store.read_task_output(task_id, output.name)
        assert store.list_tasks()[0]["output_name"] == ""


def test_task_listing_is_bounded_projected_and_skips_invalid_manifests(tmp_path):
    store = PersonaStore(tmp_path)
    older = "1" * 32
    newer = "2" * 32
    _delivered(store, older, "one.png")
    output = _delivered(store, newer, "two.bmp")
    (output.parent / "unlisted.png").write_bytes(b"intermediate")
    for task_id, updated_at in ((older, 5), (newer, 10)):
        manifest = store.task_dir(task_id) / "task.json"
        data = json.loads(manifest.read_text("utf-8"))
        data.update(
            updated_at=updated_at,
            input_count=["bad", "not sortable"],
            persona_id="do not expose this persona",
            persona_reference_allocation={"raw persona name": 1},
            errors=["missing_results:1", {"secret": "not representable"}],
            output_count=999,
            output_bytes=999,
        )
        manifest.write_text(json.dumps(data), "utf-8")
    missing = store.task_dir("3" * 32)
    missing.mkdir()
    malformed = store.task_dir("4" * 32)
    malformed.mkdir()
    (malformed / "task.json").write_bytes(b"\xff")
    swapped = store.task_dir("5" * 32)
    swapped.mkdir()
    (swapped / "task.json").write_bytes((store.task_dir(newer) / "task.json").read_bytes())
    rows = store.list_tasks()
    assert [row["task_id"] for row in rows] == [newer, older]
    assert store.list_tasks(limit=1) == rows[:1]
    assert rows[0]["input_count"] == 0
    assert rows[0]["output_count"] == 1
    assert rows[0]["output_bytes"] == output.stat().st_size
    assert rows[0]["output_name"] == output.name
    assert rows[0]["errors"] == ["missing_results:1"]
    assert rows[0]["allocation"] == {}
    assert "persona_id" not in rows[0]


def test_task_outputs_reject_symlinks_hardlinks_and_size_mismatch(tmp_path):
    store = PersonaStore(tmp_path)
    task_id = "b" * 32
    output = _delivered(store, task_id)
    outside = tmp_path / "outside.png"
    payload = output.read_bytes()
    outside.write_bytes(payload)
    output.unlink()
    for link in (output.symlink_to, output.hardlink_to):
        link(outside)
        with pytest.raises(FileNotFoundError):
            store.task_output_file(task_id, output.name)
        assert store.list_tasks()[0]["output_count"] == 0
        output.unlink()
    output.write_bytes(payload + b"modified")
    with pytest.raises(FileNotFoundError):
        store.read_task_output(task_id, output.name)
    output.write_bytes(payload)

    manifest = store.task_dir(task_id) / "task.json"
    original = manifest.rename(manifest.with_name("private.json"))
    manifest.symlink_to(original)
    assert store.list_tasks() == []
    with pytest.raises(FileNotFoundError):
        store.read_task_output(task_id, output.name)
    manifest.unlink()
    original.rename(manifest)
    real_out = output.parent.rename(output.parent.with_name("real-outputs"))
    output.parent.symlink_to(real_out, target_is_directory=True)
    with pytest.raises(FileNotFoundError):
        store.read_task_output(task_id, output.name)
    assert store.list_tasks()[0]["output_name"] == ""
    task_dir = manifest.parent
    task_dir.rename(task_dir.with_name("real-task"))
    task_dir.symlink_to(task_dir.with_name("real-task"), target_is_directory=True)
    assert store.list_tasks() == []


def test_task_output_manifest_never_records_outside_paths(tmp_path):
    store = PersonaStore(tmp_path)
    task_id = "f" * 32
    output = _delivered(store, task_id)
    external = tmp_path / output.name
    external.write_bytes(output.read_bytes())
    assert store.record_task_outputs(task_id, [external]) == []
    with pytest.raises(FileNotFoundError):
        store.task_output_file(task_id, output.name)
