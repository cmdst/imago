"""Read-only, bounded model discovery for the WebUI (no generation or redirects)."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import re
from collections.abc import Mapping
from urllib.parse import urlsplit, urlunsplit

import aiohttp

from ..core.network import _resolve_checked_url

SUPPORTED_TYPES = frozenset({"openai_chat", "openai_image", "gemini_official", "xai_image"})
TIMEOUT_SECONDS = 8
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_MODELS = 500
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@+-]{0,199}\Z")
# Some nonconforming servers reflect secrets in otherwise valid-looking IDs.
_TOKEN_SHAPE = re.compile(
    r"(?:^|[/@:])(?:sk[-_][\w-]{12,}|xai-[\w-]{12,}|AIza[\w-]{20,}|"
    r"(?:gh[porsu]_|github_pat_|hf_|xox[baprs]-|ya29\.)[\w.-]{12,}|"
    r"eyJ[\w-]+\.[\w-]+\.[\w-]+)(?=$|[/@:])", re.ASCII,
)


class ProbeError(ValueError):
    """Only fixed, client-safe messages may be passed to this exception."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def checked_base_url(value: str) -> str:
    value = value.strip()
    try:
        parts = urlsplit(value)
        if (
            len(value) > 2048 or parts.scheme not in {"http", "https"} or not parts.hostname
            or parts.username is not None or parts.password is not None
            or any(char in value for char in ("?", "#", "\\"))
            or any(char.isspace() or not char.isprintable() for char in value)
            or parts.port == 0 or "%" in parts.netloc
        ):
            raise ValueError
        # Require an ordinary authority (no suffix after a bracketed IP and no
        # noncanonical port). Binding, DNS, and the HTTP client must agree on it.
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        authority = host if parts.port is None else f"{host}:{parts.port}"
        if parts.netloc.lower() != authority:
            raise ValueError
    except ValueError:
        raise ProbeError("invalid_base_url", "请输入不含凭据、查询参数和片段的 HTTP(S) 接口地址。") from None
    return value.rstrip("/")


async def _resolve_target(url: str, *, block_private: bool) -> tuple[str, dict | None]:
    if not block_private:
        return url, None
    parts = urlsplit(url)
    # Reuse the existing private-address guard and its checked-IP pinning. The
    # reference downloader only pins HTTP; pin HTTPS too here (including CONNECT
    # via a proxy), retaining the original host for both TLS verification and Host.
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    port = parts.port or (443 if parts.scheme == "https" else 80)
    check_url = urlunsplit(("http", f"{host}:{port}", parts.path, "", ""))
    checked_url, pinned_headers = await _resolve_checked_url(check_url, block_private=True)
    if not pinned_headers:  # Fail closed if DNS returned no usable records.
        raise ValueError("no checked address")
    checked = urlsplit(checked_url)
    ipaddress.ip_address(checked.hostname)
    host_header = host if parts.port is None else f"{host}:{port}"
    return urlunsplit((parts.scheme, checked.netloc, parts.path, "", "")), {"Host": host_header}


def _models(payload, *, gemini: bool, secrets: set[str]) -> list[str]:
    field, id_field = ("models", "name") if gemini else ("data", "id")
    entries = payload.get(field) if isinstance(payload, dict) and "error" not in payload else None
    if not isinstance(entries, list):
        raise ProbeError("invalid_response", "上游没有返回标准的模型列表。")
    models: dict[str, None] = {}
    for entry in entries:
        candidate = entry.get(id_field) if isinstance(entry, Mapping) else None
        if not isinstance(candidate, str):
            continue
        if gemini:
            # GeminiAdapter prepends /models/ itself; its model setting is the bare ID.
            candidate = candidate.removeprefix("models/")
        if not _MODEL_ID.fullmatch(candidate) or (gemini and "/" in candidate):
            continue
        if _TOKEN_SHAPE.search(candidate) or any(secret in candidate for secret in secrets):
            continue
        models[candidate] = None
        if len(models) >= MAX_MODELS:
            break
    if entries and not models:
        raise ProbeError("invalid_response", "上游没有返回可用的模型 ID。")
    return list(models)


async def discover_models(
    api_type: str, base_url: str, keys: list[str], *, proxy_url: str, block_private: bool,
    session_factory=None, resolver=None, redact_secrets: set[str] | None = None,
) -> list[str]:
    gemini = api_type == "gemini_official"
    url = f"{base_url}/models"
    # One bounded request: don't rotate secrets or silently retry with stored ones.
    auth = {"x-goog-api-key": keys[0]} if gemini else {"Authorization": f"Bearer {keys[0]}"}

    async def fetch() -> list[str]:
        try:
            request_url, extra_headers = await (resolver or _resolve_target)(url, block_private=block_private)
        except ValueError:
            raise ProbeError("network_blocked", "目标地址无法解析或被网络安全策略阻止。") from None
        options = {"proxy": proxy_url} if proxy_url else {}
        parts = urlsplit(url)
        if parts.scheme == "https" and urlsplit(request_url).hostname != parts.hostname:
            options["server_hostname"] = parts.hostname.encode("idna").decode("ascii")
        headers = {**(extra_headers or {}), **auth, "Accept": "application/json", "Accept-Encoding": "identity"}
        async with (session_factory or aiohttp.ClientSession)(
            timeout=aiohttp.ClientTimeout(total=TIMEOUT_SECONDS, connect=4, sock_read=4),
            trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(),
            auto_decompress=False,
        ) as session:
            async with session.get(request_url, headers=headers, allow_redirects=False, **options) as response:
                status = response.status
                if 300 <= status < 400:
                    raise ProbeError("redirect_blocked", "上游要求重定向；为保护 API Key，测试未跟随跳转。")
                if status in {401, 403}:
                    raise ProbeError("authentication_failed", "上游拒绝鉴权，请检查 API Key 和权限。")
                if status in {404, 405}:
                    raise ProbeError("models_unavailable", "上游未提供标准模型列表，可手动填写模型。")
                if status == 429:
                    raise ProbeError("rate_limited", "上游限制了请求频率，请稍后再试。")
                if not 200 <= status < 300:
                    raise ProbeError("upstream_failed", "上游未能返回模型列表，请稍后再试。")
                if (response.content_length or 0) > MAX_RESPONSE_BYTES:
                    raise ProbeError("response_too_large", "上游模型列表超过允许大小。")
                data = bytearray()
                async for chunk in response.content.iter_chunked(16384):
                    if len(data) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise ProbeError("response_too_large", "上游模型列表超过允许大小。")
                    data.extend(chunk)
        try:
            payload = json.loads(data)
        except (ValueError, UnicodeError, RecursionError):
            raise ProbeError("invalid_response", "上游没有返回标准的模型列表。") from None
        return _models(payload, gemini=gemini, secrets=set(keys).union(redact_secrets or ()))

    try:
        return await asyncio.wait_for(fetch(), timeout=TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        raise ProbeError("timeout", "连接测试超时，请检查接口地址或代理。") from None
    except (aiohttp.ClientError, OSError):
        raise ProbeError("connection_failed", "无法连接上游，请检查接口地址或代理。") from None
