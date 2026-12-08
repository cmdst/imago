#!/usr/bin/env python3
"""Migrate IMAGO·FUSION v1.4.1/v1.4.2 configs to the v1.4.3 format.

The same migration format also applies to Fusion v1.5.0 and preserves valid
v1.5.0 persona settings if present.

This is an operations artifact for the release/fix lane, not a runtime reader:
the plugin never imports this module and never reads retired keys at runtime.
It is intentionally dependency-free (Python 3.10+ standard library) so it can
run before the new plugin code is loaded.

Usage::

    python tools/migrate_v143.py --config data/config/imago_fusion_config.json
    python tools/migrate_v143.py --config ... --apply

The default is a dry run: it prints a report and writes nothing.  ``--apply``
first writes a restricted (0600) byte-for-byte backup next to the original and
then replaces the original atomically.  Any block leaves the original
untouched.  The original BOM, file mode and all unrelated bytes/keys are
preserved apart from JSON formatting.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import os
import re
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

BOM = b"\xef\xbb\xbf"
DEFAULT_BACKUP_SUFFIX = ".v143.bak"
_MISSING = object()
_IMPLICIT_DEFAULT_SIZE = "1024x1024"

API_TYPE_ORDER = (
    "openai_image",
    "openai_chat",
    "gemini_official",
    "dashscope_multimodal",
    "custom_endpoint",
    "astrbot_native",
    "xai_image",
)
API_TYPES = frozenset(API_TYPE_ORDER)

# target ``baidu_config`` shape (order is used when the group is created)
TARGET_BAIDU_KEYS = (
    "api_key",
    "secret_key",
    "enable_enhance",
    "enable_upscale",
    "timeout_seconds",
    "enable_proxy",
    "max_image_mb",
)

# v1.4.3 target shape plus the optional v1.5.0 persona group.  Keys outside
# these sets would be erased by the host's ``check_config_integrity`` at
# load time, so unknown leaves are a pre-write block rather than silent data
# loss.  ``providers`` is deliberately excluded: the host template-list
# cleaner preserves inline row metadata, and the migrator must not recurse.
_TARGET_OBJECT_KEYS = {
    "optimizer_config": frozenset({
        "enable_optimizer", "optimizer_provider_id", "vision_provider_id",
        "optimizer_prompt", "optimizer_style", "optimize_plain_draw",
        "fallback_style_injection",
    }),
    "quota_config": frozenset({
        "enable_quota", "blacklist_ids", "unlimited_whitelist_ids",
        "enable_daily_refresh", "daily_quota_target", "enable_checkin",
        "daily_checkin_quota_min", "daily_checkin_quota_max",
    }),
    "task_config": frozenset({
        "generation_timeout", "llm_retry", "max_concurrent_tasks", "llm_caption",
        "llm_caption_pregen", "at_trigger_user", "inject_reference_note",
    }),
    "storage_config": frozenset({
        "max_upload_mb", "temp_cache_mb", "block_private_networks",
    }),
    "reference_fallback_config": frozenset({
        "enable", "max_retries_per_node", "caption_max_chars", "notify_user",
        "caption_prompt", "timeout_seconds",
    }),
    "reference_compress_config": frozenset({
        "enable", "max_edge", "jpeg_quality", "keep_alpha", "target_mb", "min_mb",
    }),
    "baidu_config": frozenset(TARGET_BAIDU_KEYS),
    "persona_config": frozenset({"max_companions"}),
}

ENHANCE_KEYS = frozenset({
    "enable", "api_key", "secret_key", "max_image_mb", "max_edge",
    "max_aspect", "timeout_seconds", "enable_proxy",
})
UPSCALE_KEYS = frozenset({
    "enable", "api_key", "secret_key", "max_image_mb", "max_pixels",
    "timeout_seconds", "enable_proxy",
})

# These root keys survive the host's schema-integrity pass.  Other keys with
# a value are a pre-write block.
_TARGET_ROOT_KEYS = frozenset(_TARGET_OBJECT_KEYS) | frozenset({
    "log_with_bot_id", "providers", "proxy_url", "template_override",
})

# Keys that may be used verbatim in a diagnostic path.  Any other object key
# is replaced by ``<unknown>``; untrusted input must never become a display
# path (it may itself be a credential).
_PROVIDER_KEYS = frozenset({
    "id", "api_type", "base_url", "api_keys", "astrbot_provider_id", "stream",
    "enable_proxy", "fallback_order", "model", "reference_image_limit",
    "available_models", "default_size", "timeout", "enabled", "thinking",
    "custom_params", "__template_key",
})
_SAFE_PARSE_KEYS = (
    _TARGET_ROOT_KEYS
    | _PROVIDER_KEYS
    | ENHANCE_KEYS
    | UPSCALE_KEYS
    | frozenset({
        "enhance_config", "upscale_config",
        "experimental_reference_config", "max_extra_attempts",
        "vision_timeout_seconds", "target_kb", "min_bytes", "max_pixels",
        "reference_caption", "llm_caption_cm_context",
    })
    | frozenset().union(*_TARGET_OBJECT_KEYS.values())
)

# Province of the old parser (core/params.py), copied here so the migrator can
# be run before the new plugin is loaded.  The tests compare this copy against
# the frozen baseline implementation.
CUSTOM_KEY = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{0,31}$")
RESERVED_PARAM_KEYS = frozenset({
    "url", "base_url", "authorization", "api_key", "apikey", "token", "secret",
    "password", "timeout", "file", "path", "n", "model", "prompt", "count",
    "messages", "thinking", "image", "images", "image_url", "image_urls", "mask",
    "references", "input_image", "input_images",
})
_QUALITY_OPTIONS = ("", "auto", "low", "medium", "high", "xhigh", "max")
_IMAGE_SIZE_OPTIONS = ("", "512", "1K", "2K", "4K")
_RESOLUTION_OPTIONS = ("", "1k", "1.5k", "2k")
_EDIT_MODE_OPTIONS = ("json", "multipart")

# key -> (control, options/max_length, int range)
PARAM_FIELDS: dict[str, dict[str, tuple[str, Any]]] = {
    "openai_image": {
        "size": ("text", None),
        "quality": ("select", _QUALITY_OPTIONS),
    },
    "openai_chat": {},
    "gemini_official": {
        "size": ("text", None),
        "image_size": ("select", _IMAGE_SIZE_OPTIONS),
    },
    "dashscope_multimodal": {
        "size": ("text", None),
        "prompt_extend": ("bool3", None),
        "watermark": ("bool3", None),
        "seed": ("int", (0, 2_147_483_647)),
        "negative_prompt": ("text", 500),
    },
    "custom_endpoint": {},
    "astrbot_native": {},
    "xai_image": {
        "size": ("text", None),
        "resolution": ("select", _RESOLUTION_OPTIONS),
        "edit_mode": ("select", _EDIT_MODE_OPTIONS),
    },
}

PARAM_MODES = {
    "openai_image": "typed",
    "openai_chat": "typed",
    "gemini_official": "typed",
    "dashscope_multimodal": "typed",
    "custom_endpoint": "free",
    "astrbot_native": "ignored",
    "xai_image": "typed",
}


@dataclass(frozen=True)
class Block:
    """A fail-closed precheck finding.  Never contains a credential or raw text."""

    path: str
    reason: str
    lines: tuple[int, ...] = ()

    def render(self) -> str:
        suffix = ""
        if self.lines:
            suffix = " (lines " + ", ".join(str(line) for line in self.lines) + ")"
        return f"{self.path}: {self.reason}{suffix}"


@dataclass
class Plan:
    """Result of the pure in-memory migration."""

    config: dict[str, Any] | None
    actions: list[str] = field(default_factory=list)
    blocks: list[Block] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.blocks


@dataclass
class Report:
    """Result of a file-level precheck/apply."""

    status: str
    changed: bool
    actions: list[str] = field(default_factory=list)
    blocks: list[Block] = field(default_factory=list)
    backup_path: str | None = None
    message: str = ""

    def to_text(self) -> str:
        lines = [f"status: {self.status}"]
        if self.message:
            lines.append(f"message: {self.message}")
        if self.actions:
            lines.append("actions:")
            lines.extend(f"  - {action}" for action in self.actions)
        if self.blocks:
            lines.append("blocked:")
            lines.extend(f"  - {block.render()}" for block in self.blocks)
        if self.backup_path:
            lines.append(f"backup: {self.backup_path}")
        return "\n".join(lines)

    def to_json(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "changed": self.changed,
            "actions": list(self.actions),
            "blocks": [
                {"path": block.path, "reason": block.reason, "lines": list(block.lines)}
                for block in self.blocks
            ],
            "backup_path": self.backup_path,
            "message": self.message,
        }


class _Blocked(Exception):
    def __init__(self, path: str, reason: str, lines: Iterable[int] = ()) -> None:
        self.block = Block(path, reason, tuple(int(line) for line in lines))
        super().__init__(f"{path}: {reason}")


def _fail(path: str, reason: str, lines: Iterable[int] = ()) -> None:
    raise _Blocked(path, reason, lines)


# ---------------------------------------------------------------------------
# strict JSON reader
#
# ``json.loads`` keeps the last duplicate object member and accepts NaN /
# Infinity.  Both are unsafe here: a duplicate credential pair could be
# silently folded, and a non-finite value can survive into a field the host
# later erases.  This reader is intentionally small and reports only a fixed
# path/reason/position, never the duplicate key or its value.


class _JsonSyntaxError(ValueError):
    def __init__(self, line: int, column: int) -> None:
        self.line = line
        self.column = column
        super().__init__(f"invalid JSON at line {line} column {column}")


def _safe_child(path: str, key: str) -> str:
    """Build a diagnostic path from known structure only.

    An object key from the input is never copied into a display path: it may
    contain a credential or other sensitive text.  Known schema keys and list
    indexes are safe; everything else becomes one fixed placeholder.
    """

    segment = key if key in _SAFE_PARSE_KEYS else "<unknown>"
    if not path or path == "<root>":
        return segment
    return f"{path}.{segment}"



def _is_ascii_digit(char: str) -> bool:
    """JSON numbers only use the ASCII digits 0-9."""

    return "0" <= char <= "9"

class _StrictJson:
    _WHITESPACE = " \t\r\n"

    def __init__(self, text: str) -> None:
        self.text = text
        self.length = len(text)
        self.index = 0

    def parse(self) -> Any:
        value = self._value("<root>")
        self._skip_whitespace()
        if self.index != self.length:
            self._syntax()
        return value

    def _position(self, index: int | None = None) -> tuple[int, int]:
        at = self.index if index is None else index
        line = self.text.count("\n", 0, at) + 1
        previous = self.text.rfind("\n", 0, at)
        return line, at - previous

    def _syntax(self) -> None:
        line, column = self._position()
        raise _JsonSyntaxError(line, column)

    def _skip_whitespace(self) -> None:
        while self.index < self.length and self.text[self.index] in self._WHITESPACE:
            self.index += 1

    def _value(self, path: str) -> Any:
        self._skip_whitespace()
        if self.index >= self.length:
            self._syntax()
        char = self.text[self.index]
        if self.text.startswith(("NaN", "Infinity", "-Infinity", "+Infinity"), self.index):
            _fail(path or "<root>", "non_finite", (self._position()[0],))
        if char == "{":
            return self._object(path)
        if char == "[":
            return self._array(path)
        if char == '"':
            return self._string()
        if char == "-" or char.isdigit():
            return self._number(path)
        if self.text.startswith("true", self.index):
            self.index += 4
            return True
        if self.text.startswith("false", self.index):
            self.index += 5
            return False
        if self.text.startswith("null", self.index):
            self.index += 4
            return None
        self._syntax()
        raise AssertionError("unreachable")

    def _object(self, path: str) -> dict[str, Any]:
        self.index += 1
        result: dict[str, Any] = {}
        self._skip_whitespace()
        if self.index < self.length and self.text[self.index] == "}":
            self.index += 1
            return result
        while True:
            self._skip_whitespace()
            if self.index >= self.length or self.text[self.index] != '"':
                self._syntax()
            key_index = self.index
            key = self._string()
            self._skip_whitespace()
            if self.index >= self.length or self.text[self.index] != ":":
                self._syntax()
            self.index += 1
            if key in result:
                line, _ = self._position(key_index)
                _fail(path or "<root>", "duplicate_key", (line,))
            child = _safe_child(path, key)
            result[key] = self._value(child)
            self._skip_whitespace()
            if self.index >= self.length:
                self._syntax()
            char = self.text[self.index]
            self.index += 1
            if char == "}":
                return result
            if char != ",":
                self._syntax()

    def _array(self, path: str) -> list[Any]:
        self.index += 1
        result: list[Any] = []
        self._skip_whitespace()
        if self.index < self.length and self.text[self.index] == "]":
            self.index += 1
            return result
        while True:
            child = f"{path}[{len(result)}]" if path and path != "<root>" else f"[{len(result)}]"
            result.append(self._value(child))
            self._skip_whitespace()
            if self.index >= self.length:
                self._syntax()
            char = self.text[self.index]
            self.index += 1
            if char == "]":
                return result
            if char != ",":
                self._syntax()

    def _string(self) -> str:
        start = self.index
        self.index += 1
        while self.index < self.length:
            char = self.text[self.index]
            if char == '"':
                self.index += 1
                token = self.text[start:self.index]
                try:
                    return json.loads(token)
                except json.JSONDecodeError:
                    self._syntax()
            if char == "\\":
                self.index += 2
                continue
            if ord(char) < 0x20:
                self._syntax()
            self.index += 1
        self._syntax()
        raise AssertionError("unreachable")

    def _number(self, path: str) -> int | float:
        start = self.index
        if self.text[self.index] == "-":
            self.index += 1
        if self.index >= self.length:
            self._syntax()
        if self.text[self.index] == "0":
            self.index += 1
        elif _is_ascii_digit(self.text[self.index]):
            while self.index < self.length and _is_ascii_digit(self.text[self.index]):
                self.index += 1
        else:
            self._syntax()
        if self.index < self.length and self.text[self.index] == ".":
            self.index += 1
            if self.index >= self.length or not _is_ascii_digit(self.text[self.index]):
                self._syntax()
            while self.index < self.length and _is_ascii_digit(self.text[self.index]):
                self.index += 1
        if self.index < self.length and self.text[self.index] in "eE":
            self.index += 1
            if self.index < self.length and self.text[self.index] in "+-":
                self.index += 1
            if self.index >= self.length or not _is_ascii_digit(self.text[self.index]):
                self._syntax()
            while self.index < self.length and _is_ascii_digit(self.text[self.index]):
                self.index += 1
        token = self.text[start:self.index]
        if "." in token or "e" in token or "E" in token:
            value = float(token)
            if not math.isfinite(value):
                _fail(path or "<root>", "non_finite", (self._position(start)[0],))
            return value
        try:
            return int(token)
        except ValueError:
            self._syntax()
        raise AssertionError("unreachable")


def _loads_strict(text: str) -> Any:
    return _StrictJson(text).parse()


def _validate_unicode(value: Any) -> None:
    """Reject strings that cannot be encoded as UTF-8.

    ``json.loads`` accepts escaped lone surrogates such as ``"\\ud800"``.
    Without this check a dry run would pass while apply failed at encode time.
    The reason is deliberately fixed and the path is the root, so no input
    text is echoed.
    """

    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            _fail("<root>", "invalid_unicode")
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                try:
                    key.encode("utf-8")
                except UnicodeEncodeError:
                    _fail("<root>", "invalid_unicode")
            _validate_unicode(item)
    elif isinstance(value, list):
        for item in value:
            _validate_unicode(item)


# ---------------------------------------------------------------------------
# scalar validation


def _coerce_int(value: Any, path: str) -> int:
    """Old-loader-like int conversion, but only for safely parseable numbers.

    Missing/None is handled by the caller.  Booleans, non-finite floats,
    non-integral floats, empty strings and arbitrary structures are blocked
    instead of being treated as "just use the default".
    """

    if isinstance(value, bool):
        _fail(path, "type_invalid")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            _fail(path, "type_invalid")
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            _fail(path, "type_invalid")
        try:
            return int(text)
        except ValueError:
            _fail(path, "type_invalid")
    _fail(path, "type_invalid")
    raise AssertionError("unreachable")


def _coerce_float(value: Any, path: str) -> float:
    if isinstance(value, bool):
        _fail(path, "type_invalid")
    if isinstance(value, (int, float)):
        result = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            _fail(path, "type_invalid")
        try:
            result = float(text)
        except ValueError:
            _fail(path, "type_invalid")
    else:
        _fail(path, "type_invalid")
    if not math.isfinite(result):
        _fail(path, "type_invalid")
    return result


def _clamp(value: int | float, low: int | float, high: int | float) -> int | float:
    return max(low, min(high, value))


def _old_int(
    group: dict[str, Any],
    key: str,
    default: int,
    low: int,
    high: int,
    prefix: str,
) -> int:
    if key not in group:
        return default
    value = group[key]
    if value is None:
        return default
    return int(_clamp(_coerce_int(value, f"{prefix}.{key}"), low, high))


def _old_float(
    group: dict[str, Any],
    key: str,
    default: float,
    low: float,
    high: float,
    prefix: str,
) -> float:
    if key not in group:
        return default
    value = group[key]
    if value is None:
        return default
    return float(_clamp(_coerce_float(value, f"{prefix}.{key}"), low, high))


def _old_bool(group: dict[str, Any], key: str, default: bool, prefix: str) -> bool:
    if key not in group:
        return default
    value = group[key]
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    _fail(f"{prefix}.{key}", "type_invalid")
    raise AssertionError("unreachable")


def _new_bool(value: Any, path: str) -> bool:
    if not isinstance(value, bool):
        _fail(path, "type_invalid")
    return value


def _new_int(value: Any, low: int, high: int, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(path, "type_invalid")
    if not low <= value <= high:
        _fail(path, "out_of_range")
    return value


def _new_float(value: Any, low: float, high: float, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(path, "type_invalid")
    result = float(value)
    if not math.isfinite(result) or not low <= result <= high:
        _fail(path, "out_of_range" if math.isfinite(result) else "type_invalid")
    return result


def _credential(value: Any, path: str) -> str:
    """Return a credential byte-for-byte, or block ambiguous whitespace."""

    if value is _MISSING or value is None:
        return ""
    if not isinstance(value, str):
        _fail(path, "type_invalid")
    if value == "":
        return ""
    if value.strip() == "":
        _fail(path, "blank_credential")
    if value != value.strip():
        _fail(path, "ambiguous_whitespace")
    return value


def _new_credential(value: Any, path: str) -> str:
    """New-schema credentials must be strings, including an explicit empty."""

    if value is None:
        _fail(path, "type_invalid")
    return _credential(value, path)


# ---------------------------------------------------------------------------
# old side and new group


@dataclass
class _Side:
    name: str
    present: bool
    raw: dict[str, Any]
    pair: tuple[str, str] | None
    enabled: bool
    max_image_mb: int
    timeout_seconds: int
    enable_proxy: bool
    fixed: dict[str, float]


@dataclass
class _New:
    raw: dict[str, Any]
    values: dict[str, Any]
    provided: set[str]


def _group(raw: dict[str, Any], name: str) -> dict[str, Any] | None:
    if name not in raw:
        return None
    value = raw[name]
    if value is None:
        return None
    if not isinstance(value, dict):
        _fail(name, "not_object")
    return value


def _retired_group(
    raw: dict[str, Any], name: str, known: frozenset[str]
) -> dict[str, Any] | None:
    group = _group(raw, name)
    if group is None:
        return None
    for key in group:
        if key not in known:
            # Do not echo an unknown key: it may itself be a credential.
            _fail(name, "unknown_key")
    return group


def _read_pair(group: dict[str, Any], name: str) -> tuple[str, str] | None:
    api_key = _credential(group.get("api_key", _MISSING), f"{name}.api_key")
    secret_key = _credential(group.get("secret_key", _MISSING), f"{name}.secret_key")
    if bool(api_key) != bool(secret_key):
        path = f"{name}.api_key" if api_key else f"{name}.secret_key"
        _fail(path, "half_pair")
    if not api_key:
        return None
    return (api_key, secret_key)


def _read_side(
    raw: dict[str, Any],
    name: str,
    cap: int,
    fixed_specs: tuple[tuple[str, float, float, float, bool], ...],
) -> _Side:
    group = _retired_group(raw, name, ENHANCE_KEYS if name == "enhance_config" else UPSCALE_KEYS)
    if group is None:
        return _Side(
            name=name,
            present=False,
            raw={},
            pair=None,
            enabled=False,
            max_image_mb=cap,
            timeout_seconds=20,
            enable_proxy=False,
            fixed={spec[0]: float(spec[1]) for spec in fixed_specs},
        )
    pair = _read_pair(group, name)
    enabled = _old_bool(group, "enable", False, name)
    max_image_mb = _old_int(group, "max_image_mb", cap, 1, cap, name)
    timeout_seconds = _old_int(group, "timeout_seconds", 20, 5, 60, name)
    enable_proxy = _old_bool(group, "enable_proxy", False, name)
    fixed: dict[str, float] = {}
    for key, default, low, high, is_float in fixed_specs:
        if is_float:
            fixed[key] = _old_float(group, key, default, low, high, name)
        else:
            fixed[key] = float(_old_int(group, key, int(default), int(low), int(high), name))
    return _Side(
        name=name,
        present=True,
        raw=group,
        pair=pair,
        enabled=enabled,
        max_image_mb=max_image_mb,
        timeout_seconds=timeout_seconds,
        enable_proxy=enable_proxy,
        fixed=fixed,
    )


def _read_new_baidu(raw: dict[str, Any]) -> _New | None:
    if "baidu_config" not in raw:
        return None
    group = raw["baidu_config"]
    if not isinstance(group, dict):
        _fail("baidu_config", "not_object")
    values: dict[str, Any] = {}
    provided: set[str] = set()
    for key in TARGET_BAIDU_KEYS:
        if key not in group:
            continue
        provided.add(key)
        value = group[key]
        if key == "api_key":
            values[key] = _new_credential(value, "baidu_config.api_key")
        elif key == "secret_key":
            values[key] = _new_credential(value, "baidu_config.secret_key")
        elif key in {"enable_enhance", "enable_upscale", "enable_proxy"}:
            values[key] = _new_bool(value, f"baidu_config.{key}")
        elif key == "timeout_seconds":
            values[key] = _new_int(value, 5, 60, "baidu_config.timeout_seconds")
        elif key == "max_image_mb":
            values[key] = _new_int(value, 1, 10, "baidu_config.max_image_mb")
    return _New(raw=group, values=values, provided=provided)


# ---------------------------------------------------------------------------
# mapping rules


def _choose_pair(enh: _Side, ups: _Side, new: _New | None) -> tuple[str, str]:
    old_pair: tuple[str, str] | None
    if enh.pair and ups.pair:
        if enh.pair != ups.pair:
            _fail("baidu_config.api_key", "pair_conflict")
        old_pair = enh.pair
    else:
        old_pair = enh.pair or ups.pair

    if new is None:
        return old_pair or ("", "")

    api_present = "api_key" in new.provided
    secret_present = "secret_key" in new.provided
    if not api_present and not secret_present:
        return old_pair or ("", "")

    api_key = new.values.get("api_key", "") if api_present else ""
    secret_key = new.values.get("secret_key", "") if secret_present else ""
    if bool(api_key) != bool(secret_key):
        path = "baidu_config.api_key" if api_key else "baidu_config.secret_key"
        _fail(path, "half_pair")
    if not api_key and not secret_key:
        if old_pair is not None:
            _fail("baidu_config.api_key", "explicit_empty_conflicts_old")
        return ("", "")
    if old_pair is not None and (api_key, secret_key) != old_pair:
        _fail("baidu_config.api_key", "pair_conflict")
    return (api_key, secret_key)


def _check_billing(
    enh: _Side,
    ups: _Side,
    enable_enhance: bool,
    enable_upscale: bool,
    new: _New | None,
    explicit_new_pair: bool,
    pair: tuple[str, str],
) -> None:
    """Reject an endpoint enabled without its own complete credential pair.

    An endpoint is independently configured when either:

    * the old group for that endpoint was enabled and carried its own whole
      pair, or
    * the same new ``baidu_config`` explicitly enables that endpoint and
      carries a complete new pair.

    A pair inherited from the other old endpoint, or a new pair without the
    matching explicit switch, must not make an endpoint billable.  This is
    checked per endpoint against the final switches.  When the final output
    has no complete pair at all, neither endpoint is billable, so an old
    switch may be preserved without failing the migration.
    """

    if not pair[0] or not pair[1]:
        return

    def independent(side: _Side, key: str) -> bool:
        old_ok = side.present and side.enabled and side.pair is not None
        new_ok = bool(
            new is not None
            and key in new.provided
            and new.values.get(key) is True
            and explicit_new_pair
        )
        return old_ok or new_ok

    if enable_enhance and not independent(enh, "enable_enhance"):
        _fail("baidu_config.api_key", "would_activate_billing")
    if enable_upscale and not independent(ups, "enable_upscale"):
        _fail("baidu_config.api_key", "would_activate_billing")


def _choose_switch(new: _New | None, key: str, old_enabled: bool, path: str) -> bool:
    if new is None or key not in new.provided:
        return old_enabled
    value = new.values[key]
    if old_enabled and not value:
        _fail(path, "conflict_old_effective")
    return value


def _vote(side: _Side, key: str, value: int | bool, default: int | bool) -> int | bool | None:
    if not side.present:
        return None
    if side.enabled or side.pair is not None:
        return value
    if key in side.raw and value != default:
        return value
    return None


def _solve_capacity(enh: _Side, ups: _Side) -> int | None:
    enh_vote = _vote(enh, "max_image_mb", enh.max_image_mb, 10)
    ups_vote = _vote(ups, "max_image_mb", ups.max_image_mb, 4)
    if enh_vote is None and ups_vote is None:
        return None
    solutions = [
        shared
        for shared in range(1, 11)
        if (enh_vote is None or min(shared, 10) == enh_vote)
        and (ups_vote is None or min(shared, 4) == ups_vote)
    ]
    if not solutions:
        _fail("baidu_config.max_image_mb", "no_equivalent_capacity")
    return max(solutions)


def _solve_timeout(enh: _Side, ups: _Side) -> int | None:
    values = [
        value
        for value in (
            _vote(enh, "timeout_seconds", enh.timeout_seconds, 20),
            _vote(ups, "timeout_seconds", ups.timeout_seconds, 20),
        )
        if value is not None
    ]
    if len(set(values)) > 1:
        _fail("baidu_config.timeout_seconds", "no_equivalent_timeout")
    return int(values[0]) if values else None


def _solve_proxy(enh: _Side, ups: _Side) -> bool | None:
    values = [
        value
        for value in (
            _vote(enh, "enable_proxy", enh.enable_proxy, False),
            _vote(ups, "enable_proxy", ups.enable_proxy, False),
        )
        if value is not None
    ]
    if any(values) and not all(values):
        _fail("baidu_config.enable_proxy", "no_equivalent_proxy")
    return bool(values and all(values)) if values else None


def _choose_number(
    new: _New | None,
    key: str,
    solved: int | None,
    default: int,
    path: str,
) -> int:
    if new is None or key not in new.provided:
        return solved if solved is not None else default
    value = new.values[key]
    if solved is not None and value != solved:
        _fail(path, "conflict_old_effective")
    return int(value)


def _choose_bool(
    new: _New | None,
    key: str,
    solved: bool | None,
    default: bool,
    path: str,
) -> bool:
    if new is None or key not in new.provided:
        return solved if solved is not None else default
    value = new.values[key]
    if solved is not None and value != solved:
        _fail(path, "conflict_old_effective")
    return bool(value)


def _check_fixed(side: _Side, key: str, fixed_value: float, path: str) -> None:
    if side.present and key in side.raw and side.fixed[key] != fixed_value:
        _fail(path, "fixed_limit_stricter")


# ---------------------------------------------------------------------------
# retained groups


def _process_optimizer_task(work: dict[str, Any], actions: list[str]) -> None:
    optimizer = _group(work, "optimizer_config")
    if optimizer is not None and "reference_caption" in optimizer:
        del optimizer["reference_caption"]
        actions.append("optimizer_config.reference_caption removed (paid fallback retired)")

    task = _group(work, "task_config")
    if task is not None and "llm_caption_cm_context" in task:
        del task["llm_caption_cm_context"]
        actions.append("task_config.llm_caption_cm_context removed (ChatMemory caption retired)")


def _process_fallback(work: dict[str, Any], actions: list[str]) -> None:
    group = _group(work, "reference_fallback_config")
    if group is None:
        return
    updated = dict(group)

    if "max_extra_attempts" in updated:
        alias = _coerce_int(
            updated["max_extra_attempts"],
            "reference_fallback_config.max_extra_attempts",
        )
        if "max_retries_per_node" in updated:
            _coerce_int(
                updated["max_retries_per_node"],
                "reference_fallback_config.max_retries_per_node",
            )
            del updated["max_extra_attempts"]
            actions.append(
                "reference_fallback_config.max_extra_attempts removed "
                "(kept max_retries_per_node)"
            )
        else:
            if alias not in (0, 1):
                _fail(
                    "reference_fallback_config.max_extra_attempts",
                    "ambiguous_legacy_semantics",
                )
            updated["max_retries_per_node"] = alias
            del updated["max_extra_attempts"]
            actions.append(
                "reference_fallback_config.max_extra_attempts -> max_retries_per_node"
            )

    if "max_retries_per_node" in updated:
        retries = _coerce_int(
            updated["max_retries_per_node"],
            "reference_fallback_config.max_retries_per_node",
        )
        if not 0 <= retries <= 3:
            _fail("reference_fallback_config.max_retries_per_node", "out_of_range")

    if "vision_timeout_seconds" in updated:
        effective = _old_int(
            updated,
            "vision_timeout_seconds",
            20,
            5,
            60,
            "reference_fallback_config",
        )
        if effective != 20:
            _fail(
                "reference_fallback_config.vision_timeout_seconds",
                "nondefault_vision_timeout",
            )
        del updated["vision_timeout_seconds"]
        actions.append("reference_fallback_config.vision_timeout_seconds removed")

    if "caption_prompt" in updated:
        value = updated["caption_prompt"]
        if not isinstance(value, str):
            _fail("reference_fallback_config.caption_prompt", "type_invalid")
        if not value.strip():
            del updated["caption_prompt"]
            actions.append("reference_fallback_config.caption_prompt blank removed")

    if "timeout_seconds" in updated:
        value = updated["timeout_seconds"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            _fail("reference_fallback_config.timeout_seconds", "type_invalid")

    work["reference_fallback_config"] = updated


def _process_compress(work: dict[str, Any], actions: list[str]) -> None:
    group = _group(work, "reference_compress_config")
    if group is None:
        return
    updated = dict(group)

    for old_key, new_key, default, low, high, divisor in (
        ("target_kb", "target_mb", 128, 32, 2048, 1024),
        ("min_bytes", "min_mb", 32768, 0, 1_048_576, 1_048_576),
    ):
        if old_key not in updated:
            continue
        old_effective = _old_int(
            updated, old_key, default, low, high, "reference_compress_config"
        )
        converted = old_effective / divisor
        if new_key in updated:
            new_value = _new_float(
                updated[new_key],
                0.03125 if new_key == "target_mb" else 0.0,
                2.0 if new_key == "target_mb" else 1.0,
                f"reference_compress_config.{new_key}",
            )
            if new_value != converted:
                if old_effective == default:
                    # A present old key that equals its old default has no
                    # effective behaviour to preserve; the explicit new value
                    # wins, as required for mixed configs.
                    del updated[old_key]
                    actions.append(
                        f"reference_compress_config.{old_key} removed "
                        f"(default; {new_key} kept)"
                    )
                    continue
                _fail(f"reference_compress_config.{new_key}", "conflict_old_effective")
            del updated[old_key]
        else:
            updated[new_key] = converted
            del updated[old_key]
        actions.append(f"reference_compress_config.{old_key} -> {new_key}")

    if "max_pixels" in updated:
        effective = _old_int(
            updated,
            "max_pixels",
            40_000_000,
            1_000_000,
            100_000_000,
            "reference_compress_config",
        )
        if effective not in (40_000_000, 16_777_216):
            _fail("reference_compress_config.max_pixels", "fixed_limit_stricter")
        del updated["max_pixels"]
        actions.append("reference_compress_config.max_pixels removed (fixed 4096^2)")

    # Validate new-schema keys that were not produced by the conversion above
    # (e.g. a hand-written target_mb/min_mb in a mixed config).
    if "target_kb" not in group and "target_mb" in group:
        _new_float(
            group["target_mb"],
            0.03125,
            2.0,
            "reference_compress_config.target_mb",
        )
    if "min_bytes" not in group and "min_mb" in group:
        _new_float(
            group["min_mb"],
            0.0,
            1.0,
            "reference_compress_config.min_mb",
        )

    # Preserve the original order of retained keys where possible.
    ordered: dict[str, Any] = {}
    for key, value in group.items():
        if key in {"target_kb", "min_bytes", "max_pixels"}:
            continue
        if key == "target_mb" and "target_kb" in group:
            ordered[key] = updated[key]
            continue
        if key == "min_mb" and "min_bytes" in group:
            ordered[key] = updated[key]
            continue
        ordered[key] = updated.get(key, value)
    for key, value in updated.items():
        if key not in ordered:
            ordered[key] = value
    work["reference_compress_config"] = ordered


# ---------------------------------------------------------------------------
# custom_params


def _separator_index(text: str) -> int:
    positions = [index for index in (text.find("="), text.find(":")) if index >= 0]
    return min(positions) if positions else -1


def _coerce_param(control: str, extra: Any, text: str) -> tuple[Any, str]:
    stripped = text.strip()
    if control == "bool3":
        lowered = stripped.lower()
        if lowered in {"true", "1", "yes", "on"}:
            return True, ""
        if lowered in {"false", "0", "no", "off"}:
            return False, ""
        return None, "invalid_value"
    if control == "int":
        try:
            value = int(stripped)
        except (TypeError, ValueError):
            return None, "invalid_value"
        low, high = extra
        if not low <= value <= high:
            return None, "invalid_value"
        return value, ""
    if control == "select":
        if stripped == "":
            return None, ""
        if stripped not in extra:
            return None, "invalid_value"
        return stripped, ""
    max_length = extra
    if max_length is not None and len(stripped) > int(max_length):
        return None, "invalid_value"
    return stripped, ""


def _parse_custom_params(
    raw: str, api_type: str
) -> tuple[dict[str, Any], dict[str, int]]:
    """Copy of the old parser's effective-key behaviour.

    Returns the effective params and the first line number of each effective
    key.  Error records are intentionally not returned: blocked reports only
    need fixed paths, line numbers and a stable reason, never key names.
    """

    declared = PARAM_FIELDS.get(api_type, {})
    mode = PARAM_MODES.get(api_type, "ignored")
    params: dict[str, Any] = {}
    lines: dict[str, int] = {}
    for index, line in enumerate(raw.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        separator = _separator_index(stripped)
        if separator < 0:
            continue
        key = stripped[:separator].strip()
        value_text = stripped[separator + 1:].strip()
        if not CUSTOM_KEY.fullmatch(key):
            continue
        if key.lower() in RESERVED_PARAM_KEYS:
            continue
        if key in params:
            continue
        field = declared.get(key)
        if field is None:
            params[key] = value_text
            lines[key] = index
            if mode not in {"typed", "free"}:
                # ignored mode accepts the line without a runtime effect
                pass
            continue
        control, extra = field
        value, reason = _coerce_param(control, extra, value_text)
        if reason:
            continue
        if value is None or (isinstance(value, str) and not value):
            continue
        params[key] = value
        lines[key] = index
    # The old loader drops empty string values in effective_params().  Keeping
    # them here would make a behaviourless unknown line look like an effective
    # parameter, and would change duplicate-first semantics.
    effective = {
        key: value
        for key, value in params.items()
        if not (isinstance(value, str) and value == "")
    }
    first_lines = {key: lines[key] for key in effective}
    return effective, first_lines


def _gcd(left: int, right: int) -> int:
    while right:
        left, right = right, left % right
    return left


def _aspect_value(value: Any, *, allow_auto: bool) -> str:
    """Copy of the old xAI/Gemini wire conversion for pure-``size`` checks."""

    text = str(value or "").strip()
    if not text:
        return ""
    if allow_auto and text.lower() == "auto":
        return "auto"
    if re.fullmatch(r"\d+(?:\.\d+)?:\d+(?:\.\d+)?", text):
        return text
    match = re.fullmatch(r"(\d+)\s*[x*]\s*(\d+)", text, re.IGNORECASE)
    if match is None:
        return ""
    width, height = int(match.group(1)), int(match.group(2))
    if width <= 0 or height <= 0:
        return ""
    divisor = _gcd(width, height)
    return f"{width // divisor}:{height // divisor}"


def _process_custom_params(
    item: dict[str, Any],
    path: str,
    api_type: str,
    actions: list[str],
) -> None:
    if "custom_params" not in item:
        return
    raw = item["custom_params"]
    if raw is None or raw == "":
        del item["custom_params"]
        actions.append(f"{path}.custom_params removed (empty)")
        return
    if not isinstance(raw, str):
        _fail(f"{path}.custom_params", "type_invalid")

    if api_type == "astrbot_native":
        # The native adapter parses this only to log DEBUG; it never reaches a
        # request.  With a legal node type/binding it can retire with backup.
        del item["custom_params"]
        actions.append(f"{path}.custom_params removed (native: log-only)")
        return

    params, lines = _parse_custom_params(raw, api_type)

    # xAI's edit_mode default is "json"; an explicit json is behaviourless.
    if api_type == "xai_image" and params.get("edit_mode") == "json":
        del params["edit_mode"]
        lines.pop("edit_mode", None)
        actions.append(f"{path}.custom_params edit_mode=json removed (default)")

    if not params:
        del item["custom_params"]
        actions.append(f"{path}.custom_params removed (no effective keys)")
        return

    if set(params) == {"size"}:
        if api_type == "openai_chat":
            # openai_chat reserves and drops size; it never reaches a request.
            del item["custom_params"]
            actions.append(f"{path}.custom_params removed (openai_chat size unused)")
            return

        size = str(params["size"]).strip()
        default_size = item.get("default_size", _MISSING)
        aspect_protocol = api_type in {"xai_image", "gemini_official"}
        size_aspect = _aspect_value(
            size, allow_auto=api_type == "xai_image"
        )
        if default_size is _MISSING:
            if aspect_protocol and not size_aspect:
                # The old adapter falls through node_size to the implicit
                # "1024x1024" default.  Moving an unusable value into
                # default_size would make the wire value disappear instead.
                _fail(
                    f"{path}.custom_params",
                    "size_wire_not_equivalent",
                    [lines["size"]],
                )
            item["default_size"] = size
            del item["custom_params"]
            actions.append(f"{path}.custom_params size -> default_size")
            return
        if isinstance(default_size, str) and default_size.strip() == "":
            if aspect_protocol and not size_aspect:
                # Explicit empty default_size already means "no wire value";
                # the unusable node size is behaviourless.
                del item["custom_params"]
                actions.append(
                    f"{path}.custom_params removed (size has no wire effect)"
                )
                return
            item["default_size"] = size
            del item["custom_params"]
            actions.append(f"{path}.custom_params size -> empty default_size")
            return
        if not isinstance(default_size, str):
            _fail(f"{path}.default_size", "type_invalid")
        if default_size.strip() == "":
            item["default_size"] = size
            del item["custom_params"]
            actions.append(f"{path}.custom_params size -> empty default_size")
            return
        if default_size.strip() != size:
            _fail(f"{path}.custom_params", "size_conflicts_default_size")
        del item["custom_params"]
        actions.append(f"{path}.custom_params size removed (default_size already equal)")
        return

    _fail(
        f"{path}.custom_params",
        "effective_params_require_review",
        sorted(lines.values()),
    )


def _validate_api_keys(item: dict[str, Any], path: str) -> None:
    if "api_keys" not in item:
        return
    value = item["api_keys"]
    if value is None:
        _fail(path, "type_invalid")
    if isinstance(value, str):
        return
    if isinstance(value, list):
        for entry in value:
            if not isinstance(entry, str):
                _fail(path, "type_invalid")
        return
    _fail(path, "type_invalid")


def _process_providers(work: dict[str, Any], actions: list[str]) -> None:
    if "providers" not in work:
        return
    providers = work["providers"]
    if providers is None:
        return
    if not isinstance(providers, list):
        _fail("providers", "not_list")

    seen: set[str] = set()
    for index, item in enumerate(providers):
        path = f"providers[{index}]"
        if not isinstance(item, dict):
            _fail(path, "not_object")
        ident = item.get("id", _MISSING)
        if not isinstance(ident, str):
            _fail(f"{path}.id", "type_invalid")
        stripped_id = ident.strip()
        if not stripped_id:
            _fail(f"{path}.id", "missing")
        if stripped_id in seen:
            _fail(f"{path}.id", "duplicate")
        seen.add(stripped_id)

        api_type = item.get("api_type", _MISSING)
        if not isinstance(api_type, str):
            _fail(f"{path}.api_type", "type_invalid")
        stripped_type = api_type.strip()
        if stripped_type not in API_TYPES:
            _fail(f"{path}.api_type", "invalid_protocol")

        _validate_api_keys(item, f"{path}.api_keys")
        _process_custom_params(item, path, stripped_type, actions)


def _validate_serializable(config: dict[str, Any]) -> None:
    """Fail before backup if the would-be output cannot be written as JSON."""

    try:
        json.dumps(config, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        _fail("<root>", "not_serializable")


def _validate_target_shape(work: dict[str, Any]) -> None:
    """Reject unknown keys in retained objects the host will clean.

    The host's ``check_config_integrity`` silently removes keys outside the
    target schema.  For a retained object group that is data loss, so the
    migrator blocks before writing.  Provider rows are exempt: inline row
    metadata is preserved by the host template-list cleaner and must not be
    recursed into.
    """

    for name, allowed in _TARGET_OBJECT_KEYS.items():
        if name not in work:
            continue
        group = work[name]
        if group is None and name != "persona_config":
            continue
        if not isinstance(group, dict):
            _fail(name, "not_object")
        for key in group:
            if key not in allowed:
                _fail(name, "unknown_target_key")
        # An omitted persona group/leaf stays omitted; the v1.5.0 schema
        # supplies the default (2).  Do not coerce or clamp an explicit value.
        if name == "persona_config" and "max_companions" in group:
            _new_int(group["max_companions"], 0, 5, "persona_config.max_companions")


def _has_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, (str, list, dict)):
        return bool(value)
    return True


def _validate_root_shape(work: dict[str, Any]) -> None:
    """Block value-bearing root keys the target host schema would erase.

    The host keeps only known root keys.  An unknown root object with data
    cannot be preserved, so the migration must stop before writing.  An
    empty unknown container carries no data and is left for the host to drop.
    The key is never echoed: it may itself be sensitive.
    """

    for key, value in work.items():
        if key not in _TARGET_ROOT_KEYS and _has_value(value):
            _fail("<root>", "unknown_root_value")


# ---------------------------------------------------------------------------
# top-level orchestration


def _build_baidu(
    enh: _Side,
    ups: _Side,
    new: _New | None,
) -> dict[str, Any] | None:
    has_old = enh.present or ups.present
    if not has_old and new is None:
        return None

    _check_fixed(enh, "max_edge", 5000.0, "enhance_config.max_edge")
    _check_fixed(enh, "max_aspect", 4.0, "enhance_config.max_aspect")
    _check_fixed(ups, "max_pixels", 4_000_000.0, "upscale_config.max_pixels")

    pair = _choose_pair(enh, ups, new)
    enable_enhance = _choose_switch(
        new, "enable_enhance", enh.enabled, "baidu_config.enable_enhance"
    )
    enable_upscale = _choose_switch(
        new, "enable_upscale", ups.enabled, "baidu_config.enable_upscale"
    )
    explicit_new_pair = bool(
        new is not None
        and "api_key" in new.provided
        and "secret_key" in new.provided
        and new.values.get("api_key")
        and new.values.get("secret_key")
    )
    _check_billing(
        enh,
        ups,
        enable_enhance,
        enable_upscale,
        new,
        explicit_new_pair,
        pair,
    )
    capacity = _choose_number(
        new,
        "max_image_mb",
        _solve_capacity(enh, ups),
        10,
        "baidu_config.max_image_mb",
    )
    timeout = _choose_number(
        new,
        "timeout_seconds",
        _solve_timeout(enh, ups),
        20,
        "baidu_config.timeout_seconds",
    )
    proxy = _choose_bool(
        new,
        "enable_proxy",
        _solve_proxy(enh, ups),
        False,
        "baidu_config.enable_proxy",
    )

    baidu: dict[str, Any] = {
        "api_key": pair[0],
        "secret_key": pair[1],
        "enable_enhance": enable_enhance,
        "enable_upscale": enable_upscale,
        "timeout_seconds": timeout,
        "enable_proxy": proxy,
        "max_image_mb": capacity,
    }
    if new is not None:
        for key, value in new.raw.items():
            if key not in baidu:
                baidu[key] = copy.deepcopy(value)
    return baidu


def _reorder(
    raw: dict[str, Any], work: dict[str, Any], baidu: dict[str, Any] | None
) -> dict[str, Any]:
    ordered: dict[str, Any] = {}
    inserted = False
    for key in raw:
        if key in {"enhance_config", "upscale_config"}:
            if baidu is not None and not inserted:
                ordered["baidu_config"] = baidu
                inserted = True
            continue
        if key == "experimental_reference_config":
            continue
        if key == "baidu_config":
            if baidu is not None:
                ordered["baidu_config"] = baidu
                inserted = True
            continue
        ordered[key] = work[key]
    if baidu is not None and not inserted:
        ordered["baidu_config"] = baidu
    return ordered


def _migrate(raw: dict[str, Any], actions: list[str]) -> dict[str, Any]:
    enh = _read_side(
        raw,
        "enhance_config",
        10,
        (
            ("max_edge", 5000, 16, 5000, False),
            ("max_aspect", 4.0, 1.0, 4.0, True),
        ),
    )
    ups = _read_side(
        raw,
        "upscale_config",
        4,
        (("max_pixels", 4_000_000, 100_000, 4_000_000, False),),
    )
    new = _read_new_baidu(raw)
    baidu = _build_baidu(enh, ups, new)

    work = copy.deepcopy(raw)
    work.pop("enhance_config", None)
    work.pop("upscale_config", None)
    work.pop("experimental_reference_config", None)
    if baidu is not None:
        work["baidu_config"] = baidu

    if enh.present or ups.present:
        actions.append("enhance_config/upscale_config merged into baidu_config")
    if "experimental_reference_config" in raw:
        actions.append("experimental_reference_config removed (retired group)")

    _process_optimizer_task(work, actions)
    _process_fallback(work, actions)
    _process_compress(work, actions)
    _process_providers(work, actions)
    _validate_serializable(work)
    _validate_target_shape(work)
    _validate_root_shape(work)

    return _reorder(raw, work, baidu)


def build_plan(raw: dict[str, Any]) -> Plan:
    """Pure in-memory migration; never touches the filesystem."""

    actions: list[str] = []
    try:
        if not isinstance(raw, dict):
            _fail("<root>", "not_object")
        _validate_unicode(raw)
        config = _migrate(raw, actions)
    except _Blocked as exc:
        return Plan(config=None, actions=actions, blocks=[exc.block])
    return Plan(config=config, actions=actions, blocks=[])


# ---------------------------------------------------------------------------
# file I/O


def _serialize(config: dict[str, Any], had_bom: bool) -> bytes:
    text = json.dumps(
        config, ensure_ascii=False, indent=2, allow_nan=False
    )
    if not text.endswith("\n"):
        text += "\n"
    payload = text.encode("utf-8")
    return (BOM if had_bom else b"") + payload


def _fsync_dir(path: Path) -> None:
    """Persist a directory entry; errors must never be swallowed.

    A backup is only usable if its directory entry survives a crash, and the
    caller must be able to distinguish "replaced" from "replaced but not
    durable".
    """

    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _input_state_matches(
    path: Path, expected_stat: os.stat_result, expected_bytes: bytes
) -> bool:
    try:
        current = os.stat(path, follow_symlinks=False)
        data = path.read_bytes()
    except OSError:
        return False
    return (
        stat.S_ISREG(current.st_mode)
        and current.st_dev == expected_stat.st_dev
        and current.st_ino == expected_stat.st_ino
        and current.st_mode == expected_stat.st_mode
        and current.st_uid == expected_stat.st_uid
        and current.st_gid == expected_stat.st_gid
        and current.st_size == expected_stat.st_size
        and current.st_mtime_ns == expected_stat.st_mtime_ns
        and data == expected_bytes
    )


def _backup_block(path: Path, reason: str) -> Report:
    return Report(status="blocked", changed=False, blocks=[Block(str(path), reason)])


def migrate_file(
    path: str | os.PathLike[str],
    *,
    apply: bool = False,
    backup_path: str | os.PathLike[str] | None = None,
) -> Report:
    """Precheck or apply the migration for one config file.

    ``apply=False`` (default) writes nothing.  ``apply=True`` writes a 0600
    byte-for-byte backup and then atomically replaces the original.  If any
    step fails the original file is left unchanged, or is recoverable from the
    backup that was made durable before the replacement attempt.
    """

    config_path = Path(path)
    if config_path.is_symlink():
        return _backup_block(config_path, "config_is_symlink")
    try:
        initial_stat = os.stat(config_path, follow_symlinks=False)
    except FileNotFoundError:
        return Report(status="error", changed=False, message="config not found")
    except OSError:
        return Report(status="error", changed=False, message="config is not readable")
    if not stat.S_ISREG(initial_stat.st_mode):
        return Report(
            status="error", changed=False, message="config is not a regular file"
        )

    try:
        original = config_path.read_bytes()
    except OSError:
        return Report(status="error", changed=False, message="config is not readable")

    had_bom = original.startswith(BOM)
    try:
        text = original.decode("utf-8-sig")
    except UnicodeDecodeError:
        return Report(status="error", changed=False, message="config is not valid UTF-8")

    try:
        raw = _loads_strict(text)
    except _JsonSyntaxError as exc:
        return Report(
            status="error",
            changed=False,
            message=f"invalid JSON at line {exc.line} column {exc.column}",
        )
    except _Blocked as exc:
        return Report(status="blocked", changed=False, blocks=[exc.block])

    plan = build_plan(raw)
    if plan.blocks:
        return Report(
            status="blocked", changed=False, actions=plan.actions, blocks=plan.blocks
        )
    if plan.config is None or plan.config == raw:
        return Report(status="noop", changed=False, actions=plan.actions)

    if not os.access(config_path.parent, os.W_OK):
        return _backup_block(config_path.parent, "parent_not_writable")

    destination = (
        Path(backup_path)
        if backup_path is not None
        else config_path.with_name(config_path.name + DEFAULT_BACKUP_SUFFIX)
    )
    if os.path.abspath(destination) == os.path.abspath(config_path):
        return _backup_block(config_path, "backup_path_is_config")
    if os.path.lexists(destination):
        return _backup_block(destination, "backup_exists")
    if destination.resolve() == config_path.resolve():
        return _backup_block(config_path, "backup_path_is_config")
    if not os.access(destination.parent, os.W_OK):
        return _backup_block(destination.parent, "backup_dir_not_writable")

    if not apply:
        return Report(status="precheck", changed=True, actions=plan.actions)

    try:
        encoded = _serialize(plan.config, had_bom)
    except (TypeError, ValueError):
        return Report(
            status="error",
            changed=False,
            actions=plan.actions,
            message="migrated config is not serializable; nothing written",
        )

    if not _input_state_matches(config_path, initial_stat, original):
        return Report(
            status="error",
            changed=False,
            actions=plan.actions,
            message="config changed after precheck; nothing written",
        )

    mode = stat.S_IMODE(initial_stat.st_mode)
    try:
        fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _backup_block(destination, "backup_exists")
    except OSError:
        return Report(
            status="error",
            changed=False,
            actions=plan.actions,
            message="backup could not be created",
        )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(original)
            handle.flush()
            # Final 0600 must be part of the same inode that is fsynced.
            os.fchmod(handle.fileno(), 0o600)
            os.fsync(handle.fileno())
        backup_stat = os.stat(destination, follow_symlinks=False)
        if not stat.S_ISREG(backup_stat.st_mode) or stat.S_IMODE(
            backup_stat.st_mode
        ) != 0o600:
            raise OSError("backup restrictions were not applied")
        _fsync_dir(destination.parent)
    except OSError:
        try:
            destination.unlink()
        except OSError:
            pass
        return Report(
            status="error",
            changed=False,
            actions=plan.actions,
            message="backup could not be made durable; nothing replaced",
        )

    if not _input_state_matches(config_path, initial_stat, original):
        return Report(
            status="error",
            changed=False,
            actions=plan.actions,
            backup_path=str(destination),
            message="config changed during backup; not replaced",
        )

    temporary: str | None = None
    ownership_failed = False
    try:
        fd, temporary = tempfile.mkstemp(
            prefix=".migrate_v143.", suffix=".tmp", dir=str(config_path.parent)
        )
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            # The final mode and ownership belong to this same inode and must
            # be set and verified before its last fsync, not after it.
            os.fchmod(handle.fileno(), mode)
            try:
                os.fchown(
                    handle.fileno(), initial_stat.st_uid, initial_stat.st_gid
                )
            except (AttributeError, OSError):
                ownership_failed = True
                raise OSError("original ownership could not be preserved")
            os.fsync(handle.fileno())
        temporary_stat = os.stat(temporary, follow_symlinks=False)
        if (
            not stat.S_ISREG(temporary_stat.st_mode)
            or stat.S_IMODE(temporary_stat.st_mode) != mode
            or temporary_stat.st_uid != initial_stat.st_uid
            or temporary_stat.st_gid != initial_stat.st_gid
        ):
            raise OSError("temporary identity did not match the original")
    except OSError:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
        if ownership_failed:
            return Report(
                status="error",
                changed=False,
                actions=plan.actions,
                backup_path=str(destination),
                message=(
                    "original ownership could not be preserved; "
                    "original unchanged and backup retained"
                ),
            )
        return Report(
            status="error",
            changed=False,
            actions=plan.actions,
            backup_path=str(destination),
            message=(
                "temporary file could not preserve identity; "
                "original unchanged and backup retained"
            ),
        )

    if not _input_state_matches(config_path, initial_stat, original):
        try:
            os.unlink(temporary)
        except OSError:
            pass
        return Report(
            status="error",
            changed=False,
            actions=plan.actions,
            backup_path=str(destination),
            message="config changed before replace; not replaced",
        )

    try:
        os.replace(temporary, config_path)
    except OSError:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        return Report(
            status="error",
            changed=False,
            actions=plan.actions,
            backup_path=str(destination),
            message=(
                "atomic replace failed; original unchanged and backup retained"
            ),
        )
    temporary = None

    try:
        _fsync_dir(config_path.parent)
    except OSError:
        return Report(
            status="error",
            changed=True,
            actions=plan.actions,
            backup_path=str(destination),
            message=(
                "config replaced but directory fsync failed; "
                "backup retained for rollback"
            ),
        )

    return Report(
        status="applied",
        changed=True,
        actions=plan.actions,
        backup_path=str(destination),
    )


# ---------------------------------------------------------------------------
# CLI


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Migrate IMAGO·FUSION v1.4.1/v1.4.2 configuration to the v1.4.3 format "
            "(also applicable to Fusion v1.5.0). "
            "Dry-run by default; --apply writes a 0600 backup then replaces atomically."
        )
    )
    parser.add_argument("--config", required=True, help="path to imago_fusion_config.json")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", dest="apply", action="store_false", help="dry-run (default)")
    mode.add_argument("--apply", action="store_true", help="write the migration")
    parser.set_defaults(apply=False)
    parser.add_argument("--backup", default=None, help="optional backup path")
    parser.add_argument("--json", action="store_true", help="machine-readable report")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    report = migrate_file(args.config, apply=args.apply, backup_path=args.backup)
    if args.json:
        print(json.dumps(report.to_json(), ensure_ascii=False, indent=2))
    else:
        print(report.to_text())
    return 0 if report.status in {"noop", "precheck", "applied"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
