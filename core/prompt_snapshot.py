"""Log projection for an Imago image dispatch; never serialize a transport body."""
from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from urllib.parse import parse_qsl, quote, quote_plus, unquote, urlsplit

from .security import redact

# Snapshot redaction relies on word boundaries. Fail closed for any residual
# credential or image marker, including ones directly adjacent to CJK text.
SENSITIVE_MARKER = re.compile(
    r"(?<![a-z])(?:(?:api[_-]?)?keys?|token|secret|password|cookie|authorization)\s*[:=：]\s*(?!<redacted>)\S"
    r"|bearer\s+(?!<redacted>)\S|sk-[a-z0-9_-]{8,}"
    r"|base64[:,]|data:image|iVBORw|/9j/|R0lGOD|UklGR|[a-z0-9_+/-]{64,}",
    re.IGNORECASE,
)

_MASK = "<redacted>"
# Cover arbitrary media types, URL-safe base64 and URI parameters, not just
# data:image/png. URI payloads and ordinary URLs are never needed in a snapshot.
_DATA = re.compile(
    r"(?i)\b(?:data:[^\s,<>\"']*,|base64://)[^\s<>\"']*(?:\r?\n[ \t]*"
    r"(?:[A-Za-z0-9+/_-]{32,}={0,2}|[A-Za-z0-9+/_-]{2,}={1,2})(?=\s|$))*"
)
_URL = re.compile(r"(?i)(?:\b[a-z][a-z0-9+.-]*:(?:\\?/){2}|(?<![:\w/])//)[^\s<>\"']+")
_AUTHORITY = re.compile(r"(?<![^\s<>\"'(\[])[^\s:/@<>\"']+:[^\s/@<>\"']+@[^\s/<>\"']+")
# Free-form text cannot distinguish every short base64 string from an ordinary
# word. Catch bare opaque runs and common image signatures, as well as bytes repr.
_BARE_ENCODED = re.compile(r"(?<![\w+/-])[A-Za-z0-9+/_-]{32,}={0,2}(?![\w+/-])")
_OPAQUE = re.compile(
    r"(?<![\w+/-])(?:iVBORw0KGgo|/9j/|R0lGOD|UklGR|PHN2Zy)[A-Za-z0-9+/_=-]*"
    r"(?![\w+/-])|(?<!\w)b(?P<q>['\"])(?:\\[^\r\n]|(?!(?P=q))[^\\\r\n])*(?P=q)"
    r"|(?<![\w-])(?:sk-[A-Za-z0-9_-]{16,}|AIza[A-Za-z0-9_-]{35}|"
    r"eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)"
)
_EXTRA_AUTH = re.compile(
    r"(?i)(?<![\w-])(?:(?:proxy[_-]?)?authorization[ \t]*[:=][ \t]*basic[ \t]+|"
    r"(?:[\"']?(?:proxy[_-]?(?:user(?:name)?|pass(?:word)?|auth)|passwd|api[_-]?token|"
    r"client[_-]?id|cookie|(?:x[_-])?auth[_-]token|base64|b64_json)[\"']?[ \t]*[:=][ \t]*))"
    r"(?:\"(?:\\[^\r\n]|[^\"\\\r\n])*\"?|'(?:\\[^\r\n]|[^'\\\r\n])*'?|[^\s&,;<>\"']+)"
)
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff\u2028\u2029]")
_CREDENTIAL_FIELDS = {
    "key", "keys", "apikey", "apikeys", "token", "apitoken", "accesstoken", "authtoken",
    "refreshtoken", "idtoken", "clientsecret", "secret", "secretkey", "accesskey",
    "authorization", "proxyauthorization", "password", "passwd", "proxyuser", "proxyusername",
    "proxypass", "proxypassword", "proxyauth", "xapikey", "xgoogapikey", "xauthtoken", "clientid", "cookie",
}
_URL_FIELDS = {"proxy", "proxyurl", "apibase", "apiurl", "baseurl", "endpoint", "url"}


def _strings(value: object) -> set[str]:
    values = value if isinstance(value, (tuple, list)) else (value,)
    result = {item.strip() for item in values if isinstance(item, str) and item.strip()}
    # Headers can supply a scheme; the isolated credential may appear in the prompt.
    result.update(
        item.split(None, 1)[1] for item in tuple(result)
        if re.match(r"(?i)^(?:bearer|basic)\s+\S", item)
    )
    return result


def _field(value: str) -> str:
    return value.lower().replace("_", "").replace("-", "")


def _url_secrets(value: str) -> set[str]:
    if not value:
        return set()
    # The proxy configuration also permits an authority without a scheme.
    url = value if "://" in value or value.startswith("//") else "//" + value
    try:
        parts = urlsplit(url)
        credentials = {parts.username, parts.password}
        credentials.update(
            item for key, item in parse_qsl(parts.query) if _field(key) in _CREDENTIAL_FIELDS
        )
        return {unquote(item) for item in credentials if item} | {item for item in credentials if item}
    except ValueError:
        return set()


def configured_secrets(config) -> set[str]:
    """Take known values from the already-loaded plugin configuration."""
    result = _url_secrets(config.proxy_url)
    for provider in config.providers:
        result.update(_strings(provider.api_keys))
        result.update(_url_secrets(provider.base_url))
    baidu = config.baidu
    result.update(_strings(baidu.api_key))
    result.update(_strings(baidu.secret_key))
    return result


def native_secrets(provider_config: object) -> set[str]:
    """Read only credential fields of the already-resolved AstrBot provider."""
    result: set[str] = set()
    if not isinstance(provider_config, Mapping):
        return result
    for config in (provider_config, provider_config.get("headers"), provider_config.get("custom_headers")):
        if not isinstance(config, Mapping):
            continue
        for raw_key, value in config.items():
            key = _field(raw_key) if isinstance(raw_key, str) else ""
            if key in _CREDENTIAL_FIELDS:
                result.update(_strings(value))
            elif key in _URL_FIELDS and isinstance(value, str):
                result.update(_url_secrets(value))
    return result


def _known_pattern(secrets: Iterable[str]):
    # Replace raw and common escaped forms of known values, even when pasted in
    # bare prose. A single substitution makes overlapping keys longest-first.
    variants = {
        form for secret in secrets if secret
        for form in (secret, quote(secret, safe=""), quote_plus(secret, safe=""),
                     json.dumps(secret, ensure_ascii=False)[1:-1])
    }
    return re.compile("|".join(map(re.escape, sorted(variants, key=len, reverse=True)))) if variants else None


def redact_known_secrets(value: str, secrets: Iterable[str]) -> str:
    pattern = _known_pattern(secrets)
    return pattern.sub(_MASK, value) if pattern is not None else value


def _snapshot_cleaner(secrets: Iterable[str]):
    known = _known_pattern(secrets)

    def clean(value: str, *, identifier: bool = False) -> str:
        text = _DATA.sub("<data>", value)
        text = _URL.sub("<url>", text)
        text = _AUTHORITY.sub("<url>", text)
        if known is not None:
            text = known.sub(_MASK, text)
        text = _EXTRA_AUTH.sub(_MASK, text)
        text = _OPAQUE.sub("<encoded-data>", redact(text))
        if not identifier:
            text = _BARE_ENCODED.sub("<encoded-data>", text)
        return _CONTROL.sub(" ", text.replace("\r\n", "\n"))

    return clean


def redact_snapshot_text(value: str, secrets: Iterable[str], *, identifier: bool = False) -> str:
    return _snapshot_cleaner(secrets)(value, identifier=identifier)


def format_snapshot(
    *, task_id: str, node: str, model: str, protocol: str, prompt: str,
    explicit_count: int, persona_groups: Iterable[tuple[str, int]],
    secrets: Iterable[str], scene_count: int = 0,
) -> str:
    clean = _snapshot_cleaner(secrets)

    def label(value: str, *, identifier: bool = False) -> str:
        return " ".join(clean(value, identifier=identifier).split()) or "-"

    references = [f"[用户图 {index}]" for index in range(1, explicit_count + 1)]
    for role, count in persona_groups:
        if count:
            name = label(role.removeprefix("local:")).replace("[", "［").replace("]", "］")
            for _ in range(count):
                references.append(f"[角色参考图 {len(references) + 1}: {name}]")
    if scene_count:
        references.append(f"[场景图 {len(references) + 1}]")
    return (
        f"出站 Prompt 快照 task={label(task_id, identifier=True)} node={label(node, identifier=True)} "
        f"model={label(model, identifier=True)} protocol={label(protocol, identifier=True)}\n"
        f"参考图: {' '.join(references) or '无'}\n"
        f"Prompt:\n{clean(prompt)}"
    )
