"""Scene optimizer protocol and per-attempt image parameters. Never mutate the user's request."""
from __future__ import annotations

import json
import re
from dataclasses import replace

from .errors import InvalidImageSize, ProviderTimeout
from .params import (
    API_TYPE_ORDER,
    PIXEL_SIZE,
    THINKING_VALUES,
    gemini_aspect_ratio,
    openai_image_size,
    resolve_thinking,
    thinking_carrier,
    xai_aspect_ratio,
)
from .prompt_rules import size_repair_messages
from .security import unique_object

_RATIOS = ("1:1", "3:4", "4:3", "9:16", "16:9", "2:3", "3:2")
_RATIO_KEYS = ("aspect_ratio", "aspectRatio", "aspect-ratio", "ratio")
_THINKING_KEYS = ("thinking", "complexity", "reasoning_effort", "reasoningEffort", "thinking_level", "thinkingLevel")
_LEVELS = {"none": "off", "minimal": "low", "xhigh": "max"}


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _first(extra, keys):
    return next((_text(extra.get(k)) for k in keys if _text(extra.get(k))), "")


def _level(value: str) -> str:
    value = _text(value).lower()
    value = _LEVELS.get(value, value)
    return value if value in THINKING_VALUES else ""


# A tool can paraphrase away a literal option. Recognize explicit values only, not
# hints such as “复杂画面”, a time of day, or a count of objects on a grid.
_CANVAS = re.compile(
    r"(?P<label>画幅|尺寸|宽高比|比例|分辨率|--(?:aspect[_-]?ratio|size|ratio))?"
    r"[ \t=:：]{0,8}(?<![0-9:.])(?:"
    r"(?P<pixels>[1-9][0-9]{2,4}\s*[x*×]\s*[1-9][0-9]{2,4})|"
    r"(?P<ratio>[1-9][0-9]?\s*[:：]\s*[1-9][0-9]?))(?![0-9:.])", re.IGNORECASE,
)
_EFFORT = re.compile(
    r"(?:思考强度|推理强度|--(?:thinking|reasoning_effort|complexity))"
    r"(?:设为|设置为|用)?[ \t=:：]{0,8}(最高|关闭|低|中|高|off|low|medium|high|max)(?![a-z])", re.IGNORECASE,
)
_CN_LEVELS = {"最高": "max", "关闭": "off", "低": "low", "中": "medium", "高": "high"}


def text_parameters(text: str) -> tuple[str, str, str]:
    """Freeze only scalar options, never the original chat message or attachment text."""
    size = ratio = thinking = ""
    for match in _CANVAS.finditer(text):
        if match['pixels']:
            size = re.sub(r"\s*[xX*×]\s*", "x", match['pixels'])
            break
        value = re.sub(r"\s*[:：]\s*", ":", match['ratio'])
        if match['label'] or value in _RATIOS:
            ratio = value
            break
    if choice := _EFFORT.search(text):
        thinking = _CN_LEVELS.get(choice[1], choice[1].lower())
    return size, ratio, thinking


def lock_text_parameters(task, cfg) -> None:
    """Capture literal choices before any scene rewriting and before matching a finished image."""
    original = task.runtime.pop('text_parameters', ('', '', ''))
    if not (cfg.smart_parameters or cfg.finished_library.enable):
        return
    inferred = text_parameters(task.request.prompt[:16000])
    size, ratio = original[:2] if any(original[:2]) else inferred[:2]
    thinking = original[2] or inferred[2]
    if size or ratio or thinking:
        task.runtime['new_image_required'] = True
        if cfg.smart_parameters:
            task.runtime['text_parameters'] = size, ratio, thinking


def _explicit(task):
    request = task.request
    extra = request.extra_params or {}
    size, ratio = _text(request.size), _text(request.aspect_ratio)
    size_source = "user" if size or ratio else ""
    if not size_source:
        size, ratio = _text(extra.get("size")), _first(extra, _RATIO_KEYS)
        if size or ratio or _first(extra, ("image_size", "imageSize", "resolution")):
            size_source = "extra"
    text_size, text_ratio, text_level = task.runtime.get('text_parameters', ('', '', ''))
    if not size_source and (text_size or text_ratio):
        size, ratio, size_source = text_size, text_ratio, 'user'
    thinking = _text(task.runtime.get("requested_thinking"))
    legacy = _first(extra, _THINKING_KEYS)
    if not thinking and not legacy:
        thinking = text_level
    return size, ratio, size_source, _level(thinking or legacy), "user" if thinking else "extra" if legacy else ""


def replay_parameters(task) -> dict:
    """Only replay validated explicit choices; never replay suggestions, retries or raw extras."""
    size, ratio, _, thinking, _ = _explicit(task)
    pixels = PIXEL_SIZE.fullmatch(size)
    if pixels:
        size = f"{pixels[1]}x{pixels[2]}"
    elif size.lower() == "auto":
        size = "auto"
    else:
        ratio, size = size or ratio, ""
    if size or not re.fullmatch(r"[1-9][0-9]?:[1-9][0-9]?", ratio):
        ratio = ""
    return {"size": size, "ratio": ratio, "thinking": thinking}


def optimizer_request(task, cfg, system: str) -> str:
    """Extend only the existing scene call. Only a closed vocabulary may leave this channel."""
    if not getattr(cfg, "smart_parameters", False):
        return system
    _, _, size_source, _, thinking_source = _explicit(task)
    rules = []
    if not size_source:
        rules.append("aspect_ratio：根据人数、横竖构图、镜头远近选 " + "/".join(_RATIOS) + "，程序按模型换算尺寸")
    if not thinking_source:
        rules.append("thinking：根据构图、文字、动作及多主体关系复杂度选 low/medium/high/max，简单场景优先 low")
    schema = "；".join(rules) or "已显式指定，填写空对象"
    return (system + '\n\n输出格式以此为准：只返回一个 JSON 对象，保留上文要求的全部 JSON 字段；'
            '上文若要求纯文本，改用 scene 字段存放最终提示词。追加顶层 "parameters" 对象，'
            f'只填写以下未指定项：{schema}。不写解释，不把参数写进画面，不修改用户已选项。')


def _unfence(reply: str) -> str:
    text = _text(reply)
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE).removesuffix("```").strip()
    return text


def optimizer_reply(task, cfg, reply: str) -> str:
    """Unwrap the extra field before the strict collage/attachment parsers see the reply."""
    if not getattr(cfg, "smart_parameters", False):
        return reply
    text = _unfence(reply)
    if not text.startswith(("{", "[")):
        # Old optimizers can still answer in prose. Never draw malformed JSON as a scene.
        return "" if '"parameters"' in text or '"scene"' in text else text
    data = json.loads(text, object_pairs_hook=unique_object)
    if not isinstance(data, dict) or not isinstance(data.get("scene"), str):
        return ""
    params = data.pop("parameters", {})
    if isinstance(params, dict):
        ratio = _text(params.get("aspect_ratio"))
        task.runtime["optimizer_parameters"] = {
            "aspect_ratio": ratio if ratio in _RATIOS else "",
            "thinking": _level(params.get("thinking")),
        }
    if task.request.references or task.runtime.get("companion_members"):
        return json.dumps(data, ensure_ascii=False)
    return data["scene"].strip()


_DASH_PIXELS = {
    "1:1": (1024, 1024), "3:4": (768, 1024), "4:3": (1024, 768),
    "9:16": (576, 1024), "16:9": (1024, 576), "2:3": (768, 1152), "3:2": (1152, 768),
}
_AUTO_CANVAS = {"openai_image", "dashscope_multimodal", "gemini_official", "xai_image"}
_TIERS = {"gemini_official": ("512", "1K", "2K", "4K"), "xai_image": ("1k", "1.5k", "2k")}
_SAFE_RATIO = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,6})?:[0-9]{1,6}(?:\.[0-9]{1,6})?")


def _dash_size(ratio, default):
    sep = "x" if "x" in default.lower() else "*"
    return sep.join(map(str, _DASH_PIXELS.get(ratio, ())))


def _safe_canvas(value: str) -> str:
    # No arbitrary default_size/extra strings, error bodies or model prose in a public decision.
    value = _text(value)
    if len(value) <= 64 and (value == "auto" or _SAFE_RATIO.fullmatch(value) or PIXEL_SIZE.fullmatch(value)):
        return value
    return ""


def _wire_canvas(request, provider):
    api = getattr(provider, "api_type", "")
    default = _text(getattr(provider, "default_size", ""))
    size = request.size or default
    ratio = request.aspect_ratio
    if api == "openai_image":
        return openai_image_size(request, provider), ""
    if api == "gemini_official":
        return "", gemini_aspect_ratio(size)
    if api == "xai_image":
        multipart = request.references and _text(request.extra_params.get("edit_mode")).lower() == "multipart"
        return (size if multipart else ""), (xai_aspect_ratio(ratio) or xai_aspect_ratio(request.size)
                                              or xai_aspect_ratio(default))
    if api == "dashscope_multimodal":
        return size, ""
    if api == "custom_endpoint":
        return size, ratio
    return "", ""


def _resolution(extra, api):
    if api == "gemini_official":
        value = _text(extra.get("image_size")).upper()
    elif api == "xai_image":
        value = _text(extra.get("resolution")).lower()
    else:
        return ""
    return value if value in _TIERS[api] else ""


def plan_parameters(task, provider, cfg, *, references=None):
    """Resolve each channel independently, against this model (also used by Dry-Run)."""
    api = getattr(provider, "api_type", "")
    model = getattr(provider, "model", "")
    default = _text(getattr(provider, "default_size", ""))
    smart = bool(getattr(cfg, "smart_parameters", False))
    suggestions = task.runtime.get("optimizer_parameters", {}) if smart and not task.runtime.get("optimizer_fallback") else {}
    size, ratio, source, thinking, thinking_source = _explicit(task)
    extra = dict(task.request.extra_params or {})
    notes = []
    if not smart and api == "openai_image" and source == "extra" and not size:
        # Before smart parameters the OpenAI adapter reserved all aspect aliases.
        # Never promote an ignored legacy flag on existing installations.
        ratio, source = "", ""
    if smart and not any(suggestions.values()) and (not source or not thinking_source):
        notes.append("未取得副脑参数建议，未指定项沿用节点设置")
    if api in _AUTO_CANVAS:
        for alias in _RATIO_KEYS:
            extra.pop(alias, None)
        if not source and suggestions.get("aspect_ratio") in _RATIOS:
            ratio, source = suggestions["aspect_ratio"], "optimizer"
        if api == "gemini_official":
            size = size or ratio
            if "imageSize" in extra:
                extra.setdefault("image_size", extra.pop("imageSize"))
        if api == "dashscope_multimodal":
            if size and task.kind == "playground" and (pixels := PIXEL_SIZE.fullmatch(size)):
                size = f"{pixels[1]}*{pixels[2]}"
            if ratio and not size:
                size = _dash_size(ratio, default)
                if not size:
                    notes.append("该比例无预设像素，沿用节点尺寸")
                    source = "default"
    elif api == "custom_endpoint":
        notes.append("自定义接口不推断画幅")
    else:
        source = "unsupported"
        notes.append("该接口无画幅字段")
    if not thinking_source:
        thinking = suggestions.get("thinking", "")
        thinking_source = "optimizer" if thinking else "default"
        thinking = thinking or _level(getattr(provider, "thinking", ""))
    carrier = thinking_carrier(api)
    if carrier:
        for alias in _THINKING_KEYS:
            extra.pop(alias, None)
        if thinking_source != "default":
            # Reserved by request_params; read only by the three dedicated carriers.
            extra["thinking"] = thinking
    decision = resolve_thinking(api, model, thinking)
    if not carrier or (thinking and not decision.applied) or (carrier and not resolve_thinking(api, model, "low").applied):
        notes.append("本模型不支持该思考设置，未发送")
        thinking_source = "unsupported"
    request = replace(task.request, size=size, aspect_ratio=ratio, extra_params=extra,
                      references=task.request.references if references is None else references)
    try:
        pixels, aspect = _wire_canvas(request, provider)
    except InvalidImageSize:
        # The adapter still raises inside the normal attempt boundary; diagnostics cannot skip it.
        pixels = aspect = ""
        notes.append(InvalidImageSize.notice)
    return request, {
        "smart": smart, "api_type": api if api in API_TYPE_ORDER else "",
        "size": _safe_canvas(pixels), "aspect_ratio": _safe_canvas(aspect), "size_source": source or "default",
        "resolution": _resolution(extra, api), "thinking": thinking if decision.applied else "",
        "thinking_source": thinking_source, "thinking_field": decision.carrier, "thinking_value": decision.value,
        "note": "；".join(notes),
    }


# Only output options with a dedicated adapter slot are repairable. In particular,
# an invalid input image (including the ambiguous invalid_image_size code) is not.
_SIZE_FIELDS = {"size", "aspect_ratio", "image_size", "resolution"}
_SIZE_ALIASES = {
    "aspectratio": "aspect_ratio", "aspect-ratio": "aspect_ratio", "imagesize": "image_size",
    "generationconfig.imageconfig.aspectratio": "aspect_ratio",
    "generationconfig.imageconfig.imagesize": "image_size",
    "imageconfig.aspectratio": "aspect_ratio", "imageconfig.imagesize": "image_size",
    "parameters.size": "size",
}
_SIZE_TERM = r"\bsize\b|aspect[ _-]?ratio|imageSize|尺寸|宽高比|画幅比例|分辨率"
_SIZE_MESSAGE = re.compile(
    r"(?:unsupported|invalid|not supported|不支持|无效)(?: value for| parameter|的)?[ '\"`:：]{0,8}"
    rf"(?P<after>{_SIZE_TERM})|(?P<before>{_SIZE_TERM})[ '\"`:=：]{{0,8}}"
    r"(?:[0-9]{1,6}\s*[:x×*]\s*[0-9]{1,6}[ '\"`]{0,4})?(?:is )?"
    r"(?:unsupported|invalid|not supported|must be|不支持|无效|不合法|必须)", re.IGNORECASE | re.ASCII,
)


def size_parameter(exc, verdict) -> str:
    """Extend the existing 400 classifier for vendor spellings; never echo remote keys."""
    if (exc.status != 400 or isinstance(exc, ProviderTimeout) or exc.source == "transport"
            or isinstance(exc.__cause__, (TimeoutError, OSError)) or verdict.kind in {"safety", "text_rejected"}):
        return ""
    # Changing the value cannot fix a missing/unknown field, even when a
    # structured error supplies param=size. Do not turn it into a paid retry.
    if _text(exc.code).lower() in {
        "unknown_parameter", "unsupported_parameter", "missing_required_parameter",
        "unrecognized_parameter", "unexpected_parameter", "missing_parameter",
    }:
        return ""
    if verdict.parameter:
        return verdict.parameter if verdict.parameter in _SIZE_FIELDS else ""
    if exc.param:
        return _SIZE_ALIASES.get(_text(exc.param).lower(), "")
    if verdict.convertible or re.search(r"参考图|输入图|附件|(?:input|reference|uploaded|source) image", verdict.detail, re.IGNORECASE):
        return ""
    match = _SIZE_MESSAGE.search(verdict.detail)
    if not match:
        return ""
    name = (match["before"] or match["after"]).lower()
    if name == "imagesize":
        return "image_size"
    return "size" if name in {"size", "尺寸", "分辨率"} else "aspect_ratio"


def _proportion(value: str) -> float:
    if _SAFE_RATIO.fullmatch(value):
        left, right = map(float, value.split(":"))
        return left / right if left and right else 1.0
    if pixels := PIXEL_SIZE.fullmatch(value):
        return int(pixels[1]) / int(pixels[2])
    return 1.0


def _equivalent(left: str, right: str) -> bool:
    if _SAFE_RATIO.fullmatch(left) and _SAFE_RATIO.fullmatch(right):
        return _proportion(left) == _proportion(right)
    return left.lower().replace("*", "x").replace("×", "x").replace(" ", "") == (
        right.lower().replace("*", "x").replace("×", "x").replace(" ", "")
    )


def _candidates(provider, parameter: str, rejected: str) -> list[str]:
    api = provider.api_type
    if parameter in ("image_size", "resolution"):
        values = _TIERS.get(api, ())
    elif api == "openai_image":
        model = provider.model.strip().lower()
        if model == "dall-e-2":
            values = ("1024x1024", "512x512", "256x256")
        else:
            edge = 1792 if model == "dall-e-3" else 1536
            values = ("1024x1024", f"{edge}x1024", f"1024x{edge}")
    elif api == "dashscope_multimodal":
        values = [_dash_size(ratio, provider.default_size) for ratio in _RATIOS]
    elif api == "xai_image" and parameter == "size" and PIXEL_SIZE.fullmatch(rejected):
        # Only the OpenAI-compatible multipart bridge sends pixel sizes on xAI.
        values = ("1024x1024", "1536x1024", "1024x1536")
    else:
        values = _RATIOS
    # Prefer the closest composition, never count syntactic variants as a repair.
    return sorted((v for v in values if not _equivalent(v, rejected)),
                  key=lambda v: abs(_proportion(v) - _proportion(rejected)))


def repair_state(provider, decision: dict, parameter: str, reason: str) -> dict | None:
    """Closed, bounded data shared by the advisor and the deterministic fallback."""
    api = provider.api_type
    if api not in _AUTO_CANVAS:
        return None
    if parameter == "size" and decision.get("size"):
        field, value = "size", decision["size"]
    elif parameter in ("image_size", "resolution") and api in _TIERS:
        field = "image_size" if api == "gemini_official" else "resolution"
        value = decision.get("resolution")
    elif parameter in ("size", "aspect_ratio", "image_size"):
        field = "aspect_ratio" if api in _TIERS else "size"
        value = decision.get(field)
    else:
        return None
    if not value:
        return None
    return {"api_type": api, "parameter": field, "rejected": value, "reason": reason,
            "candidates": _candidates(provider, field, value)}


def repair_messages(cfg, state: dict) -> tuple[str, str]:
    return size_repair_messages(cfg, state, '只从 candidates 选择最接近原构图的一个合法替代值，'
                                '不可返回 rejected。只返回 JSON 对象 {"size":"候选值"}，不要解释。')


def repair_plan(plan, provider, state: dict, reply: str):
    """Accept only allowlisted values. An explicit repeat is a stop, not another guess."""
    choice = ""
    text = _unfence(reply)
    if text and len(text) <= 512:
        try:
            data = json.loads(text, object_pairs_hook=unique_object)
        except (ValueError, RecursionError):
            data = None
        if isinstance(data, dict) and len(data) == 1:
            choice = _text(data.get("size", data.get(state["parameter"])))
    rejected = state["rejected"]
    if _equivalent(choice, rejected) or not state["candidates"]:
        return None
    selected = next((v for v in state["candidates"] if _equivalent(choice, v)), "")
    origin = "副脑" if selected else "本地候选"
    selected = selected or state["candidates"][0]
    field = state["parameter"]
    req = plan.request
    if field == "size":
        req = replace(req, size=selected)
    elif field == "aspect_ratio":
        req = replace(req, aspect_ratio=selected, size=selected if provider.api_type == "gemini_official" else req.size)
    else:
        req = replace(req, extra_params={**req.extra_params, field: selected})
    pixels, aspect = _wire_canvas(req, provider)
    resolution = _resolution(req.extra_params, provider.api_type)
    actual = {"size": pixels, "aspect_ratio": aspect}.get(field, resolution)
    if actual != selected or _equivalent(actual, rejected):
        return None
    note = f"{origin}修复 {field}：{rejected} → {selected}，仅重发一次"
    decision = dict(plan.parameter_decision, size=_safe_canvas(pixels), aspect_ratio=_safe_canvas(aspect),
                    resolution=resolution, size_source="recovery", note=note)
    return replace(plan, request=req, parameter_decision=decision)
