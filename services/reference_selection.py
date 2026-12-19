"""One model decision per task, independent of each drawing node's capacity."""
from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass
from functools import partial
from itertools import zip_longest
from typing import Any

from ..core.config import available_providers
from ..core.models import ImageInput
from ..core.prompt_snapshot import configured_secrets, redact_snapshot_text
from ..integrations.reference_decision import select_references
from . import persona_store


@dataclass(frozen=True, slots=True)
class Selection:
    # Positions, never filenames, identify assets: different roles may share a file.
    pinned: dict[int, dict]
    selected: dict[int, dict]
    candidates: int
    anchor_count: int
    mode: str
    status: str
    fallback: bool
    # A collage reserves one marked pin per role before uploads. Untagged legacy
    # portraits then precede extra pins, but are never reported as user pins.
    before_uploads: int
    identity_order: tuple[int, ...]
    scene: dict | None = None
    # Number of higher-ranked outfits before the chosen scene image. Manual scenes go first.
    scene_rank: int = 0

    def include_scene(self, free: int | None) -> bool:
        return bool(self.scene and (not self.scene["has_image"] or free is None or free > self.scene_rank))

    def allocate(self, size: int, budget: int, groups):
        """Reserve by rank, then restore consecutive role blocks for the relationship prompt."""
        sent = list(self.identity_order[:budget])
        free = budget - len(sent)
        if self.mode != "off":
            sent.extend(list(self.selected)[:free])
        elif free:
            # With the switch off, rotate across roles after reserving their anchors.
            options = []
            reserved = set(sent)
            offset = 0
            for _, length in groups or [("", size)]:
                pool = [i for i in range(offset, offset + length) if i not in reserved]
                if pool:
                    options.append(pool)
                offset += length
            while options and free:
                for pool in options:
                    if not free:
                        break
                    sent.append(pool.pop(random.randrange(len(pool))))
                    free -= 1
                options = [pool for pool in options if pool]
        if not groups:
            return sent, ()
        positions = [group for group, (_, length) in enumerate(groups) for _ in range(length)]
        sent.sort(key=positions.__getitem__)
        counts = [0] * len(groups)
        for i in sent:
            counts[positions[i]] += 1
        return sent, tuple((name, n) for (name, _), n in zip(groups, counts))

    def snapshot(self, sent: list[int], *, text_only: bool = False, scene_sent: bool = False) -> dict:
        anchors = [self.pinned[i] for i in sent if i in self.pinned]
        chosen = [self.selected[i] for i in sent if i in self.selected]
        return {
            "mode": self.mode, "status": "text_only" if text_only else self.status,
            "fallback": self.fallback, "pinned": anchors, "selected": chosen,
            "skipped": self.candidates - (len(sent) - len(anchors)) - int(scene_sent and not self.scene["manual"]),
            **({"scene": {**self.scene, "applied": scene_sent}} if self.scene and not text_only else {}),
            "truncated": 0 if text_only else self.anchor_count - len(anchors),
        }


def public_decision(value: Any, secrets=()) -> dict:
    """Bound the history projection; omit notes, persona IDs, model output and paths."""
    if not isinstance(value, dict) or value.get("status") not in (
        "disabled", "external", "capacity", "no_candidates", "selected", "no_match", "unavailable", "text_only",
    ):
        return {}
    def rows(field):
        items = value.get(field)
        if not isinstance(items, list):
            return []
        result = []
        for item in items[:128]:
            if not isinstance(item, dict):
                continue
            name, reason, tags = item.get("name"), item.get("reason"), item.get("tags")
            if not isinstance(name, str) or "/" in name or "\\" in name or not isinstance(tags, list):
                continue
            result.append({
                "name": redact_snapshot_text(name, secrets, identifier=True)[:256],
                "tags": [redact_snapshot_text(t, secrets)[:24] for t in tags[:12] if isinstance(t, str)],
                "reason": redact_snapshot_text(reason, secrets)[:160] if isinstance(reason, str) else "",
            })
        return result

    scene = value.get("scene")
    public_scene = {}
    if isinstance(scene, dict) and isinstance(scene.get("name"), str):
        public_scene = {"scene": {
            "name": redact_snapshot_text(scene["name"], secrets)[:80],
            **{key: scene.get(key) is True for key in ("applied", "manual", "has_image")},
        }}
    mode = value.get("mode")
    return {
        **public_scene, "mode": mode if mode in ("tags", "vision") else "off", "status": value["status"],
        "fallback": value.get("fallback") is True, "pinned": rows("pinned"), "selected": rows("selected"),
        **{key: max(0, value[key]) if type(value.get(key)) is int else 0 for key in ("skipped", "truncated")},
    }


async def prepare_references(plugin, task, cfg, members, *, dry_run: bool, mime_for_name) -> None:
    """Scan complete groups first. In tag mode open only retained assets, never the whole library."""
    runtime = task.runtime
    dashboard = task.kind == "playground"
    if task.persona_id and not dry_run:
        runtime["persona_alias"] = plugin._persona_alias(task.persona_id)
    skipped = 0
    images = []
    main_name = runtime.get("playground_main") or task.persona_id
    roles = [(task.persona_id, main_name), *((key, name) for key, _, name in members)] if task.persona_id else []
    assets = []
    scans = []
    for group, (storage_id, _) in enumerate(roles):
        scan = await asyncio.to_thread(plugin.store.scan_references, storage_id)
        skipped += scan.skipped
        if scan.status == persona_store.REFERENCE_STATUS_ERROR:
            plugin._record_persona_library(task, status=scan.status, pool=0, skipped=skipped, reason=scan.reason)
            if not dry_run:
                plugin._log_persona_library(task, warn=True)
            raise persona_store.PersonaReferenceError(scan.reason or "enum_failed")
        scans.append(scan)
        assets.extend((group, entry) for entry in scan.entries)

    def load(group, name, *, budget=None):
        key = roles[group][0]
        if budget is None:
            data = plugin.store.read_reference(key, name)
        else:
            data = plugin.store.read_reference(key, name, max_bytes=min(budget, cfg.max_upload_bytes))
        return ImageInput(data, mime_for_name(name), name)

    policy = cfg.reference_decision
    # Rank before limiting reads: a narrow route must not discard later roles' first pins.
    pins = [[] for _ in roles]
    plain = {}
    for i, (group, entry) in enumerate(assets):
        if entry.get("pinned"):
            pins[group].append(i)
        elif members and not entry.get("tags") and not entry.get("note"):
            plain.setdefault(group, i)
    anchors = [i for turn in zip_longest(*pins) for i in turn if i is not None]
    before_uploads = sum(bool(row) for row in pins) if members else len(anchors)
    # With no pins and no decision the existing sampler already rotates by role.
    # Otherwise, only an untagged, unannotated asset can stand in for a missing pin.
    legacy = [i for group, i in plain.items() if not pins[group]] if anchors or policy.enable else []
    identities = anchors[:before_uploads] + legacy + anchors[before_uploads:]
    count = len(assets) - len(anchors)
    # Never pre-trim against just the primary: a fallback node may accept more.
    nodes = available_providers(cfg)
    requested = runtime.get("playground_node_id")
    limits = [p.reference_image_limit for p in nodes if not requested or p.id == requested]
    ceiling = max(limits) if limits and all(limits) else 0
    if ceiling:
        uploads = min(len(task.request.references), max(0, ceiling - before_uploads))
        identities = identities[:ceiling - uploads]
    retained = set(identities)
    manual = runtime.get("manual_scene")
    scene = manual
    scene_rank = 0
    free = max(0, ceiling - len(identities) - len(task.request.references)) if ceiling else None
    full = free == 0
    outcome = {"mode": policy.mode if policy.enable else "off", "fallback": False,
               "status": "no_candidates" if policy.enable else "disabled", "selected": []}
    # The gate runs after deferred downloads and before any scene scan, provider lookup or thumbnail.
    external = bool(task.request.references)
    skip = policy.enable and external and policy.skip_with_external
    scenes = {}
    if policy.enable and not skip and not manual:
        try:
            presets = await asyncio.to_thread(plugin.store.list_scene_presets)
        except (ValueError, OSError, OverflowError):
            presets = []  # An optional library must not take the drawing path down with it.
            outcome["status"] = "unavailable"
        scenes = {len(assets) + i: row for i, row in enumerate(presets) if row.get("candidate") is True}
    if skip:
        outcome["status"] = "external"
    elif policy.enable and (count or scenes):
        secrets = configured_secrets(cfg) | runtime.get("playground_secrets", set())
        def clean(text):
            return redact_snapshot_text(text, secrets)

        outfit_room = free is None or free > int(bool(manual and manual["image"]))
        outfit_roles = runtime.get("collage_outfits")
        candidates = []
        has_outfits = False
        for i, (group, entry) in enumerate(assets):
            if entry.get("pinned") or i in legacy:
                continue
            target = outfit_roles.get(roles[group][1]) if outfit_roles is not None else None
            if outfit_roles is not None and not target:
                continue
            has_outfits = True
            if not outfit_room:
                break
            candidates.append({
                "index": i, "name": entry["name"], "tags": [clean(t) for t in entry.get("tags", ())],
                "note": clean(entry.get("note", "")),
                **({"target_outfit": clean(target)} if target else {}),
                "image": partial(load, group, entry["name"], budget=cfg.max_upload_bytes),
            })
        for i, row in scenes.items():
            if full and row["image"]:
                continue
            candidates.append({
                "index": i, "kind": "scene", "tags": [clean(t) for t in row["tags"]], "note": clean(row["note"]),
                "description": clean(row["name"] + " · " + row["prompt"])[:160],
                "image": partial(plugin.store.read_scene_image, row, max_bytes=cfg.max_upload_bytes) if row["image"] else None,
            })
        if candidates:
            outcome = await select_references(plugin.context, policy, clean(runtime["original_user_prompt"]), candidates)
        elif has_outfits or scenes:
            outcome["status"] = "capacity"
    ranked = {}
    for item in outcome["selected"]:
        index = item["index"]
        if index in scenes:
            scene, scene_rank = scenes[index], len(ranked)
        else:
            ranked[index] = item
    scene_info = None
    scene_bytes = 0
    if scene:
        scene_info = {"name": scene["name"], "manual": bool(manual), "has_image": bool(scene["image"])}
        if scene["image"] and (free is None or free > scene_rank):
            try:
                image = runtime.get("manual_scene_image") or await asyncio.to_thread(
                    plugin.store.read_scene_image, scene, max_bytes=cfg.max_upload_bytes,
                )
            except (KeyError, ValueError, OSError, OverflowError):
                scene_info = None
                if not ranked:
                    outcome["status"] = "unavailable"
            else:
                runtime["scene_reference"] = image
                scene_bytes = len(image.data)
        if scene_info and not manual:
            # A manual preset already populated an editable prompt. Never append the saved copy again.
            runtime["scene_hint"] = scene["prompt"]
    if free is not None:
        ranked = dict(list(ranked.items())[:max(0, free - int(bool(scene_bytes)))])

    pinned = {}
    positions = {}
    sizes = [0] * len(roles)
    if dashboard:
        from ..integrations.playground import MAX_REFERENCE_BYTES, MAX_REFERENCE_IMAGES
        remaining = MAX_REFERENCE_BYTES - scene_bytes - sum(len(img.data) for img in task.request.references)
        if remaining < 0 or len(task.request.references) + bool(scene_bytes) > MAX_REFERENCE_IMAGES:
            from ..integrations.playground import PlaygroundError
            raise PlaygroundError("场景图与上传图合计超过测试台上限", 413, "scene_budget")
    sample_extras = not policy.enable and not (anchors and full)
    for i, (group, entry) in enumerate(assets):
        if i not in retained and i not in ranked and (entry.get("pinned") or not sample_extras):
            continue
        name = entry["name"]
        try:
            if dashboard and (remaining <= 0 or len(images) + bool(scene_bytes) + len(task.request.references) >= MAX_REFERENCE_IMAGES):
                raise persona_store.PersonaReferenceError("playground_limit")
            image = await asyncio.to_thread(load, group, name, budget=remaining if dashboard else None)
        except (persona_store.PersonaReferenceError, OverflowError) as exc:
            reason = getattr(exc, "reason", "playground_limit")
            plugin._record_persona_library(task, status=persona_store.REFERENCE_STATUS_ERROR,
                                           pool=len(images), skipped=skipped, reason=reason)
            if not dry_run:
                plugin._log_persona_library(task, warn=True)
            raise persona_store.PersonaReferenceError(reason) from exc
        if dashboard:
            remaining -= len(image.data)
        positions[i] = len(images)
        if entry.get("pinned"):
            pinned[len(images)] = {"name": name, "tags": entry.get("tags", []), "reason": "核心必传"}
        sizes[group] += 1
        images.append(image)
    chosen = {positions[i]: {"name": assets[i][1]["name"], "tags": item["tags"], "reason": item["reason"]}
              for i, item in ranked.items()}
    # The flat image pool stays grouped by role, but each node allocates in round order.
    runtime["reference_selection"] = Selection(
        pinned, chosen, count + len(scenes), len(anchors), outcome["mode"], outcome["status"], outcome["fallback"],
        before_uploads=before_uploads, identity_order=tuple(positions[i] for i in identities),
        scene=scene_info, scene_rank=scene_rank,
    )
    runtime["persona_references"] = images
    if members:
        runtime["persona_reference_groups"] = [(label, size) for (_, label), size in zip(roles, sizes)]
    if not roles:
        return
    status = persona_store.REFERENCE_STATUS_OK if assets else scans[0].status
    plugin._record_persona_library(task, status=status, pool=len(images), skipped=skipped)
