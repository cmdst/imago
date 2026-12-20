"""System settings projection and atomic partial writes (used by PageAPI)."""
from __future__ import annotations

import ipaddress
import math
import re
from collections.abc import Iterable, Mapping, MutableMapping
from typing import Any
from urllib.parse import urlsplit

from ..core.config import STYLE_OPTIONS
from ..core.models import IMAGE_REVIEW_THRESHOLDS, MAX_PROMPT_RULE_CHARS, PROMPT_KEYS
from ..core.prompt_snapshot import redact_snapshot_text

MASKED_SECRET = "********"
BAIDU_EXTENSION_SWITCHES = frozenset({"enable_color_enhance", "enable_contrast_enhance", "enable_dehaze"})
_BAIDU_SECRETS = frozenset({"api_key", "secret_key"})
_CLEAR_FIELDS = {f"clear_{key}": key for key in _BAIDU_SECRETS}
_MISSING = object()

# These defaults/ranges follow core.config and the plugin schema. Explicit field lists
# keep new/private configuration keys out of this surface unless deliberately added.
_TOP = {"proxy_url": "", "log_with_bot_id": False, "template_override": False}
_GROUPS: dict[str, dict[str, Any]] = {
    "optimizer_config": {
        "enable_optimizer": True, "optimizer_provider_id": "", "vision_provider_id": "",
        "optimizer_style": "default(通用)", "optimizer_prompt": "", "optimize_plain_draw": False,
        "fallback_style_injection": False, "smart_parameters": False,
    },
    "prompt_config": dict.fromkeys(PROMPT_KEYS, ""),
    "finished_library_config": {"enable": False, "cooldown_seconds": 3600},
    "reference_decision_config": {
        "enable": False, "provider_id": "", "mode": "tags", "max_dynamic": 2, "skip_with_external": True,
    },
    "image_review_config": {
        "enable": False, "provider_id": "", "safety": True, "safety_level": "standard",
        "defects": True, "defects_level": "standard", "semantics": True, "semantics_level": "standard",
        "max_redraws": 1, "network_retries": 1, "final_policy": "block", "timeout_seconds": 15,
    },
    "task_config": {
        "generation_timeout": 300, "llm_retry": 1, "max_concurrent_tasks": 2, "debug_mode": False,
        "llm_caption": False, "llm_caption_pregen": False, "at_trigger_user": True,
        "inject_reference_note": True, "inject_identity_summary": True,
    },
    "persona_config": {"max_companions": 3},
    "storage_config": {"max_upload_mb": 20, "temp_cache_mb": 512, "block_private_networks": True},
    "reference_compress_config": {
        "enable": True, "max_edge": 1536, "jpeg_quality": 85, "keep_alpha": False,
        "target_mb": 0.125, "min_mb": 0.03125,
    },
    "reference_fallback_config": {
        "enable": False, "max_retries_per_node": 1, "caption_max_chars": 200,
        "timeout_seconds": 0, "notify_user": True, "caption_prompt": "",
    },
    "baidu_config": {
        "api_key": "", "secret_key": "", "enable_enhance": False, "enable_upscale": False,
        "enable_color_enhance": False, "enable_contrast_enhance": False, "enable_dehaze": False,
        "timeout_seconds": 20, "enable_proxy": False, "max_image_mb": 10,
    },
    "quota_config": {
        "enable_quota": False, "enable_daily_refresh": True, "daily_quota_target": 0,
        "enable_checkin": False, "daily_checkin_quota_min": 1, "daily_checkin_quota_max": 3,
        "unlimited_whitelist_ids": [], "blacklist_ids": [],
    },
}
_RANGES = {
    "finished_library_config.cooldown_seconds": (0, 604800),
    "reference_decision_config.max_dynamic": (1, 8),
    "image_review_config.max_redraws": (0, 2),
    "image_review_config.network_retries": (0, 2),
    "image_review_config.timeout_seconds": (3, 60),
    "task_config.generation_timeout": (30, None),
    "task_config.llm_retry": (1, 5),
    "task_config.max_concurrent_tasks": (1, None),
    "persona_config.max_companions": (1, 5),
    "storage_config.max_upload_mb": (1, None),
    "storage_config.temp_cache_mb": (16, None),
    "reference_compress_config.max_edge": (0, 4096),
    "reference_compress_config.jpeg_quality": (40, 95),
    "reference_compress_config.target_mb": (0.03125, 2.0),
    "reference_compress_config.min_mb": (0.0, 1.0),
    "reference_fallback_config.max_retries_per_node": (0, 3),
    "reference_fallback_config.caption_max_chars": (80, 400),
    "reference_fallback_config.timeout_seconds": (0, 3600),
    "baidu_config.timeout_seconds": (5, 60),
    "baidu_config.max_image_mb": (1, 10),
    "quota_config.daily_quota_target": (0, None),
    "quota_config.daily_checkin_quota_min": (0, None),
    "quota_config.daily_checkin_quota_max": (0, None),
}
_STYLE_LABELS = {value: label for label, value in STYLE_OPTIONS.items()}
_PROVIDER_FIELDS = frozenset({"optimizer_config.optimizer_provider_id", "optimizer_config.vision_provider_id",
                              "reference_decision_config.provider_id"})
_HOST_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


class SettingsError(ValueError):
    """Structured client-safe errors; never include input values or exception details."""

    def __init__(self, message: str, *, field: str = "", code: str = "invalid_settings", status: int = 400, **extra: Any):
        super().__init__(message)
        self.field = field
        self.code = code
        self.status = status
        self.extra = extra


def _group(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _proxy_has_auth(url: str) -> bool:
    """Validate the HTTP(S) proxy syntax offline; return whether it has userinfo."""
    try:
        if any(ch.isspace() or not ch.isprintable() or ch == "\\" for ch in url) or "?" in url or "#" in url:
            raise ValueError
        parsed = urlsplit(url)
        host = parsed.hostname
        auth, sep, authority = parsed.netloc.rpartition("@")
        if (
            parsed.scheme not in {"http", "https"} or not host or parsed.path not in {"", "/"}
            or parsed.port == 0 or authority.endswith(":")
            or (sep and (not parsed.username or "@" in auth or MASKED_SECRET in auth or re.search(r"%(?![0-9a-fA-F]{2})", auth)))
        ):
            raise ValueError
        if authority.startswith("["):
            if not re.fullmatch(r"\[[^\[\]]+\](?::[0-9]+)?", authority):
                raise ValueError
            ipaddress.IPv6Address(host)
        else:
            ascii_host = host.encode("idna").decode("ascii").removesuffix(".")
            if len(ascii_host) > 253 or not all(_HOST_LABEL.fullmatch(label) for label in ascii_host.split(".")):
                raise ValueError
        return bool(sep)
    except ValueError:
        raise SettingsError("代理必须是合法的 HTTP(S) URL，不含路径、查询或片段", field="proxy_url", code="invalid_proxy_url") from None


def _display_proxy(raw: Any) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return ""
    if isinstance(raw, str):
        value = raw.strip()
        try:
            if not _proxy_has_auth(value):
                return value
        except SettingsError:
            # Malformed legacy URLs may still contain credentials, so mask them too.
            pass
    return MASKED_SECRET


def _value(field: str, value: Any, default: Any, *, from_storage: bool = False) -> Any:
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        if from_storage and isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in {"true", "1", "yes", "on"}:
                return True
            if lowered in {"false", "0", "no", "off", ""}:
                return False
    elif isinstance(default, (int, float)):
        try:
            if isinstance(value, bool):
                raise ValueError
            if isinstance(default, int):
                if not (isinstance(value, int) or (from_storage and isinstance(value, str))):
                    raise ValueError
                converted = int(value)
            else:
                if not (isinstance(value, (int, float)) or (from_storage and isinstance(value, str))):
                    raise ValueError
                converted = float(value)
                if not math.isfinite(converted):
                    raise ValueError
            if from_storage and field == "persona_config.max_companions" and converted == 0:
                return 0  # v1.7.0 及更早版本可显式关闭合照。
            low, high = _RANGES[field]
            if converted >= low and (high is None or converted <= high):
                return converted
            if from_storage:
                return max(low, converted) if high is None else min(high, max(low, converted))
            raise SettingsError("数值超出允许范围", field=field)
        except (ValueError, OverflowError) as exc:
            if isinstance(exc, SettingsError):
                raise
    elif isinstance(default, list):
        if from_storage and isinstance(value, str):
            value = value.splitlines()
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            return list(dict.fromkeys(item.strip() for item in value if item.strip()))
    elif isinstance(value, str):
        if field.startswith("prompt_config."):
            if len(value) <= MAX_PROMPT_RULE_CHARS:
                return value
        elif field == "reference_decision_config.mode":
            if value in ("tags", "vision"):
                return value
        elif field in ("reference_decision_config.provider_id", "image_review_config.provider_id"):
            if (len(value) <= 256 and (not value or value.isprintable()) and value.strip() != MASKED_SECRET
                    and (field == "reference_decision_config.provider_id"
                         or redact_snapshot_text(value, (), identifier=True) == value)):
                return value.strip()
        elif field in ("image_review_config.safety_level", "image_review_config.defects_level",
                       "image_review_config.semantics_level"):
            if value in IMAGE_REVIEW_THRESHOLDS:
                return value
        elif field == "image_review_config.final_policy":
            if value in ("block", "warn"):
                return value
        elif field == "optimizer_config.optimizer_style":
            option = value.strip()
            if option in STYLE_OPTIONS:
                return option
            if option in _STYLE_LABELS:
                return _STYLE_LABELS[option]
        else:
            return value.strip() if field in _PROVIDER_FIELDS else value
    if from_storage:
        return [] if isinstance(default, list) else default
    raise SettingsError("设置值类型或选项无效", field=field)


def settings_snapshot(raw_config: Mapping[str, Any], chat_providers: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Return only the allowed settings and AstrBot chat metadata (never drawing nodes)."""
    settings = {
        field: _value(field, raw_config.get(field), default, from_storage=True)
        for field, default in _TOP.items() if field != "proxy_url"
    }
    settings["proxy_url"] = _display_proxy(raw_config.get("proxy_url"))
    for group, fields in _GROUPS.items():
        raw = _group(raw_config.get(group))
        settings[group] = {
            key: (MASKED_SECRET if isinstance(raw.get(key), str) and raw[key].strip() else "")
            if group == "baidu_config" and key in _BAIDU_SECRETS
            else _value(f"{group}.{key}", raw.get(key), default, from_storage=True)
            for key, default in fields.items()
        }
    quota = settings["quota_config"]
    quota["daily_checkin_quota_max"] = max(quota["daily_checkin_quota_min"], quota["daily_checkin_quota_max"])
    return {
        "settings": settings,
        "chat_providers": [
            {key: row.get(key, "") for key in ("id", "model", "type") if isinstance(row.get(key, ""), str)}
            for row in chat_providers if isinstance(row, Mapping)
        ],
    }


def _settings_patch(raw_config: Mapping[str, Any], body: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(body, Mapping) or ("settings" in body and set(body) != {"settings"}):
        raise SettingsError("请求必须是设置对象，或仅包含 settings 对象", field="settings")
    patch = body.get("settings", body)
    if not isinstance(patch, Mapping):
        raise SettingsError("settings 必须是对象", field="settings")
    updates: dict[str, Any] = {}
    for key, item in patch.items():
        if key == "proxy_url":
            url = _value(key, item, _TOP[key]).strip()
            if url and url != MASKED_SECRET:
                _proxy_has_auth(url)
            if url != MASKED_SECRET:
                updates[key] = url
        elif key in _TOP:
            updates[key] = _value(key, item, _TOP[key])
        elif key in _GROUPS:
            if not isinstance(item, Mapping):
                raise SettingsError("配置组必须是对象", field=key)
            fields = _GROUPS[key]
            old_group = _group(raw_config.get(key))
            new_group = dict(old_group)
            clear = set()
            if key == "baidu_config":
                clear = {
                    secret for flag, secret in _CLEAR_FIELDS.items()
                    if flag in item and _value(f"{key}.{flag}", item[flag], False)
                }
            for name, value in item.items():
                if key == "baidu_config" and name in _CLEAR_FIELDS:
                    continue
                if name not in fields:
                    raise SettingsError("配置组包含不支持的字段", field=key, code="unknown_settings_field")
                value = _value(f"{key}.{name}", value, fields[name])
                if key == "baidu_config" and name in _BAIDU_SECRETS:
                    value = value.strip()
                    if not value or value == MASKED_SECRET:
                        continue
                new_group[name] = value
            for secret in clear:
                new_group[secret] = ""
            if key == "quota_config" and {"daily_checkin_quota_min", "daily_checkin_quota_max"} & item.keys():
                low, high = (
                    _value(f"{key}.{name}", new_group.get(name), fields[name], from_storage=True)
                    for name in ("daily_checkin_quota_min", "daily_checkin_quota_max")
                )
                if low > high:
                    raise SettingsError("签到额度上限不能低于下限", field="quota_config.daily_checkin_quota_max")
            if new_group != old_group:
                updates[key] = new_group
        else:
            raise SettingsError("设置中包含不支持的字段；绘图节点请使用节点接口", field="settings", code="unknown_settings_field")
    return updates


def save_settings(
    raw_config: MutableMapping[str, Any], body: Mapping[str, Any], chat_providers: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """Validate before writing; restore only touched keys and re-persist if save fails."""
    updates = _settings_patch(raw_config, body)
    result = settings_snapshot({**raw_config, **updates}, chat_providers)
    if not updates:
        return result
    save_fn = getattr(raw_config, "save_config", None)
    if not callable(save_fn):
        raise SettingsError("当前 AstrBot 配置对象不支持持久化", code="config_unsupported", status=500)
    before = {key: raw_config.get(key, _MISSING) for key in updates}
    try:
        raw_config.update(updates)
        save_fn()
    except Exception:
        for key, previous in before.items():
            if previous is _MISSING:
                raw_config.pop(key, None)
            else:
                raw_config[key] = previous
        try:
            save_fn()
        except Exception:
            raise SettingsError(
                "无法保存系统设置；磁盘回滚失败，请人工核对配置", code="config_write_failed",
                status=500, rollback="failed", config_restored=False,
            ) from None
        raise SettingsError(
            "无法保存系统设置；已恢复保存前状态", code="config_write_failed",
            status=500, rollback="ok", config_restored=True,
        ) from None
    return result
