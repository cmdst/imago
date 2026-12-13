"""One model decision per task, independent of each drawing node's capacity."""
from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass
from functools import partial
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

    def allocate(self, size: int, budget: int, groups):
        """Reserve by rank, then restore consecutive role blocks for the relationship prompt."""
        sent = list(self.pinned)[:budget]
        free = budget - len(sent)
        if self.mode != "off":
            sent.extend(list(self.selected)[:free])
        elif free:
            # With the switch off, rotate across roles after reserving their anchors.
            options = []
            offset = 0
            for _, length in groups or [("", size)]:
                pool = [i for i in range(offset, offset + length) if i not in self.pinned]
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

    def snapshot(self, sent: list[int], *, text_only: bool = False) -> dict:
        anchors = [self.pinned[i] for i in sent if i in self.pinned]
        chosen = [self.selected[i] for i in sent if i in self.selected]
        return {
            "mode": self.mode, "status": "text_only" if text_only else self.status,
            "fallback": self.fallback, "pinned": anchors, "selected": chosen,
            "skipped": self.candidates - (len(sent) - len(anchors)),
            "truncated": 0 if text_only else self.anchor_count - len(anchors),
        }


def public_decision(value: Any, secrets=()) -> dict:
    """Bound the history projection; omit notes, persona IDs, model output and paths."""
    if not isinstance(value, dict) or value.get("status") not in (
        "disabled", "capacity", "no_candidates", "selected", "no_match", "unavailable", "text_only",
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

    mode = value.get("mode")
    return {
        "mode": mode if mode in ("tags", "vision") else "off", "status": value["status"],
        "fallback": value.get("fallback") is True, "pinned": rows("pinned"), "selected": rows("selected"),
        **{key: max(0, value[key]) if type(value.get(key)) is int else 0 for key in ("skipped", "truncated")},
    }


async def prepare_references(plugin, task, cfg, members, *, dry_run: bool, mime_for_name) -> None:
    """Scan complete groups first. In tag mode open only retained assets, never the whole library."""
    runtime = task.runtime
    dashboard = task.kind == "playground"
    if not dry_run:
        runtime["persona_alias"] = plugin._persona_alias(task.persona_id)
    skipped = 0
    images = []
    roles = [(task.persona_id, task.persona_id), *((key, name) for key, _, name in members)]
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
    anchors = [i for i, (_, entry) in enumerate(assets) if entry.get("pinned")]
    count = len(assets) - len(anchors)
    # Never pre-trim against just the primary: a fallback node may accept more.
    nodes = available_providers(cfg)
    requested = runtime.get("playground_node_id")
    limits = [p.reference_image_limit for p in nodes if not requested or p.id == requested]
    ceiling = max(limits) if limits and all(limits) else 0
    retained = set(anchors[:ceiling or None])
    outcome = {"mode": policy.mode if policy.enable else "off", "fallback": False,
               "status": "no_candidates" if policy.enable else "disabled", "selected": []}
    full = ceiling and len(anchors) + len(task.request.references) >= ceiling
    if policy.enable and count and full:
        outcome["status"] = "capacity"
    elif policy.enable and count:
        secrets = configured_secrets(cfg)
        candidates = [
            {"index": i, "name": entry["name"],
             "tags": [redact_snapshot_text(t, secrets) for t in entry.get("tags", ())],
             "note": redact_snapshot_text(entry.get("note", ""), secrets),
             "image": partial(load, group, entry["name"], budget=cfg.max_upload_bytes)}
            for i, (group, entry) in enumerate(assets) if not entry.get("pinned")
        ]
        outcome = await select_references(
            plugin.context, policy, redact_snapshot_text(runtime["original_user_prompt"], secrets), candidates,
        )
    ranked = {item["index"]: item for item in outcome["selected"]}
    if ceiling:
        free = max(0, ceiling - len(anchors) - len(task.request.references))
        ranked = dict(list(ranked.items())[:free])

    pinned = {}
    positions = {}
    sizes = [0] * len(roles)
    if dashboard:
        from ..integrations.playground import MAX_REFERENCE_BYTES, MAX_REFERENCE_IMAGES
        remaining = MAX_REFERENCE_BYTES - sum(len(img.data) for img in task.request.references)
    for i, (group, entry) in enumerate(assets):
        if i not in retained and (entry.get("pinned") or (policy.enable and i not in ranked) or (anchors and full)):
            continue
        name = entry["name"]
        try:
            if dashboard and (remaining <= 0 or len(images) + len(task.request.references) >= MAX_REFERENCE_IMAGES):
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
        if i in retained:
            pinned[len(images)] = {"name": name, "tags": entry.get("tags", []), "reason": "核心必传"}
        sizes[group] += 1
        images.append(image)
    chosen = {positions[i]: {"name": assets[i][1]["name"], "tags": item["tags"], "reason": item["reason"]}
              for i, item in ranked.items()}
    runtime["reference_selection"] = Selection(pinned, chosen, count, len(anchors), outcome["mode"],
                                                outcome["status"], outcome["fallback"])
    runtime["persona_references"] = images
    if members:
        runtime["persona_reference_groups"] = [(label, size) for (_, label), size in zip(roles, sizes)]
    status = persona_store.REFERENCE_STATUS_OK if assets else scans[0].status
    plugin._record_persona_library(task, status=status, pool=len(images), skipped=skipped)
