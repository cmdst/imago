"""Private copies of confirmed deliveries, never references into the task cache."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time
from threading import RLock

from ..core.diagnostics import persona_alias
from ..core.images import raster_mime
from ..core.models import ImageResult
from ..core.prompt_snapshot import SENSITIVE_MARKER, redact_snapshot_text
from .persona_store import (
    PersonaStore,
    _atomic_bytes,
    _directory_exists,
    _open_dir,
    _read_regular_at,
    reference_patch,
)

_ID = re.compile(r"[0-9a-f]{32}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_ALIAS = re.compile(r"persona-[0-9a-f]{12}")
_LIMIT = 8 * 1024 * 1024
_LOCK = RLock()


def cast_aliases(task, store: PersonaStore) -> list[str]:
    if not task.persona_id:
        return []
    ids = [task.persona_id, *(row[0] for row in task.runtime.get('companion_members', ()))]
    key = store.alias_secret()
    return [persona_alias(value, secret=key) for value in ids]


def resolve_cast(record: dict, registry: dict[str, str], store: PersonaStore) -> tuple[list[str], list[str]] | None:
    """Reuse exact storage identities, not a fuzzy name or local/host namesake.

    v1.7.1: Studio stored visible names; chat stored the lead alias and, for
    collages, the ordered role roster. Never treat an unknown lead as no cast.
    """
    kind = record.get('kind')
    if kind == 'draw' and not record.get('persona'):
        return [], []
    replay = record.get('replay') or {}
    if kind == 'playground' and replay.get('mode') in ('t2i', 'i2i') and not record.get('persona'):
        return [], []
    if kind not in ('persona', 'playground'):
        return None
    key = store.alias_secret()
    if not key:
        return None
    aliases = {name: persona_alias(value, secret=key) for name, value in registry.items()}
    by_alias = {alias: name for name, alias in aliases.items()}
    if len(by_alias) != len(aliases):
        return None
    lead = (record.get('persona') or {}).get('alias')
    if 'cast_aliases' in record:
        ids = record['cast_aliases']
        if not isinstance(ids, list) or not ids or (lead and lead != ids[0]):
            return None
        names = [by_alias.get(i) for i in ids]
    elif kind == 'playground' and replay.get('mode') == 'persona':
        names = [replay.get('main_persona_id'), *replay.get('companion_ids', [])]
    elif kind == 'persona' and lead in by_alias and replay:
        roles = (record.get('collage') or {}).get('roles')
        names = [by_alias[lead]]
        if roles is not None:
            if not isinstance(roles, list) or len(roles) < 2:
                return None
            names.extend(row.get('name') for row in roles[1:])
    else:
        return None
    if not all(isinstance(n, str) and n in aliases for n in names) or len(set(names)) != len(names):
        return None
    if 'cast_aliases' not in record and len(names) > 1:
        # Old rosters carry display names only. A host persona can later shadow a
        # local one without deleting its files. Do not rebind that companion.
        locals_by_name = {name.casefold() for name in store.list_local_names()}
        if any(n.casefold() in locals_by_name and registry[n] == n for n in names[1:]):
            return None
    if lead and aliases[names[0]] != lead:
        return None
    return names, [aliases[n] for n in names]


def public_item(item):
    return {k: item[k] for k in ('id', 'cast', 'cast_known', 'enabled', 'tags', 'note', 'created_at')}


class FinishedLibrary:
    def __init__(self, store: PersonaStore):
        self.store = store
        self.directory = store.root / 'finished_library'

    @staticmethod
    def validate_id(value):
        if not isinstance(value, str) or not _ID.fullmatch(value):
            raise ValueError('无效的素材编号')
        return value

    def _load(self):
        if not _directory_exists(self.store.root) or not _directory_exists(self.directory):
            return {}
        with _open_dir(self.directory) as fd:
            try:
                os.stat('index.json', dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return {}
            entries = json.loads(_read_regular_at(fd, 'index.json', _LIMIT))
        if not isinstance(entries, dict):
            raise TypeError('无效的成图索引')
        for ident, item in entries.items():
            if (not isinstance(item, dict) or self.validate_id(ident) != item['id']
                    or not _DIGEST.fullmatch(item['digest']) or not _ID.fullmatch(item['rev'])
                    or type(item['enabled']) is not bool or type(item['cast_known']) is not bool
                    or type(item['created_at']) is not int or not isinstance(item['cast'], list)
                    or not isinstance(item['aliases'], list) or len(item['cast']) != len(item['aliases'])
                    or not all(_ALIAS.fullmatch(alias) for alias in item['aliases'])
                    or not all(isinstance(name, str) and 0 < len(name) <= 256 for name in item['cast'])):
                raise ValueError('无效的成图条目')
            reference_patch({'tags': item['tags'], 'note': item['note']})
        return entries

    def _commit(self, entries):
        data = json.dumps(entries, ensure_ascii=False, separators=(',', ':')).encode()
        if len(data) > _LIMIT:
            raise OverflowError('成图索引已满')
        _atomic_bytes(self.directory / 'index.json', data)
        self.store.finished_revision += 1

    def list(self):
        with _LOCK:
            return list(reversed(self._load().values()))

    def add(self, task_id, filename, registry, secret_values):
        record, data = self.store.gallery_source(task_id, filename, self.store.max_upload_bytes)
        raster_mime(data)
        digest = hashlib.sha256(data).hexdigest()
        cast = resolve_cast(record, registry, self.store)
        if cast and any(SENSITIVE_MARKER.search(n) or redact_snapshot_text(n, secret_values, identifier=True) != n
                        for n in cast[0]):
            cast = None
        names, aliases = cast or ([], [])
        with _LOCK:
            entries = self._load()
            for current in entries.values():
                if (current['digest'], current['aliases'], current['cast_known']) == (digest, aliases, cast is not None):
                    return current
            ident = secrets.token_hex(16)
            entries[ident] = {
                'id': ident, 'created_at': int(time.time()), 'digest': digest, 'rev': secrets.token_hex(16),
                'cast': names, 'aliases': aliases, 'cast_known': cast is not None,
                'enabled': cast is not None, 'tags': [], 'note': '',
            }
            self.directory.mkdir(mode=0o700, exist_ok=True)
            _directory_exists(self.directory)
            path = self.directory / ident
            _atomic_bytes(path, data)
            try:
                self._commit(entries)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
            return entries[ident]

    def snapshot(self, ident):
        with _LOCK:
            row = self._load()[self.validate_id(ident)]
            with _open_dir(self.directory) as fd:
                data = _read_regular_at(fd, ident, self.store.max_upload_bytes)
            if hashlib.sha256(data).hexdigest() != row['digest']:
                raise FileNotFoundError('成图内容已变化')
            return row, data

    def scope(self, identity):
        """Group-wide even when the host isolates the conversation per member."""
        key = self.store.alias_secret()
        if not key:
            raise ValueError('无法建立冷却标识')
        route = (['group', identity.platform_id, identity.group_id] if identity.is_group and identity.group_id
                 else ['session', identity.umo])
        return hmac.digest(key, b'finished\0' + json.dumps(route).encode(), 'sha256').hex()

    def _sent(self):
        if self.store.finished_sent is None:
            records = {}
            if _directory_exists(self.directory):
                with _open_dir(self.directory) as fd:
                    try:
                        os.stat('cooldown.json', dir_fd=fd, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        records = json.loads(_read_regular_at(fd, 'cooldown.json', _LIMIT))
            if not isinstance(records, dict) or any(
                not re.fullmatch('[0-9a-f]{128}', k) or type(v) is not int or v <= 0 for k, v in records.items()
            ):
                raise ValueError('无效的成图冷却记录')
            self.store.finished_sent = records
        return self.store.finished_sent

    def _available(self, key, seconds):
        return (key not in self.store.finished_pending and
                (not seconds or time.time() - self._sent().get(key, 0) >= seconds))

    def candidates(self, scope, aliases, seconds):
        with _LOCK:
            return [row for row in self.list() if row['enabled'] and row['cast_known']
                    and row['aliases'] == aliases and (row['tags'] or row['note'])
                    and self._available(scope + row['digest'], seconds)]

    def material(self, chosen):
        current, data = self.snapshot(chosen['id'])
        if current != chosen:
            raise ValueError('决策期间素材已变化')
        return ImageResult(data=data, mime_type=raster_mime(data))

    def reserve(self, scope, chosen, seconds, *, revision=None):
        # Called from the event loop after both asynchronous lookups. Never wait
        # behind an upload or index write; a busy library means a normal draw.
        if not _LOCK.acquire(blocking=False):
            return False
        try:
            if revision is not None and revision != self.store.finished_revision:
                return False
            key = scope + chosen['digest']
            if not self._available(key, seconds):
                return False
            self.store.finished_pending.add(key)
            return True
        finally:
            _LOCK.release()

    def settle(self, scope, digest, seconds, *, sent):
        with _LOCK:
            key = scope + digest
            self.store.finished_pending.discard(key)
            if not sent or not seconds:
                return
            now = int(time.time())
            records = {k: v for k, v in self._sent().items() if now - v < 604800}
            records[key] = now
            self.store.finished_sent = records
            data = json.dumps(records, separators=(',', ':')).encode()
            if len(data) > _LIMIT:
                raise OverflowError('冷却记录超过限制')
            _atomic_bytes(self.directory / 'cooldown.json', data)

    def update(self, ident, changes, expected_rev=None):
        with _LOCK:
            entries = self._load()
            row = entries[self.validate_id(ident)]
            if expected_rev and row['rev'] != expected_rev:
                return None
            if not changes or changes.keys() - {'enabled', 'tags', 'note'}:
                raise ValueError('无效的素材修改')
            enabled = changes.get('enabled', row['enabled'])
            if type(enabled) is not bool or (enabled and not row['cast_known']):
                raise ValueError('角色未知，不能启用')
            metadata = {k: v for k, v in changes.items() if k != 'enabled'}
            row.update(reference_patch(metadata) if metadata else {}, enabled=enabled, rev=secrets.token_hex(16))
            self._commit(entries)
            return row

    def delete(self, ident):
        with _LOCK:
            entries = self._load()
            del entries[self.validate_id(ident)]
            self._commit(entries)
            (self.directory / ident).unlink(missing_ok=True)
