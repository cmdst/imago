from __future__ import annotations

import asyncio
import base64
import copy
import io
import json
import math
from collections.abc import Mapping
from time import monotonic
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote, urlsplit

from astrbot.api.web import json_response, request

from ..core.config import API_TYPES, load_config
from ..core.credential_binding import CredentialBindings, group_fingerprint, origin_of
from ..core.errors import DuplicateImage, SummaryError, safe_creation_error_message
from ..core.models import DEFAULT_FALLBACK_CAPTION_PROMPT
from ..core.prompt_snapshot import configured_secrets, redact_known_secrets
from ..core import params as core_params
from ..services.finished_library import FinishedLibrary, public_item
from . import reference_assets
from ..core.provider_defaults import PROVIDER_TYPE_DEFAULTS, provider_type_defaults
from ..core.security import redact
from ..services.persona_store import ALLOWED_MIME, PersonaReferenceError, reference_patch
from . import node_probe
from .playground import PLAYGROUND_MAX_BODY_BYTES, PlaygroundError, PlaygroundService, scene_preset_fields, scene_preset_id
from .reference_assets import AssetError, auto_tag, auto_tag_scene, scene_thumbnail, update_asset
from .reference_decision import decision_providers
from .web_settings import BAIDU_EXTENSION_SWITCHES, SettingsError, save_settings, settings_snapshot

# v1.4.3（R7-F1b）：保存响应要如实说明"归属没落盘"的恢复路径（不含任何 Key 信息）。
_BINDING_FAILURE_HINTS_DEFAULT = (
    "请到插件管理台重新保存该节点；若仍失败，检查 plugin_data/imago_fusion 是否可写。"
)
_BINDING_FAILURE_HINTS = {
    "credential_binding_unpersisted": (
        "多数是插件数据目录不可写（磁盘满、权限、只读挂载）；恢复后重新保存该节点即可。"
    ),
    "credential_binding_unreadable": (
        "插件读不出既有的绑定状态文件；请恢复 node_credentials.json 的备份，或人工核对后重新保存。"
    ),
    "credential_origin_changed": (
        "这次提交仍带着该节点在旧主机上用过的旧凭据；换主机必须填写新主机的 Key，或先勾选清空密钥。"
    ),
}


def _ok(message: str = "ok", **data):
    return json_response({"success": True, "ok": True, "message": message, **data})


def _snapshot_ok(snapshot: dict[str, Any], message: str = "ok", **receipt: Any):
    # AstrBot's Plugin Page Bridge unwraps response.data?.data ?? response.data.
    # Keep the legacy direct-call fields, but make the once-unwrapped snapshot
    # a complete business response, including any write receipt.
    payload = {**snapshot, **receipt, "success": True, "ok": True, "message": message}
    return json_response({**payload, "data": payload})


def _err(
    message: str,
    status: int = 400,
    *,
    code: str = "",
    field: str = "",
    index: int | None = None,
    **extra: Any,
):
    error: dict[str, Any] = {"code": code or "invalid_request", "message": message}
    if field:
        error["field"] = field
    if index is not None:
        error["index"] = index
    # 回滚结果等结构化诊断（FF-06）：不隐藏“磁盘/存储是否已回滚”，方便前端如实提示。
    error.update({key: value for key, value in extra.items() if value is not None})
    return json_response(
        {"success": False, "ok": False, "message": message, "error": error}, status_code=status
    )


# 单次上传 Persona 参考图的数量上限（每张仍有 max_upload_bytes 大小限制）。
MAX_UPLOAD_IMAGES = 20
#: Persona 标识长度上限（与 :meth:`PageAPI.detail` 同一口径）。
MAX_PERSONA_ID_CHARS = 256
MAX_PANEL_IMAGE_BYTES = 32 * 1024 * 1024
MAX_JSON_BODY_BYTES = 2 * 1024 * 1024
# 整批原图的 base64 上界，另留分图补位、文件名和 JSON 结构开销。
MAX_UPLOAD_BODY_BYTES = (MAX_PANEL_IMAGE_BYTES + 2) // 3 * 4 + 64 * 1024
MAX_PANEL_IMAGE_PIXELS = 32 * 1024 * 1024
THUMBNAIL_MAX_EDGE = 360
_TASK_LIST_MAX = 200
_IMAGE_FORMATS = {
    "PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp", "GIF": "image/gif",
    "BMP": "image/bmp", "AVIF": "image/avif",
}


class _PageInputError(ValueError):
    def __init__(self, message: str, status: int = 400, code: str = "invalid_request"):
        super().__init__(message)
        self.status = status
        self.code = code


def _input_error(error: _PageInputError):
    return _err(str(error), error.status, code=error.code)


def _json_number(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):  # 包括 NaN、Infinity 以及 1e999 等溢出值。
        raise ValueError("non-finite number")
    return number


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON field")
    return fields


def _check_json_text(value: Any) -> None:
    # json.loads 允许转义的孤立代理项，UTF-8 响应和配置文件却无法编码；写入前拒绝。
    if isinstance(value, str) and not value.isascii():
        value.encode("utf-8")
    elif isinstance(value, list):
        for item in value:
            _check_json_text(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_json_text(key)
            _check_json_text(item)


async def _json_object(*, max_bytes: int | None = None) -> dict[str, Any]:
    limit = MAX_JSON_BODY_BYTES if max_bytes is None else max_bytes
    length = request.headers.get("content-length")
    if length is not None:
        if not length.isascii() or not length.isdecimal():
            raise _PageInputError("请求体长度无效")
        digits = length.lstrip("0") or "0"
        if len(digits) > len(str(limit)) or int(digits) > limit:
            raise _PageInputError("请求体超过大小上限", 413, "body_too_large")
    # 官方 API 只提供完整 body；无长度或长度不可信时仍在解析 JSON 前检查实际字节数。
    try:
        raw = await request.body()
    except Exception as exc:
        if getattr(exc, "status_code", None) == 413:
            raise _PageInputError("请求体超过大小上限", 413, "body_too_large") from exc
        raise _PageInputError("无法读取请求体") from exc
    if len(raw) > limit:
        raise _PageInputError("请求体超过大小上限", 413, "body_too_large")
    try:
        body = json.loads(
            raw.decode("utf-8"), parse_constant=_json_number, parse_float=_json_number,
            object_pairs_hook=_unique_fields,
        )
        if b"\\u" in raw:
            _check_json_text(body)
    except (ValueError, RecursionError) as exc:
        raise _PageInputError("请求体不是有效 JSON") from exc
    if not isinstance(body, dict):
        raise _PageInputError("请求体必须是 JSON 对象")
    return body


def _visible_persona_id(value: Any) -> str:
    if not isinstance(value, str):
        raise _PageInputError("persona_id 无效")
    persona_id = value.strip()
    if (
        not persona_id or len(persona_id) > MAX_PERSONA_ID_CHARS
        or persona_id in {".", ".."} or persona_id.casefold().startswith("local:")
        or any(ord(char) < 32 or ord(char) == 127 for char in persona_id)
    ):
        raise _PageInputError("persona_id 无效")
    return persona_id


def _bare_image_name(value: Any) -> str:
    if (
        not isinstance(value, str) or not value or value in {".", ".."}
        or any(char in value for char in ("/", "\\", "\x00"))
    ):
        raise _PageInputError("图片名称无效")
    return value


def _image_mode(value: str) -> str:
    size = value.strip().lower()
    if size not in {"thumb", "full"}:
        raise _PageInputError("size 必须为 thumb 或 full")
    return size


def _image_payload(data: bytes, *, thumb: bool, formats=_IMAGE_FORMATS) -> tuple[bytes, str]:
    """只允许 Pillow 识别的栅格格式；从不按扩展名或解码失败回退原图。"""
    try:
        from PIL import Image
    except ImportError as exc:
        raise _PageInputError("当前运行环境无法验证图片", 503, "image_decoder_unavailable") from exc

    try:
        with Image.open(io.BytesIO(data), formats=list(formats)) as image:
            mime = formats[image.format]
            width, height = image.size
            if width <= 0 or height <= 0 or width * height > MAX_PANEL_IMAGE_PIXELS:
                raise _PageInputError("图片像素数超过上限", 413, "image_too_large")
            if not thumb:
                # 验证能实际解码第一帧，避免仅凭伪造格式头回显非图片；原图字节不改。
                image.load()
                return data, mime
            with image.convert("RGB") as preview, io.BytesIO() as buffer:
                preview.thumbnail((THUMBNAIL_MAX_EDGE, THUMBNAIL_MAX_EDGE), Image.Resampling.LANCZOS)
                preview.save(buffer, "JPEG", quality=80, optimize=True)
                return buffer.getvalue(), "image/jpeg"
    except _PageInputError:
        raise
    except Image.DecompressionBombError as exc:
        raise _PageInputError("图片像素数超过上限", 413, "image_too_large") from exc
    except (OSError, ValueError, SyntaxError, EOFError, KeyError) as exc:
        raise _PageInputError("图片格式不受支持或内容损坏", 415, "unsupported_image") from exc


def _image_response(data: bytes, mime: str):
    encoded = base64.b64encode(data).decode("ascii")
    return _ok(mime_type=mime, base64_data=encoded, data_url=f"data:{mime};base64,{encoded}")


_MISSING = object()

# 节点条目的已知键（schema 形状）。保存时按“缺席=保留 / 出现=按值写入”处理，
# 旧条目里不在表内的键原样保留，避免升级/降级时吞字段。
# v1.4.3：``custom_params`` 已从表里删除 —— 节点级自定义参数整体退役，Schema 删键、
# 适配器不再读取、界面不再提供控件；旧客户端若仍提交该键见 ``RETIRED_PROVIDER_FIELDS``。
PROVIDER_FIELDS = (
    "id",
    "api_type",
    "enabled",
    "base_url",
    "api_keys",
    "astrbot_provider_id",
    "model",
    "available_models",
    "reference_image_limit",
    "default_size",
    "timeout",
    "stream",
    "enable_proxy",
    "fallback_order",
    "thinking",
)

#: 已退役的节点级键：任何来源的写入都不再落盘（``extra`` 保留时显式剔除）。
RETIRED_PROVIDER_FIELDS = frozenset({"custom_params"})

#: 组配置里**已退役**的键：迁移器先搬走或写前阻断，这里再确保保存回路不会把它们
#: 重新写回（否则退休键会一直漂在配置里，宿主 schema 也会判 stale）。
RETIRED_GROUP_KEYS: dict[str, frozenset[str]] = {
    "reference_fallback_config": frozenset({
        "vision_timeout_seconds", "max_extra_attempts", "experimental_reference_config",
    }),
    "reference_compress_config": frozenset({"target_kb", "min_bytes", "max_pixels"}),
    "baidu_config": frozenset(),
}

#: 密钥字段在快照里的固定占位符：前端把它原样回传时按“保留已保存的值”处理。
#: 真实密钥永不出现在任何响应里（连长度也不暴露）。
MASKED_SECRET = "********"

# 组配置的展示/校验描述。字段表是 WebUI 与 Web API 的唯一形状源
# （``catalog.groups`` 由它生成），前端不复制任何字段名。
GROUP_DEFS: dict[str, dict[str, Any]] = {
    "reference_fallback_config": {
        "payload": "reference_fallback",
        "label": "参考图文字降级",
        "extra_control": "vision_provider_select",
        "description": (
            "仅当节点**明确**以安全/内容合规原因拒绝参考图时，在该节点内改用参考图的文字说明重试"
            "（每节点至多识图一次，最多 max_retries_per_node 次纯文字生成）；"
            "技术性图片无效、超时、鉴权、限流、5xx、参数错误与未知原因都不触发，也绝不重建被拒内容。"
            "默认关闭，关闭时不产生任何额外调用。"
        ),
        "fields": [
            {
                "key": "enable",
                "label": "参考图被明确安全拒绝时改走文字重绘",
                "control": "switch",
                "type": "bool",
                "default": False,
                "help": (
                    "只认结构化的安全/内容合规拒绝证据（HTTP 200 响应体内的业务拒绝也算）；"
                    "状态码单独不构成依据；超时、429、401/403、5xx 与纯文字拒绝都不触发。"
                ),
            },
            {
                "key": "max_retries_per_node",
                "label": "每个节点最多纯文字重试次数",
                "control": "number",
                "type": "int",
                "default": 1,
                "min": 0,
                "max": 3,
                "help": (
                    "语义是「该节点纯文字生成调用的总次数」（不是额外次数）："
                    "0 = 关闭；次数在发起前占用，失败也计一次；额度按节点计，不按模型刷新。"
                ),
            },
            {
                "key": "caption_max_chars",
                "label": "描述长度上限（字符）",
                "control": "number",
                "type": "int",
                "default": 200,
                "min": 80,
                "max": 400,
                "help": "与“外观摘要”的 400 字上限相互独立。",
            },
            {
                "key": "caption_prompt",
                "label": "降级专用的识图提示词",
                "control": "textarea",
                "type": "str",
                "default": "",
                "default_prompt": DEFAULT_FALLBACK_CAPTION_PROMPT,
                "help": (
                    "这条提示词只作用于本组：参考图被明确安全拒绝时的纯文字重绘。"
                    "留空 = 使用插件内置的专用默认识图提示词（不是副脑提示词）。"
                    "改它不会改变副脑（optimizer_config.optimizer_prompt）；人设图降级（B）"
                    "完全不读这条提示词、也不发起任何视觉调用。"
                ),
            },
            {
                "key": "timeout_seconds",
                "label": "整段降级时长（秒，0 = 继承节点）",
                "control": "number",
                "type": "int",
                "default": 0,
                "min": 0,
                "max": 3600,
                "help": "识别与纯文字重绘共用的总时长；0 = 使用该节点自己的超时。",
            },
            {
                "key": "notify_user",
                "label": "降级时在结果消息里告知用户",
                "control": "switch",
                "type": "bool",
                "default": True,
                "help": "默认告知，避免用户误以为参考图仍然生效。",
            },
        ],
    },
    # v1.4.1 参考图压缩组：只压缩「发往绘图节点的那一份副本」，
    # 本地 inputs/ 原素材与出图结果都不受影响；与百度增强/放大是两条独立链路。
    "reference_compress_config": {
        "payload": "reference_compress",
        "label": "参考图压缩",
        "description": (
            "发往绘图节点的参考图副本会先按最长边与目标体积压缩（显式参考图、引用消息、"
            "URL/base64/data 与 Persona 参考图一视同仁）。只改这一份副本：本地的 inputs/ 原素材、"
            "任务记录与出图结果都不受影响；与「增强」「放大」是两回事，那两个开关只处理成品图。"
            "关闭时零解码、零新增文件、零新增日志。体积一律用 MB 表示（1 MB = 1,048,576 字节），"
            "保存时按你输入的小数原样往返，不做两位小数截断。"
        ),
        "fields": [
            {
                "key": "enable",
                "label": "启用参考图压缩",
                "control": "switch",
                "type": "bool",
                "default": True,
                "help": (
                    "开启后每张参考图在上传前压缩一次；关闭时按原字节发送，"
                    "不产生任何压缩文件、不写诊断、不记日志。"
                ),
            },
            {
                "key": "max_edge",
                "label": "最长边上限（像素）",
                "control": "number",
                "type": "int",
                "default": 1536,
                "min": 0,
                "max": 4096,
                "help": "范围 0-4096。只缩小、不放大；0 = 完全不缩放（跳过尺寸档）。",
            },
            {
                "key": "jpeg_quality",
                "label": "JPEG 起始质量",
                "control": "number",
                "type": "int",
                "default": 85,
                "min": 40,
                "max": 95,
                "help": "范围 40-95。未达标时按 10 递减重试，最低不低于 40。",
            },
            {
                "key": "target_mb",
                "label": "目标体积（MB）",
                "control": "number",
                "type": "float",
                "default": 0.125,
                "min": 0.03125,
                "max": 2,
                "help": (
                    "范围 0.03125-2 MB（1 MB = 16,777,216/16 = 1,048,576 字节）。这是软目标，"
                    "不是硬限制：达不到就发最小候选并标注 target_unmet，不会为了达标把图压坏。"
                ),
            },
            {
                "key": "min_mb",
                "label": "压缩起点（MB）",
                "control": "number",
                "type": "float",
                "default": 0.03125,
                "min": 0,
                "max": 1,
                "help": "小于该体积的参考图原样发送（零解码）；0 = 所有参考图都参与压缩。",
            },
            {
                "key": "keep_alpha",
                "label": "保留透明通道（输出 PNG）",
                "control": "switch",
                "type": "bool",
                "default": False,
                "help": "关闭时按白底 JPEG 压缩（体积更小）；开启时保留 alpha 输出 PNG。",
            },
        ],
    },
    # v1.4.3 百度合组：一整对凭据 + 两个独立 Boolean 开关 + 共享超时/代理/容量。
    # 两组旧配置（enhance_config / upscale_config）由迁移器合并，本组不再读写旧键。
    "baidu_config": {
        "payload": "baidu",
        "label": "百度图像增强（共享凭据）",
        "description": (
            "清晰度增强（尺寸不变）与无损放大（长宽各 2×）共用同一对百度「图像增强与特效」凭据、"
            "同一个 Base64 容量、同一个超时与代理开关，但各自保留开关、默认双关。"
            "两把 Key 必须属于同一个应用；任一为空即视为未配置，插件不发起任何请求、也不产生费用。"
            "每张成品图按次计费，失败/跳过都保留上一级产物。"
        ),
        "fields": [
            {
                "key": "api_key",
                "label": "API Key",
                "control": "secret",
                "type": "str",
                "default": "",
                "secret": True,
                "help": (
                    "明文存插件配置（核心 schema 没有 password 类型），不要贴群、贴日志或截图。"
                    "留空 = 保留已保存的值；要删除请勾选下面的“清除”。"
                ),
            },
            {
                "key": "secret_key",
                "label": "Secret Key",
                "control": "secret",
                "type": "str",
                "default": "",
                "secret": True,
                "help": "与 API Key 成对使用，必须是同一个应用；任一为空即视为未配置。",
            },
            {
                "key": "enable_enhance",
                "label": "启用清晰度增强（输出尺寸不变）",
                "control": "switch",
                "type": "bool",
                "default": False,
                "help": "按次计费；控制台必须在同一应用里勾选「图像清晰度增强」，否则会以 error_code=6 降级。",
            },
            {
                "key": "enable_upscale",
                "label": "启用无损放大（长宽各 2×）",
                "control": "switch",
                "type": "bool",
                "default": False,
                "help": "按次计费；这是另一个控制台勾选项（「图像无损放大」），勾了增强不等于勾了放大。",
            },
            {
                "key": "timeout_seconds",
                "label": "单张超时（秒，两端点共用）",
                "control": "number",
                "type": "int",
                "default": 20,
                "min": 5,
                "max": 60,
                "help": "增强与放大各自按这个预算计算单张调用。",
            },
            {
                "key": "enable_proxy",
                "label": "两个端点都走插件出站代理",
                "control": "switch",
                "type": "bool",
                "default": False,
                "help": "与节点自己的代理开关相互独立。",
            },
            {
                "key": "max_image_mb",
                "label": "共享容量（MB，Base64）",
                "control": "number",
                "type": "int",
                "default": 10,
                "min": 1,
                "max": 10,
                "help": (
                    "范围 1-10 MB。增强端硬限 10 MB、放大端硬限 4 MB，分别取 min(共享, 上限)："
                    "共享 10 时实际是增强 10 / 放大 4。超限的图在本地跳过，不产生请求与费用。"
                ),
            },
        ],
    },
    "task_config": {
        "payload": "task",
        "label": "后台任务",
        "description": "后台任务诊断设置。",
        "fields": [
            {
                "key": "debug_mode",
                "label": "记录最终出站提示词",
                "control": "switch",
                "type": "bool",
                "default": False,
                "help": "开启后向服务端日志记录最终发给绘图节点的提示词，可能包含对话或人设信息。",
            },
        ],
    },
}


def _line_items(value) -> list[str]:
    values = value if isinstance(value, list) else str(value or "").splitlines()
    return [str(item).strip() for item in values if str(item).strip()]


def _safe_int(value, default: int, minimum: int | None = None) -> int:
    """配置值转整数并兜底：手工改坏（非数字/null）时回退默认，不抛 500。"""
    try:
        result = int(value or default)
    except (TypeError, ValueError):
        result = default
    if minimum is not None:
        result = max(minimum, result)
    return result


def _as_bool(value, default: bool) -> tuple[bool, bool]:
    """布尔化：返回 ``(值, 是否合法)``；``"false"``/``"0"`` 等字符串按假处理。"""
    if isinstance(value, bool):
        return value, True
    if value is None:
        return default, False
    if isinstance(value, (int, float)):
        return bool(value), True
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"true", "1", "yes", "on"}:
            return True, True
        if text in {"false", "0", "no", "off", ""}:
            return False, True
    return default, False


def _int_checked(value, minimum: int | None = None, maximum: int | None = None) -> tuple[int | None, bool]:
    if isinstance(value, bool):
        return None, False
    try:
        result = int(value)
    except (TypeError, ValueError):
        return None, False
    if minimum is not None:
        result = max(minimum, result)
    if maximum is not None:
        result = min(maximum, result)
    return result, True


def _text(value) -> str:
    return "" if value is None else str(value)


def _catalog() -> dict[str, Any]:
    """协议目录：七种稳定 ID + 中文显示名 + 默认地址 + 思考承载字段。

    这里**只**翻译显示名，``value`` 永远是存量配置里的英文协议值；默认地址是
    「新建节点或仍为空/未手改时」的回填来源，不是运行时兜底地址（运行时仍用配置里
    实际存的值）。节点级参数字段表已随 ``custom_params`` 一起退役。
    """
    thinking_values = list(core_params.THINKING_VALUES)
    catalog: dict[str, Any] = {
        "version": 2,
        "api_types": [],
        "thinking_values": thinking_values,
        "thinking_labels": dict(core_params.THINKING_LABELS),
        "groups": _groups_meta(),
    }
    for item in PROVIDER_TYPE_DEFAULTS:
        catalog["api_types"].append({
            "value": item.api_type,
            "label": item.label,
            "default_base_url": item.default_base_url,
            "requires_base_url": item.requires_base_url,
            "requires_api_keys": item.requires_api_keys,
            "requires_provider_id": item.requires_provider_id,
            "supports_model_probe": item.api_type in node_probe.SUPPORTED_TYPES,
            "thinking": core_params.thinking_carrier(item.api_type) or "none",
        })
    return catalog


def _api_type_entries() -> list[dict[str, Any]]:
    return [entry for entry in _catalog().get("api_types", []) if isinstance(entry, Mapping)]


def _api_type_set() -> set[str]:
    values = {str(entry.get("value", "")) for entry in _api_type_entries()}
    return {value for value in values if value} or set(API_TYPES)


def _api_type_meta(api_type: str) -> dict[str, Any]:
    """取某协议的目录项（未知类型给“无地址/无思考”的保守形状）。"""
    for entry in _api_type_entries():
        if str(entry.get("value", "")) == api_type:
            return dict(entry)
    fallback = provider_type_defaults(api_type)
    return {
        "value": api_type,
        "label": fallback.label if fallback else api_type,
        "default_base_url": fallback.default_base_url if fallback else "",
        "requires_base_url": fallback.requires_base_url if fallback else True,
        "requires_api_keys": fallback.requires_api_keys if fallback else True,
        "requires_provider_id": fallback.requires_provider_id if fallback else False,
        "thinking": "none",
    }


def _origin(url: str) -> tuple[str, str, int] | None:
    """把接口地址归约成 ``(scheme, host, port)``；无法解析返回 None。

    只用于「换主机是否要重新确认凭据」的比较：默认端口按 scheme 归一
    （https→443 / http→80），其余原样比较，路径不参与。
    """
    try:
        parsed = urlsplit(str(url or "").strip())
    except ValueError:
        return None
    if not parsed.scheme or not parsed.hostname:
        return None
    scheme = parsed.scheme.lower()
    port = parsed.port
    if port is None:
        port = {"https": 443, "http": 80}.get(scheme, 0)
    return (scheme, parsed.hostname.lower(), port)


def _groups_meta() -> list[dict[str, Any]]:
    groups = []
    for name, definition in GROUP_DEFS.items():
        meta = {
            "key": name,
            "payload": definition["payload"],
            "label": definition["label"],
            "description": definition["description"],
            "fields": [dict(field) for field in definition["fields"]],
        }
        if definition.get("depends_on"):
            meta["depends_on"] = dict(definition["depends_on"])
        # 非字段型附加控件（如参考图文字降级的识图 Provider 下拉）由描述表声明，
        # 前端按 extra_control 渲染 —— 避免前端硬编码组名。
        if definition.get("extra_control"):
            meta["extra_control"] = definition["extra_control"]
        groups.append(meta)
    return groups


def _group_by_payload(payload: str) -> tuple[str, dict[str, Any]] | tuple[None, None]:
    for name, definition in GROUP_DEFS.items():
        if definition["payload"] == payload:
            return name, definition
    return None, None


def _coerce_group_value(
    field: dict[str, Any],
    value,
    *,
    strict: bool,
    provider_ids: set[str] | None = None,
) -> tuple[Any, bool]:
    """按字段声明转换组值；strict=True 时非法值返回 ok=False（字段级拒绝）。

    ``provider_select`` 字段额外要求：空串允许；非空时必须是本次保存后
    「已启用且配置完整」的节点 id，否则字段级拒绝并保留原值。
    """
    kind = field.get("type", "str")
    if kind == "bool":
        converted, ok = _as_bool(value, bool(field.get("default", False)))
        return (converted, True) if ok or not strict else (None, False)
    if kind == "int":
        converted, ok = _int_checked(value, field.get("min"), field.get("max"))
        return (converted, True) if ok else (None, False)
    if kind == "float":
        try:
            converted = float(value)
        except (TypeError, ValueError):
            return (None, False) if strict else (field.get("default"), True)
        if field.get("min") is not None:
            converted = max(float(field["min"]), converted)
        if field.get("max") is not None:
            converted = min(float(field["max"]), converted)
        return converted, True
    # FF-R2-02：strict 模式下文本字段只接收真正的字符串；对象/数组/数字等
    # 一律字段级拒绝（保留旧值 + 由调用方给出该 key 的 warning），不做 repr 落盘。
    if strict and not isinstance(value, str):
        return None, False
    text = value if isinstance(value, str) else _text(value)
    limit = field.get("max_length")
    if limit:
        text = text[: int(limit)]
    options = field.get("options")
    if options and text not in options:
        return (None, False) if strict else (str(field.get("default", "")), True)
    if field.get("control") == "provider_select" and text and strict:
        if provider_ids is not None and text not in provider_ids:
            return None, False
    return text, True


def _group_values_from(raw: Mapping[str, Any] | None, definition: Mapping[str, Any]) -> dict[str, Any]:
    """把一组配置投影成前端形状。

    密钥字段**永不回显**：已保存则给固定占位符 :data:`MASKED_SECRET`，未保存给空串；
    同时给 ``*_configured`` 布尔值，让面板能显示“已配置/未配置”而不暴露长度。
    """
    stored = dict(raw or {})
    values: dict[str, Any] = {}
    for field in definition["fields"]:
        key = field["key"]
        if field.get("secret"):
            configured = bool(_text(stored.get(key, "")).strip())
            values[key] = MASKED_SECRET if configured else ""
            values[f"{key}_configured"] = configured
            continue
        value, ok = _coerce_group_value(field, stored.get(key, field["default"]), strict=False)
        values[key] = value if ok else field["default"]
    return values


def _group_warnings(
    name: str,
    definition: Mapping[str, Any],
    payload: Mapping[str, Any],
    *,
    provider_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    warnings = []
    for field in definition["fields"]:
        key = field["key"]
        if key not in payload:
            continue
        _value, ok = _coerce_group_value(field, payload[key], strict=True, provider_ids=provider_ids)
        if not ok:
            warnings.append(
                {
                    "code": "param_invalid_value",
                    "key": f"{name}.{key}",
                    "message": f"{definition['label']}的「{field['label']}」取值无效，已保留原值。",
                }
            )
    return warnings


def _provider_complete(item: Mapping[str, Any]) -> bool:
    """节点是否配置完整（与 ``core.config.load_config`` 的判据一致）。

    判据来自 :mod:`core.provider_defaults`：原生节点只需要 Provider ID；HTTP 协议
    需要地址与至少一把 Key。节点级参数已退役，不再参与完整性判断。
    """
    if not str(item.get("id", "")).strip():
        return False
    api_type = str(item.get("api_type", ""))
    meta = _api_type_meta(api_type)
    if meta.get("requires_provider_id"):
        return bool(str(item.get("astrbot_provider_id", "")).strip())
    needs_url = bool(meta.get("requires_base_url", True))
    needs_keys = bool(meta.get("requires_api_keys", True))
    has_url = bool(str(item.get("base_url", "")).strip())
    has_keys = bool(_line_items(item.get("api_keys", [])))
    return (has_url or not needs_url) and (has_keys or not needs_keys)


def _provider_enabled(item: Mapping[str, Any]) -> bool:
    value, ok = _as_bool(item.get("enabled", True), True)
    return value if ok else True


class PageAPI:
    def __init__(self, plugin, *, probe_session_factory=None, probe_resolver=None):
        self.plugin = plugin
        self._probe_session_factory = probe_session_factory
        self._probe_resolver = probe_resolver
        self._playground = PlaygroundService(plugin)
        self._routes = {
            "personas": ("GET", self.personas),
            "personas/create": ("POST", self.create_local_persona),
            "personas/delete": ("POST", self.delete_local_persona),
            "tasks": ("GET", self.tasks),
            "finished": ("GET", self.finished),
            "finished/thumbnail": ("GET", self.finished_thumbnail),
            "finished/add": ("POST", self.finished_add),
            "finished/update": ("POST", self.finished_update),
            "finished/auto-tag": ("POST", self.finished_tag),
            "finished/delete": ("POST", self.finished_delete),
            "models/test": ("POST", self.test_model),
            "prompts": ("GET", self.prompts),
            "tasks/detail": ("GET", self.task_detail),
            "task-image": ("GET", self.task_image),
            "providers/rename": ("POST", self.rename_provider),
            "detail": ("GET", self.detail),
            "upload": ("POST", self.upload),
            "delete": ("POST", self.delete),
            "preview": ("GET", self.preview),
            "rebuild": ("POST", self.rebuild),
            "summary": ("POST", self.set_summary),
            "references/update": ("POST", self.update_reference),
            "references/auto-tag": ("POST", self.auto_tag_references),
            "providers": ("GET", self.providers),
            "providers/primary": ("POST", self.set_primary_provider),
            "providers/save": ("POST", self.save_providers),
            "providers/test": ("POST", self.test_provider),
            "providers/toggle": ("POST", self.toggle_setting),
            "quotas": ("GET", self.quotas),
            "quotas/save": ("POST", self.save_quotas),
            "settings": ("GET", self.settings),
            "settings/save": ("POST", self.save_settings),
            "playground/preview-prompt": ("POST", self.preview_prompt),
            "playground/generate": ("POST", self.generate_playground),
            "playground/presets": ("GET", self.list_scene_presets),
            "playground/presets/thumbnail": ("GET", self.scene_preset_thumbnail),
            "playground/presets/auto-tag": ("POST", self.auto_tag_scene_preset),
            "playground/presets/save": ("POST", self.save_scene_preset),
            "playground/presets/delete": ("POST", self.delete_scene_preset),
        }

    def register(self, context) -> None:
        # 宿主按路径及有序方法列表覆盖注册；方法固定，路由增删仅改内部白名单。
        context.register_web_api(
            "/imago_fusion/<path:subpath>", self.dispatch,
            ["GET", "POST", "PUT", "PATCH", "DELETE"], "IMAGO·FUSION 插件管理台",
        )

    async def dispatch(self, subpath: str):
        route = self._routes.get(subpath)
        if route is None:
            return _err("接口不存在", 404, code="route_not_found")
        method, handler = route
        if request.method.upper() != method:
            response = _err("请求方法不支持", 405, code="method_not_allowed")
            response.headers["Allow"] = method
            return response
        return await handler()

    # ---------------------------------------------------------- 系统设置 / 创作测试台
    async def prompts(self):
        from ..core.prompt_rules import catalog
        return _ok(prompts=catalog())

    async def test_model(self):
        try:
            body = await _json_object(max_bytes=4096)
            from .model_probe import probe
            return _ok(**await probe(self.plugin.context, body))
        except _PageInputError as exc:
            return _input_error(exc)
        except ValueError:
            return _err('模型测试参数无效，请检查用途和模型选择')

    async def finished(self):
        try:
            rows = await asyncio.to_thread(FinishedLibrary(self.plugin.store).list)
            return _ok(items=[public_item(row) for row in rows])
        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
            return _err('无法读取成图素材库', 500, code='finished_read_failed')

    async def finished_thumbnail(self):
        if request.query.keys() != {'id'} or len(request.query.getlist('id')) != 1:
            return _err('请提供一个成图素材编号')
        try:
            library = FinishedLibrary(self.plugin.store)
            _, data = await asyncio.to_thread(library.snapshot, request.query.get('id'))
            response = _ok(data_url=await asyncio.to_thread(reference_assets.thumbnail_url, data))
            response.headers['Cache-Control'] = 'no-store'
            return response
        except (KeyError, FileNotFoundError):
            return _err('成图不存在或已变化', 404)
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            return _err('无法读取成图缩略图', 400)

    async def finished_add(self):
        return await self._edit_finished('add')

    async def finished_update(self):
        return await self._edit_finished('update')

    async def finished_delete(self):
        return await self._edit_finished('delete')

    async def finished_tag(self):
        return await self._edit_finished('tag')

    async def _edit_finished(self, operation):
        try:
            body = await _json_object(max_bytes=8192)
            library = FinishedLibrary(self.plugin.store)
            if operation == 'add':
                if body.keys() != {'task_id', 'filename'} or not isinstance(body['task_id'], str):
                    return _err('只接受任务编号和已交付图片名')
                filename = _bare_image_name(body['filename'])
                registry = await self.plugin._character_registry()
                item = await asyncio.to_thread(library.add, body['task_id'], filename, registry,
                                               configured_secrets(load_config(self.plugin.raw_config)))
            else:
                ident = library.validate_id(body.pop('id', None))
                if operation == 'update':
                    metadata = {k: v for k, v in body.items() if k != 'enabled'}
                    if metadata:
                        reference_assets._check_secrets(reference_patch(metadata), configured_secrets(load_config(self.plugin.raw_config)))
                    item = await asyncio.to_thread(library.update, ident, body)
                elif body:
                    return _err('只接受成图素材编号')
                elif operation == 'delete':
                    await asyncio.to_thread(library.delete, ident)
                    return _ok('已从素材库移除')
                else:
                    item = await reference_assets.auto_tag_finished(self.plugin, library, ident)
            return _ok(item=public_item(item))
        except _PageInputError as exc:
            return _input_error(exc)
        except AssetError as exc:
            return _err(exc.message, exc.status, code=exc.code)
        except (KeyError, FileNotFoundError):
            return _err('成图不存在或已变化', 404, code='finished_missing')
        except OverflowError:
            return _err('图片或素材库超过大小限制', 413)
        except (ValueError, TypeError):
            return _err('请检查成图、角色、标签及备注，不能包含凭据或链接')
        except Exception:  # noqa: BLE001 - host errors must not expose credentials in a Studio response.
            return _err('无法更新成图素材库', 500, code='finished_write_failed')

    async def settings(self):
        try:
            snapshot = settings_snapshot(self.plugin.raw_config, self._chat_providers())
            return _snapshot_ok(snapshot, decision_providers=decision_providers(self.plugin.context))
        except Exception:
            return _err("读取系统设置失败", 500, code="settings_read_failed")

    async def save_settings(self):
        try:
            body = await _json_object()
            choices = decision_providers(self.plugin.context)
            snapshot = save_settings(self.plugin.raw_config, body, self._chat_providers())
            return _snapshot_ok(snapshot, "系统设置已保存", decision_providers=choices)
        except _PageInputError as exc:
            return _input_error(exc)
        except SettingsError as exc:
            return _err(str(exc), exc.status, code=exc.code, field=exc.field, **exc.extra)
        except Exception:
            return _err("保存系统设置失败", 500, code="settings_save_failed")

    async def _run_playground(self, operation):
        try:
            body = await _json_object(max_bytes=PLAYGROUND_MAX_BODY_BYTES)
            return json_response(await operation(body))
        except _PageInputError as exc:
            return _input_error(exc)
        except PlaygroundError as exc:
            return _err(exc.message, exc.status, code=exc.code, task_id=exc.task_id or None)
        except Exception:
            return _err("创作测试台执行失败", 500, code="playground_failed")

    async def preview_prompt(self):
        return await self._run_playground(self._playground.preview_prompt)

    async def generate_playground(self):
        return await self._run_playground(self._playground.generate)

    async def list_scene_presets(self):
        try:
            return _ok(presets=await asyncio.to_thread(self.plugin.store.list_scene_presets))
        except Exception:
            return _err("无法读取场景预设", 500, code="preset_read_failed")

    async def scene_preset_thumbnail(self):
        try:
            if request.query.keys() != {"id"} or len(request.query.getlist("id")) != 1:
                raise PlaygroundError("仅允许提供一个场景预设 ID")
            preset_id = scene_preset_id(request.query.get("id"))
            _, url, _ = await asyncio.to_thread(scene_thumbnail, self.plugin.store, preset_id)
            response = _ok(data_url=url)
            response.headers["Cache-Control"] = "no-store"
            return response
        except (PlaygroundError, AssetError) as exc:
            return _err(exc.message, exc.status, code=exc.code)
        except Exception:
            return _err("无法读取场景图缩略图", 500, code="preset_read_failed")

    async def auto_tag_scene_preset(self):
        try:
            body = await _json_object(max_bytes=4096)
            if body.keys() != {"id"}:
                raise PlaygroundError("仅允许提供场景预设 ID")
            preset = await auto_tag_scene(self.plugin, scene_preset_id(body["id"]))
            return _ok("场景图已标注", preset=preset)
        except _PageInputError as exc:
            return _input_error(exc)
        except (PlaygroundError, AssetError) as exc:
            return _err(exc.message, exc.status, code=exc.code)
        except Exception:
            return _err("无法保存场景图标注", 500, code="preset_write_failed")

    async def save_scene_preset(self):
        try:
            body = await _json_object(max_bytes=PLAYGROUND_MAX_BODY_BYTES)
            cfg = load_config(self.plugin.raw_config)
            preset_id, fields = await asyncio.to_thread(
                scene_preset_fields, body, max_companions=cfg.max_companions,
                max_image_bytes=min(cfg.max_upload_bytes, self._panel_image_max_bytes()),
            )
            # Reject known pasted credentials rather than silently changing a saved user prompt.
            secrets = await self._playground._secrets(cfg)
            for value in (fields["name"], fields["prompt"], fields["main_persona_id"], *fields["companion_ids"],
                          *fields.get("tags", []), fields.get("note", "")):
                if redact_known_secrets(value, secrets) != value or redact(value) != value:
                    raise PlaygroundError("场景包含凭据或图片数据，请删除后再保存", 400, "preset_contains_credentials")
            preset = await asyncio.to_thread(self.plugin.store.save_scene_preset, preset_id, fields)
            return _ok("场景预设已保存", preset=preset)
        except _PageInputError as exc:
            return _input_error(exc)
        except PlaygroundError as exc:
            return _err(exc.message, exc.status, code=exc.code)
        except KeyError:
            return _err("场景预设不存在", 404, code="preset_not_found")
        except OverflowError:
            return _err("预设库已满（最多 100 条）", 409, code="preset_limit")
        except ValueError:
            return _err("请检查场景图是否已变更，并确保有提示词或图片", 400, code="invalid_preset")
        except Exception:
            return _err("无法保存场景预设", 500, code="preset_write_failed")

    async def delete_scene_preset(self):
        try:
            body = await _json_object(max_bytes=4096)
            if body.keys() != {"id"}:
                raise PlaygroundError("仅允许提供场景预设 ID")
            await asyncio.to_thread(self.plugin.store.delete_scene_preset, scene_preset_id(body["id"]))
            return _ok("场景预设已删除")
        except _PageInputError as exc:
            return _input_error(exc)
        except PlaygroundError as exc:
            return _err(exc.message, exc.status, code=exc.code)
        except KeyError:
            return _err("场景预设不存在", 404, code="preset_not_found")
        except Exception:
            return _err("无法删除场景预设", 500, code="preset_write_failed")

    # ------------------------------------------------------------------ 人设
    async def _host_persona_ids(self) -> set[str]:
        return set(await self.plugin.list_persona_ids())

    async def _host_persona(self, persona_id: str) -> tuple[bool, bool, str]:
        # 与命令使用同一份 personas_v3 名单，空 prompt 仍保留宿主身份。
        host_ids = await self._host_persona_ids()
        if persona_id in host_ids:
            return True, True, await self.plugin.get_persona_prompt(persona_id)
        return False, persona_id.casefold() in {value.casefold() for value in host_ids}, ""

    async def _character(self, value: Any) -> tuple[str, str, str, str]:
        persona_id = _visible_persona_id(value)
        host_exists, reserved, prompt = await self._host_persona(persona_id)
        if host_exists:
            return persona_id, persona_id, "persona", prompt
        # 与照片命令保留相同命名空间，但绝不把异大小写的请求重定向到宿主图库。
        if not reserved and persona_id in self.plugin.store.list_local_names():
            return persona_id, self.plugin.store.local_persona_id(persona_id), "local", ""
        raise _PageInputError("Persona 不存在", 404, "persona_not_found")

    async def personas(self):
        try:
            host_ids = await self._host_persona_ids()
            local_ids = set(self.plugin.store.list_local_names())
            reserved = {value.casefold() for value in host_ids}
            sources = {}
            for value in sorted(host_ids | local_ids):
                try:
                    if _visible_persona_id(value) != value:
                        continue
                except _PageInputError:
                    continue
                if value in host_ids:
                    sources[value] = "persona"
                elif value.casefold() not in reserved:
                    sources[value] = "local"
            return _ok(personas=[{"id": value} for value in sources], sources=sources)
        except Exception:
            return _err("无法读取 Persona 列表", 500)

    async def create_local_persona(self):
        try:
            body = await _json_object()
            name = _visible_persona_id(body.get("name"))
            _host_exists, reserved, _prompt = await self._host_persona(name)
            if reserved:
                return _err("该角色属于 AstrBot，不能新建同名本地角色", 409, code="host_persona")
            return _ok("本地角色已创建", **self.plugin.store.create_local_persona(name))
        except _PageInputError as exc:
            return _input_error(exc)
        except ValueError as exc:
            return _err(str(exc))
        except Exception:
            return _err("无法新增本地角色", 500)

    async def delete_local_persona(self):
        try:
            body = await _json_object()
            persona_id, _storage_id, source, _prompt = await self._character(body.get("persona_id"))
            if source == "persona":
                return _err("该角色属于 AstrBot，不能在这里删除", 409, code="host_persona")
            self.plugin.store.delete_local_persona(persona_id)
            return _ok("本地角色已删除", persona_id=persona_id)
        except _PageInputError as exc:
            return _input_error(exc)
        except FileNotFoundError:
            return _err("本地没有这个角色", 404)
        except ValueError as exc:
            return _err(str(exc))
        except Exception:
            return _err("无法删除本地角色", 500)

    async def detail(self):
        try:
            persona_id, storage_id, source, prompt = await self._character(request.query.get("persona_id"))
            item = self.plugin.store.get_summary(storage_id, prompt)
            capacity = getattr(self.plugin, "_companion_capacity", None)
            limit = capacity(load_config(self.plugin.raw_config))[1] if callable(capacity) else 0
            return _ok(
                persona_id=persona_id,
                source=source,
                prompt=prompt,
                summary=(item or {}).get("summary", ""),
                summary_manual=bool((item or {}).get("manual", False)),
                references=self.plugin.store.list_references(storage_id),
                primary_reference_limit=limit,
            )
        except _PageInputError as exc:
            return _input_error(exc)
        except Exception:
            return _err("无法读取 Persona 素材", 500)

    def _panel_image_max_bytes(self) -> int:
        return min(self.plugin.store.max_upload_bytes, MAX_PANEL_IMAGE_BYTES)

    async def upload(self):
        try:
            body = await _json_object(max_bytes=MAX_UPLOAD_BODY_BYTES)
            _persona_id, storage_id, _source, _prompt = await self._character(body.get("persona_id"))
            images = body.get("images", [])
            if not isinstance(images, list) or not images:
                return _err("请选择至少一张图片")
            if len(images) > MAX_UPLOAD_IMAGES:
                return _err(f"单次最多上传 {MAX_UPLOAD_IMAGES} 张图片")
            max_bytes = self._panel_image_max_bytes()
            # 先验证整批类型和大小，避免第二张无效时已经写入第一张。
            panel_formats = {key: mime for key, mime in _IMAGE_FORMATS.items() if mime in ALLOWED_MIME}
            validated = []
            total_bytes = 0
            for image in images:
                if not isinstance(image, Mapping) or not isinstance(image.get("data"), str):
                    return _err("上传数据或图片格式无效")
                if len(image["data"]) > (max_bytes + 2) // 3 * 4:
                    return _err("图片文件超过大小上限", 413, code="image_too_large")
                data = base64.b64decode(image["data"], validate=True)
                total_bytes += len(data)
                if len(data) > max_bytes or total_bytes > MAX_PANEL_IMAGE_BYTES:
                    return _err("图片文件超过大小上限", 413, code="image_too_large")
                _, mime = await asyncio.to_thread(_image_payload, data, thumb=False, formats=panel_formats)
                if mime != image.get("mime_type"):
                    return _err("声明的图片格式与内容不符", 415, code="unsupported_image")
                validated.append((data, mime))
            added = [self.plugin.store.add_reference(storage_id, data, mime) for data, mime in validated]
            return _ok("上传成功", references=added)
        except _PageInputError as exc:
            return _input_error(exc)
        except DuplicateImage as exc:
            return _err(str(exc), 409)
        except ValueError:
            return _err("上传数据或图片格式无效")
        except Exception:
            return _err("上传失败", 500)

    async def delete(self):
        try:
            body = await _json_object()
            _persona_id, storage_id, _source, _prompt = await self._character(body.get("persona_id"))
            filename = _bare_image_name(body.get("filename"))
            self.plugin.store.delete_reference(storage_id, filename)
            return _ok("已删除")
        except _PageInputError as exc:
            return _input_error(exc)
        except (ValueError, FileNotFoundError, NotADirectoryError):
            return _err("文件不存在或请求不安全", 404)
        except Exception:
            return _err("删除失败", 500)

    async def update_reference(self):
        try:
            body = await _json_object()
            filename = _bare_image_name(body.pop("filename", None))
            persona_id = body.pop("persona_id", None)
            try:
                patch = reference_patch(body)
            except ValueError as exc:
                return _err(str(exc), code="invalid_reference_metadata")
            _, storage_id, _, _ = await self._character(persona_id)
            result = await update_asset(self.plugin, storage_id, filename, patch)
            return _ok(**result)
        except _PageInputError as exc:
            return _input_error(exc)
        except AssetError as exc:
            return _err(exc.message, exc.status, code=exc.code)
        except Exception:
            return _err("更新参考图失败", 500, code="reference_update_failed")

    async def auto_tag_references(self):
        try:
            body = await _json_object()
            if body.keys() - {"persona_id", "filename"}:
                return _err("自动标注仅接受角色和可选图片名称")
            # 只有省略 filename 才表示批量；空字符串或 null 不能意外触发批量调用。
            filename = _bare_image_name(body["filename"]) if "filename" in body else None
            _, storage_id, _, _ = await self._character(body.get("persona_id"))
            result = await auto_tag(self.plugin, storage_id, filename)
            return _ok(**result)
        except _PageInputError as exc:
            return _input_error(exc)
        except AssetError as exc:
            return _err(exc.message, exc.status, code=exc.code)
        except Exception:
            return _err("自动标注参考图失败", 500, code="reference_auto_tag_failed")

    async def preview(self):
        try:
            _persona_id, storage_id, _source, _prompt = await self._character(request.query.get("persona_id"))
            filename = _bare_image_name(request.query.get("filename"))
            mode = _image_mode(request.query.get("size", "thumb"))
            data = await asyncio.to_thread(
                self.plugin.store.read_reference, storage_id, filename, max_bytes=self._panel_image_max_bytes()
            )
            return _image_response(*(await asyncio.to_thread(_image_payload, data, thumb=mode == "thumb")))
        except _PageInputError as exc:
            return _input_error(exc)
        except OverflowError:
            return _err("图片文件超过大小上限", 413, code="image_too_large")
        except (ValueError, FileNotFoundError, PersonaReferenceError):
            return _err("图片不存在", 404)
        except Exception:
            return _err("无法读取图片", 500)

    async def rebuild(self):
        try:
            body = await _json_object()
            _persona_id, storage_id, _source, _prompt = await self._character(body.get("persona_id"))
            reference_names = body.get("reference_names", [])
            if not isinstance(reference_names, list):
                return _err("参考图选择格式无效")
            names = [_bare_image_name(name) for name in reference_names]
            for name in names:
                self.plugin.store.reference_path(storage_id, name)
            summary = await self.plugin.rebuild_summary(storage_id, reference_names=names)
            return _ok("已重建", summary=summary)
        except _PageInputError as exc:
            return _input_error(exc)
        except FileNotFoundError:
            return _err("参考图不属于当前角色或已不存在", 404)
        except SummaryError as exc:
            return _err(safe_creation_error_message(exc))
        except Exception:
            return _err("无法重建外观摘要；请确认 Persona Prompt 和副脑 Provider 已配置", 500)

    async def set_summary(self):
        try:
            body = await _json_object()
            _persona_id, storage_id, _source, prompt = await self._character(body.get("persona_id"))
            summary = body.get("summary")
            if not isinstance(summary, str) or not summary.strip():
                return _err("外观摘要不能为空")
            item = self.plugin.store.set_summary(storage_id, prompt, summary, manual=True)
            return _ok("手工外观摘要已保存", summary=item["summary"])
        except _PageInputError as exc:
            return _input_error(exc)
        except ValueError as exc:
            return _err(str(exc))
        except Exception:
            return _err("无法保存外观摘要", 500)

    # ------------------------------------------------------------------ 近期任务
    async def tasks(self):
        try:
            try:
                limit = int(request.query.get("limit", "30"))
            except ValueError:
                limit = 30
            # Snapshot *before* disk I/O. If a job finishes while scanning, it stays
            # live for this response and the next live-only poll requests the handoff.
            from ..core.task_progress import live_task
            active = getattr(getattr(self.plugin, "scheduler", None), "tasks", {})
            live = {key: live_task(task) for key, (task, _) in reversed(active.items())}
            rows = list(live.values())
            if request.query.get("live") != "1":
                limit = max(1, min(_TASK_LIST_MAX, limit))
                archived = await asyncio.to_thread(self.plugin.store.list_tasks, limit)
                rows.extend(item for item in archived if item["task_id"] not in live)
                rows = rows[:max(limit, len(live))]
            return _ok(tasks=rows, active_count=len(live))
        except Exception:
            return _err("无法读取任务列表", 500)

    async def task_detail(self):
        try:
            from ..core.task_progress import live_task
            task_id = request.query.get("task_id", "")
            active = getattr(getattr(self.plugin, "scheduler", None), "tasks", {})
            if task_id in active:
                return _ok(task=live_task(active[task_id][0], detail=True))
            kwargs = {}
            if hasattr(self.plugin, '_character_registry'):
                try:
                    kwargs['registry'] = await self.plugin._character_registry()
                except Exception:  # noqa: BLE001 - host roster errors cannot hide historical diagnostics.
                    kwargs['registry'] = None
            detail = await asyncio.to_thread(self.plugin.store.task_detail, task_id, **kwargs)
            return _ok(task=detail)
        except (ValueError, FileNotFoundError, NotADirectoryError, RecursionError):
            return _err("任务详情不存在", 404, code="task_not_found")
        except Exception:
            return _err("无法读取任务详情", 500, code="task_read_failed")

    async def task_image(self):
        try:
            task_id = request.query.get("task_id", "").strip()
            filename = _bare_image_name(request.query.get("name"))
            mode = _image_mode(request.query.get("size", "thumb"))
            data = await asyncio.to_thread(
                self.plugin.store.read_task_output, task_id, filename, max_bytes=self._panel_image_max_bytes()
            )
            return _image_response(*(await asyncio.to_thread(_image_payload, data, thumb=mode == "thumb")))
        except _PageInputError as exc:
            return _input_error(exc)
        except OverflowError:
            return _err("图片文件超过大小上限", 413, code="image_too_large")
        except (ValueError, FileNotFoundError):
            return _err("任务图片不存在", 404)
        except Exception:
            return _err("无法读取任务图片", 500)

    # ------------------------------------------------------------------ 节点
    def _chat_providers(self) -> list[dict[str, str]]:
        items = []
        for provider in self.plugin.context.get_all_providers():
            try:
                meta = provider.meta()
                items.append({"id": str(meta.id), "model": str(meta.model or ""), "type": str(meta.type)})
            except Exception:
                continue
        return items

    def _primary_node_id(self, reference: str, rows) -> str:
        """Keep a disabled template identifiable without treating it as routable."""
        if not reference:
            return ""
        prefix, separator, model = reference.partition("/")
        if separator and model.strip() and _as_bool(self.plugin.raw_config.get("template_override", False), False)[0]:
            prefix = prefix.strip()
            matches = [row for row in rows if isinstance(row, Mapping) and _text(row.get("id", "")).strip() == prefix]
            if len(matches) == 1 and _text(matches[0].get("api_type", "")).strip() != "astrbot_native":
                if _provider_enabled(matches[0]) and _provider_complete(matches[0]):
                    return prefix
                if not any(isinstance(row, Mapping) and _text(row.get("id", "")).strip() == reference for row in rows):
                    return prefix
        return reference

    def _snapshot(self) -> dict[str, Any]:
        raw_items = self.plugin.raw_config.get("providers", []) or []
        configured: list[dict[str, Any]] = []
        seen: set[str] = set()
        for index, item in enumerate(raw_items):
            if not isinstance(item, Mapping):
                continue
            provider_id = str(item.get("id", "")).strip()
            if not provider_id:
                provider_id = f"未命名节点 {index + 1}"
            api_type = str(item.get("api_type", ""))
            meta = _api_type_meta(api_type)
            keys = _line_items(item.get("api_keys", []))
            enabled = _provider_enabled(item)
            configured.append(
                {
                    "id": provider_id,
                    "api_type": api_type,
                    "enabled": enabled,
                    "thinking": str(item.get("thinking", "") or ""),
                    # v1.4.3：节点级参数整体退役 —— 快照里没有 custom_params/params/
                    # param_errors/param_mode/capabilities；只保留“这个协议叫什么、
                    # 默认地址是什么、思考走哪个字段”这类只读元信息。
                    "label": str(meta.get("label", api_type)),
                    "default_base_url": str(meta.get("default_base_url", "")),
                    "requires_base_url": bool(meta.get("requires_base_url", True)),
                    "requires_api_keys": bool(meta.get("requires_api_keys", True)),
                    "requires_provider_id": bool(meta.get("requires_provider_id", False)),
                    "thinking_carrier": str(meta.get("thinking", "none")),
                    "model": str(item.get("model", "")),
                    "reference_image_limit": _safe_int(item.get("reference_image_limit"), 0, 0),
                    "available_models": [str(value) for value in (item.get("available_models", []) or [])],
                    "base_url": str(item.get("base_url", "")),
                    "api_keys_configured": bool(keys),
                    "default_size": str(item.get("default_size", "1024x1024")),
                    "timeout": _safe_int(item.get("timeout"), 180, 10),
                    "astrbot_provider_id": str(item.get("astrbot_provider_id", "")).strip(),
                    # FF-05：旧配置里可能是字符串 "false"/"0"；不能用 bool(raw)（非空字符串恒为 True）。
                    "stream": _as_bool(item.get("stream", False), False)[0],
                    "enable_proxy": _as_bool(item.get("enable_proxy", False), False)[0],
                    "fallback_order": _safe_int(item.get("fallback_order"), 0),
                    "complete": _provider_complete(item),
                    "primary": False,
                    "primary_disabled": False,
                }
            )
            seen.add(provider_id)

        stored_primary = str(self.plugin.store.get_primary_provider_id() or "").strip()
        candidates = sorted(
            enumerate(configured),
            key=lambda pair: (_safe_int(pair[1].get("fallback_order"), 0), pair[0]),
        )
        usable = [entry for _index, entry in candidates if entry["enabled"] and entry["complete"]]
        usable_ids = {entry["id"] for entry in usable}
        # 冻结语义（captain 纠偏）：存储主节点仍然有效时优先；只有失效才按回退顺序补位。
        stored_node = self._primary_node_id(stored_primary, raw_items)
        if stored_node and stored_node in usable_ids:
            effective = stored_node
        else:
            effective = usable[0]["id"] if usable else ""
        for entry in configured:
            entry["primary"] = entry["id"] == effective
            entry["primary_disabled"] = bool(stored_node and entry["id"] == stored_node and stored_node != effective)

        chat_providers = self._chat_providers()
        optimizer = self.plugin.raw_config.get("optimizer_config", {}) or {}
        vision_provider_id = str(optimizer.get("vision_provider_id", "")).strip()
        chat_ids = {item["id"] for item in chat_providers}
        # v1.4.1：组快照由 GROUP_DEFS 驱动（组名 = payload 键）。新增组时这里不需要再改：
        # 描述表加一项就同时得到 catalog、快照与保存回路。
        group_snapshots: dict[str, dict[str, Any]] = {
            definition["payload"]: _group_values_from(self.plugin.raw_config.get(name), definition)
            for name, definition in GROUP_DEFS.items()
        }
        fallback = group_snapshots["reference_fallback"]
        fallback["vision_provider_id"] = vision_provider_id
        fallback["vision_provider_ready"] = bool(vision_provider_id and vision_provider_id in chat_ids)
        # 百度合组：快照只给**派生提示**（有效容量、凭据是否成对），不回显任何密钥。
        # 派生值不参与保存回路（前端只回传字段表里声明的键）。
        baidu_raw = dict(self.plugin.raw_config.get("baidu_config") or {})
        shared_mb = min(10, _safe_int(baidu_raw.get("max_image_mb"), 10, 1))
        baidu = group_snapshots["baidu"]
        baidu["configured"] = bool(
            _text(baidu_raw.get("api_key", "")).strip() and _text(baidu_raw.get("secret_key", "")).strip()
        )
        baidu["shared_image_mb"] = shared_mb
        baidu["enhance_image_mb"] = min(shared_mb, 10)
        baidu["upscale_image_mb"] = min(shared_mb, 4)
        return {
            "providers": configured,
            "catalog": _catalog(),
            **group_snapshots,
            "primary_provider_id": effective,
            "stored_primary_provider_id": stored_primary,
            "stored_primary_node_id": stored_node,
            "chat_providers": chat_providers,
            "optimizer_provider_id": str(optimizer.get("optimizer_provider_id", "")),
            "vision_provider_id": vision_provider_id,
        }

    async def providers(self):
        try:
            snapshot = self._snapshot()
        except Exception:
            return _err("读取节点配置失败，请重试。", 500, code="provider_snapshot_failed")
        return _snapshot_ok(snapshot)

    @staticmethod
    def _stored_node(rows, node_id: str):
        matches = [
            (index, row) for index, row in enumerate(rows) if isinstance(row, Mapping)
            and isinstance(row.get("id"), str) and row["id"].strip() == node_id
        ] if isinstance(rows, list) else []
        if len(matches) > 1:
            raise _PageInputError("节点 ID 重复，无法确认身份。", 409, "duplicate_id")
        if not matches:
            raise _PageInputError("没有找到已保存的节点。", 404, "node_not_found")
        return matches[0]

    @staticmethod
    def _request_node_id(value: Any) -> str:
        if not isinstance(value, str):
            raise _PageInputError("节点 ID 无效。", code="invalid_id")
        value = value.strip()
        if not value or len(value) > 128 or not value.isprintable():
            raise _PageInputError("节点 ID 无效。", code="invalid_id")
        return value

    def _probe_keys(self, body, api_type: str, base_url: str) -> tuple[list[str], set[str]]:
        raw_keys = body.get("api_keys", [])
        if not isinstance(raw_keys, list) or len(raw_keys) > 32 or not all(isinstance(k, str) for k in raw_keys):
            raise _PageInputError("API Key 必须是文本列表。", code="invalid_api_keys")
        keys = [key for value in raw_keys if (key := value.strip()) and key != MASKED_SECRET]
        node_id = self._request_node_id(body["id"]) if "id" in body else ""
        rows = self.plugin.raw_config.get("providers", [])
        old = self._stored_node(rows, node_id)[1] if node_id else {}
        origin = origin_of(base_url)
        cross_host = "已保存的 API Key 不会发送到新地址，请填写该地址的新 API Key。"

        # Refresh persisted evidence read-only so a missing/damaged file can't be masked by
        # a previously loaded registry. Never remember, adopt or otherwise write a binding.
        bindings = getattr(self.plugin, "bindings", None)
        if not isinstance(bindings, CredentialBindings):
            raise _PageInputError("无法确认凭据归属，未发送测试请求。", code="credential_binding_unreadable")
        persisted = CredentialBindings(bindings.path.parent)
        if persisted.load_error or node_id in persisted.broken:
            raise _PageInputError("无法确认凭据归属，未发送测试请求。", code="credential_binding_unreadable")

        if not keys:
            if not node_id:
                raise _PageInputError("请输入 API Key。", code="api_keys_required")
            old_url = node_probe.checked_base_url(_text(old.get("base_url")))
            if origin_of(old_url) != origin:
                raise _PageInputError(cross_host, code="cross_host_requires_keys")
            if _text(old.get("api_type")).strip() != api_type:
                raise _PageInputError("接口类型已变更，请填写新 API Key。", code="protocol_changed_requires_keys")
            keys = [key for key in _line_items(old.get("api_keys")) if key != MASKED_SECRET]
            if not keys:
                raise _PageInputError("请输入 API Key。", code="api_keys_required")

        if any(len(key) > 4096 or not key.isascii() or not key.isprintable() or any(c.isspace() for c in key) for key in keys):
            raise _PageInputError("API Key 格式无效。", code="invalid_api_keys")

        # Explicit input is not a new credential if it still appears in saved config.
        # Includes a different node (or omission of id), so it can't bypass provenance.
        saved_secrets: set[str] = set()
        for row in (rows if isinstance(rows, list) else []):
            if not isinstance(row, Mapping):
                continue
            saved_keys = _line_items(row.get("api_keys"))
            saved_secrets.update(saved_keys)
            if not set(saved_keys).intersection(keys):
                continue
            saved_type = _text(row.get("api_type")).strip()
            saved_url = node_probe.checked_base_url(_text(row.get("base_url")))
            if origin_of(saved_url) != origin:
                raise _PageInputError(cross_host, code="cross_host_requires_keys")
            if saved_type != api_type:
                raise _PageInputError("接口类型已变更，请填写新 API Key。", code="protocol_changed_requires_keys")
            provider = SimpleNamespace(
                id=self._request_node_id(row.get("id")), api_type=saved_type,
                base_url=saved_url, api_keys=saved_keys,
            )
            allowed, reason = persisted.check(provider)
            if not allowed:
                raise _PageInputError(
                    "无法确认已保存 API Key 的凭据归属，请核对地址并在管理台重新保存凭据。",
                    code=reason,
                )

        # Also honor history for rotated keys no longer present in raw config. A legacy
        # opaque record can't establish per-key equality outside its original node.
        fingerprints = {group_fingerprint(keys), *(group_fingerprint([key]) for key in keys)}
        for bound_id, entry in persisted.entries.items():
            groups = entry.get("groups") or {}
            if any(groups.get(fingerprint, origin) != origin for fingerprint in fingerprints):
                raise _PageInputError(cross_host, code="cross_host_requires_keys")
            if entry.get("opaque") and bound_id != node_id:
                continue
            if persisted.origin_change_blocked(bound_id, base_url, keys):
                raise _PageInputError(cross_host, code="cross_host_requires_keys")
        return keys, saved_secrets

    async def test_provider(self):
        start = monotonic()

        def result(success: bool, message: str, models: list[str], code: str = ""):
            payload = {
                "success": success, "message": message, "models": models,
                "elapsed_ms": int((monotonic() - start) * 1000),
            }
            if code:
                payload["code"] = code
            return json_response({**payload, "data": payload})

        try:
            body = await _json_object()
        except _PageInputError as exc:
            return _input_error(exc)

        # 格式正确的请求仍按探测契约用 200 + success 表示业务成功或失败。
        try:
            if (
                set(body) - {"id", "api_type", "base_url", "api_keys", "enable_proxy"}
                or not isinstance(body.get("api_type"), str) or not isinstance(body.get("base_url"), str)
                or not isinstance(body.get("enable_proxy"), bool)
            ):
                raise _PageInputError("连接测试参数无效。")
            api_type = body["api_type"].strip()
            if api_type not in API_TYPES:
                raise _PageInputError("接口类型无效。", code="invalid_api_type")
            if api_type not in node_probe.SUPPORTED_TYPES:
                return result(False, "该协议没有可探测的标准模型列表，请手动填写模型。", [], "unsupported")
            base_url = node_probe.checked_base_url(body["base_url"])
            keys, saved_secrets = self._probe_keys(body, api_type, base_url)
            raw = self.plugin.raw_config
            for name, definition in GROUP_DEFS.items():
                values = raw.get(name)
                if isinstance(values, Mapping):
                    saved_secrets.update(
                        _text(values.get(field["key"])).strip()
                        for field in definition["fields"] if field.get("secret")
                    )
            proxy_url = _text(raw.get("proxy_url")).strip()
            try:
                proxy_password = urlsplit(proxy_url).password or ""
                saved_secrets.update((proxy_password, unquote(proxy_password)))
            except ValueError:
                pass
            saved_secrets.discard("")
            saved_secrets.discard(MASKED_SECRET)
            storage = raw.get("storage_config")
            # Match load_config without parsing unrelated, possibly broken drawing settings.
            block_private = bool(storage.get("block_private_networks", True)) if isinstance(storage, Mapping) else True
            models = await node_probe.discover_models(
                api_type, base_url, keys, proxy_url=proxy_url if body["enable_proxy"] else "",
                block_private=block_private, redact_secrets=saved_secrets,
                session_factory=self._probe_session_factory, resolver=self._probe_resolver,
            )
            return result(True, "已获取模型列表。" if models else "连接成功，上游未列出模型。", models)
        except (_PageInputError, node_probe.ProbeError) as exc:
            return result(False, str(exc), [], exc.code)
        except Exception:
            return result(False, "连接测试失败，请检查配置后重试。", [], "probe_failed")

    async def toggle_setting(self):
        """Persist one boolean without applying defaults or submitting any local drafts."""
        try:
            body = await _json_object()
            shape = set(body)
            field = body.get("field")
            value = body.get("value")
            if (
                shape not in ({"id", "field", "value"}, {"group", "field", "value"})
                or not isinstance(field, str) or not isinstance(value, bool)
            ):
                raise _PageInputError("开关请求格式无效，value 必须是布尔值。")

            # As with save_providers and rename_provider, all config reads/writes and
            # rollback below are synchronous in one event-loop turn after reading JSON.
            raw = self.plugin.raw_config
            if "id" in body:
                node_id = self._request_node_id(body["id"])
                if field not in {"enabled", "enable_proxy", "stream"}:
                    raise _PageInputError("不支持该节点开关。", code="invalid_field")
                key = "providers"
                before = raw.get(key)
                index, row = self._stored_node(before, node_id)
                api_type = _text(row.get("api_type")).strip()
                if field == "stream" and value and api_type != "astrbot_native":
                    raise _PageInputError("仅 AstrBot 原生节点支持流式输出。", code="stream_unsupported")
                if field == "enabled" and value and (api_type not in API_TYPES or not _provider_complete(row)):
                    raise _PageInputError("节点配置不完整，无法启用。", code="node_incomplete")
                after = list(before)
                after[index] = {**row, field: value}
            else:
                group = body["group"]
                key, definition = _group_by_payload(group) if isinstance(group, str) else (None, None)
                supported = (key == "baidu_config" and field in BAIDU_EXTENSION_SWITCHES) or (
                    definition is not None and any(
                        item["key"] == field and item["type"] == "bool" and not item.get("secret")
                        for item in definition["fields"]
                    )
                )
                if not supported:
                    raise _PageInputError("不支持该设置开关。", code="invalid_field")
                before = raw.get(key, _MISSING)
                if before is not _MISSING and before is not None and not isinstance(before, Mapping):
                    raise _PageInputError("已有设置格式无效，无法单独保存开关。", code="invalid_group")
                after = {**(before if isinstance(before, Mapping) else {}), field: value}
        except _PageInputError as exc:
            return _input_error(exc)

        save = getattr(raw, "save_config", None)
        if not callable(save):
            return _err("当前 AstrBot 配置对象不支持持久化", 500, code="config_unsupported")
        try:
            raw[key] = after
            save()
            stored = raw[key][index][field] if key == "providers" else raw[key][field]
            if stored is not value:
                raise ValueError("configuration did not retain the requested boolean")
        except Exception:
            if before is _MISSING:
                raw.pop(key, None)
            else:
                raw[key] = before
            try:
                save()
            except Exception:
                return _err("开关保存失败；回滚未完全成功，请人工核对配置。", 500,
                            code="config_write_failed", rollback="failed", config_restored=False)
            return _err("开关保存失败；已恢复原状态。", 500,
                        code="config_write_failed", rollback="ok", config_restored=True)
        return _snapshot_ok({}, "开关已保存", field=field, value=stored)

    async def rename_provider(self):
        """只移动节点身份和已有归属证据；不接受地址、凭据或其他配置。"""
        try:
            body = await _json_object()
        except _PageInputError as exc:
            return _input_error(exc)
        if set(body) != {"id", "new_id"} or not all(isinstance(value, str) for value in body.values()):
            return _err("改名只接受 id 和 new_id", code="invalid_rename")
        old_id, new_id = body["id"].strip(), body["new_id"].strip()
        if (
            old_id == new_id
            or any(
                not value or len(value) > 128 or "/" in value or "\\" in value
                or any(ord(char) < 32 or 127 <= ord(char) <= 159 or 0xD800 <= ord(char) <= 0xDFFF for char in value)
                for value in (old_id, new_id)
            )
        ):
            return _err("节点 ID 无效：不能相同、超过 128 字符或包含斜杠及控制字符", code="invalid_rename")

        raw = self.plugin.raw_config
        before = raw.get("providers")
        if not isinstance(before, list):
            return _err("节点不存在", 404, code="node_not_found")
        by_id: dict[str, list[int]] = {}
        for index, row in enumerate(before):
            if isinstance(row, Mapping):
                by_id.setdefault(_text(row.get("id", "")).strip(), []).append(index)
        source = by_id.get(old_id, [])
        if not source:
            return _err("节点不存在", 404, code="node_not_found")
        if len(source) != 1 or any(
            item == new_id or item.split("/", 1)[0].strip() == new_id for item in by_id
        ):
            return _err("节点 ID 重复或与模板引用冲突", 409, code="duplicate_id")
        index = source[0]
        row = before[index]
        store = self.plugin.store
        stored_before = str(store.get_primary_provider_id() or "").strip()
        prefix, separator, model = stored_before.partition("/")
        if prefix.strip() == new_id:
            return _err("新节点 ID 与已有主节点引用冲突", 409, code="duplicate_id")
        primary = stored_before
        if stored_before == old_id:
            primary = new_id
        elif (
            separator and model.strip() and self._primary_node_id(stored_before, before) == old_id
        ):
            primary = f"{new_id}/{model}"

        save = getattr(raw, "save_config", None)
        bindings = getattr(self.plugin, "bindings", None)
        validate = getattr(bindings, "validate_rename", None)
        rename = getattr(bindings, "rename", None)
        if not callable(save) or not callable(validate) or not callable(rename):
            return _err("运行环境不支持安全改名", 500, code="rename_unsupported")
        try:
            validate(old_id, new_id)
        except ValueError:
            return _err("既有凭据归属冲突或不可核验，不能改名", 409, code="binding_rename_conflict")
        except OSError:
            return _err("无法核验凭据归属，未改名", 500, code="binding_rename_failed")

        after = list(before)
        after[index] = {**row, "id": new_id}
        config_written = False
        primary_attempted = False
        stage = "config_write_failed"
        try:
            raw["providers"] = after
            save()
            config_written = True
            if primary != stored_before:
                stage = "primary_store_failed"
                primary_attempted = True
                store.set_primary_provider_id(primary)
            stage = "binding_rename_failed"
            binding_state = rename(old_id, new_id)
            if binding_state not in {"renamed", "absent"}:
                raise RuntimeError("unsupported binding rename result")
        except Exception:
            # 单线程请求中间没有 await；归属写入始终在最后，也从不重新登记旧 Key。
            raw["providers"] = before
            config_restored = store_restored = True
            try:
                save()
            except Exception:
                config_restored = False
            if primary_attempted:
                try:
                    store.set_primary_provider_id(stored_before)
                except Exception:
                    store_restored = False
            fully_rolled_back = config_restored and store_restored
            return _err(
                "节点改名失败" + ("；已恢复原状态" if fully_rolled_back else "；回滚未完全成功，请人工核对"),
                500,
                code=stage,
                rollback="ok" if fully_rolled_back else "failed",
                config_restored=config_restored,
                store_restored=store_restored,
                bindings={"state": "unpersisted" if config_written and stage == "binding_rename_failed" else "untouched"},
            )
        snapshot = self._snapshot()
        return _snapshot_ok(snapshot, "节点已改名", renamed_provider_id=new_id, bindings={"state": binding_state})

    async def save_providers(self):
        try:
            body = await _json_object()
        except _PageInputError as exc:
            return _input_error(exc)
        incoming = body.get("providers", _MISSING)
        if incoming is not _MISSING and not isinstance(incoming, list):
            return _err("节点配置格式无效")

        deleted_raw = body.get("deleted_provider_ids", [])
        if deleted_raw is None:
            deleted_raw = []
        if not isinstance(deleted_raw, list) or any(not isinstance(value, str) for value in deleted_raw):
            return _err(
                "deleted_provider_ids 必须是节点 ID 列表",
                400,
                code="invalid_request",
                field="deleted_provider_ids",
            )
        declared_deleted = {value.strip() for value in deleted_raw if value.strip()}

        old_items = [item for item in (self.plugin.raw_config.get("providers", []) or []) if isinstance(item, Mapping)]
        old_by_id: dict[str, Mapping[str, Any]] = {}
        old_order: list[str] = []
        for item in old_items:
            provider_id = str(item.get("id", "")).strip()
            if provider_id and provider_id not in old_by_id:
                old_by_id[provider_id] = item
                old_order.append(provider_id)
        if declared_deleted - set(old_by_id):
            return _err(
                "要删除的节点不在当前配置里，无法确认身份",
                400,
                code="unknown_deleted_id",
                field="deleted_provider_ids",
            )

        warnings: list[dict[str, Any]] = []
        saved: list[dict[str, Any]] | None = None
        # v1.4.3（R8-F1）：登记意图必须对「只提交组设置」也可用。此前它定义在节点
        # 分支内部，组单独保存时后续事务读不到这个局部名字，直接 500 而组值已落盘。
        # 没有节点提交（或只有删除）时它就是空集合 ⇒ 不登记、不动绑定。
        explicit_nodes: set[str] = set()
        known_types = _api_type_set()
        thinking_values = set(core_params.THINKING_VALUES)

        if incoming is _MISSING and not declared_deleted:
            saved = None
        else:
            updates: dict[str, dict[str, Any]] = {}
            # v1.4.3（R7-F1b）：本次保存里**用户确实改过**的节点（见上方 explicit_nodes）。
            # WebUI 每次都会带全部行（既有 Key 不回填），所以"未重填 Key、地址没变"
            # 的行既不是新建也不是改动，不能拿它去登记或重新授权。
            new_ids: list[str] = []
            seen: set[str] = set()
            for index, item in enumerate(incoming if incoming is not _MISSING else []):
                if not isinstance(item, Mapping):
                    return _err("节点配置格式无效", 400, code="invalid_request", index=index)

                # FF-03/FF-04 / FF-R2-02：ID 与接口类型必须“存在且为合法文本”；
                # 缺失与非法都属于结构性错误，整单 400、两份持久化零写入。
                if "id" not in item:
                    return _err("节点缺少 ID", 400, code="missing_field", field="id", index=index)
                raw_id = item.get("id")
                if not isinstance(raw_id, str):
                    return _err("节点 ID 必须是文本", 400, code="invalid_id", field="id", index=index)
                provider_id = raw_id.strip()
                if not provider_id:
                    return _err("节点 ID 不能为空", 400, code="missing_field", field="id", index=index)
                if len(provider_id) > 128 or any(ord(char) < 32 for char in provider_id):
                    return _err(
                        "节点 ID 形状无效（最长 128 字符，且不能包含控制字符）",
                        400,
                        code="invalid_id",
                        field="id",
                        index=index,
                    )
                if provider_id in seen:
                    return _err(f"节点 ID「{provider_id}」重复", 400, code="duplicate_id", field="id", index=index)
                if provider_id in declared_deleted:
                    return _err(
                        f"节点「{provider_id}」同时出现在保存列表和删除列表里",
                        400,
                        code="conflicting_delete",
                        field="id",
                        index=index,
                    )

                old = old_by_id.get(provider_id, {})
                is_new = provider_id not in old_by_id
                old_api_type = str(old.get("api_type", "")).strip()
                if "api_type" not in item:
                    return _err(
                        f"节点「{provider_id}」缺少接口类型",
                        400,
                        code="missing_field",
                        field="api_type",
                        index=index,
                    )
                raw_type = item.get("api_type")
                if not isinstance(raw_type, str):
                    return _err(
                        f"节点「{provider_id}」的接口类型必须是文本",
                        400,
                        code="invalid_api_type",
                        field="api_type",
                        index=index,
                    )
                api_type = raw_type.strip()
                if api_type not in known_types:
                    return _err(
                        f"节点「{provider_id}」的接口类型无效",
                        400,
                        code="invalid_api_type",
                        field="api_type",
                        index=index,
                    )
                native = api_type == "astrbot_native"

                # v1.4.3：节点级自定义参数已退役。旧页面/旧客户端如果仍提交内容，
                # 明确拒绝（400，整单零写入），既不写回配置也不“看起来保存成功”；
                # 缺席或空串视为“没有这个字段”，因此旧页面原样保存仍然可行。
                if "custom_params" in item and item.get("custom_params") not in (None, ""):
                    return _err(
                        f"节点「{provider_id}」提交了已退役的节点参数（custom_params）："
                        "v1.4.3 起节点级自定义参数整体移除，请改用调用时的独立参数。",
                        400,
                        code="node_params_retired",
                        field="custom_params",
                        index=index,
                    )

                def warn(code: str, key: str, message: str):
                    warnings.append({"code": code, "key": key, "node": provider_id, "message": message})

                def text_field(key: str, fallback: str, *, label: str, strip: bool = True) -> str:
                    if key not in item:
                        return fallback
                    value = item.get(key)
                    if not isinstance(value, str):
                        warn("param_invalid_value", key, f"节点「{provider_id}」的{label}必须是文本，已保留原值。")
                        return fallback
                    return value.strip() if strip else value

                # 布尔字段：出现即写入；非法值字段级拒绝（保留旧值）。
                stored_enabled = _provider_enabled(old)
                enabled, ok = _as_bool(item.get("enabled", stored_enabled), stored_enabled)
                if "enabled" in item and not ok:
                    warn("param_invalid_value", "enabled", f"节点「{provider_id}」的启用开关取值无效，已保留原值。")
                    enabled = stored_enabled

                stored_proxy = _as_bool(old.get("enable_proxy", False), False)[0]
                enable_proxy, ok = _as_bool(item.get("enable_proxy", stored_proxy), stored_proxy)
                if "enable_proxy" in item and not ok:
                    warn("param_invalid_value", "enable_proxy", f"节点「{provider_id}」的代理开关取值无效，已保留原值。")
                    enable_proxy = stored_proxy

                if native:
                    stored_stream = _as_bool(old.get("stream", False), False)[0]
                    stream, ok = _as_bool(item.get("stream", stored_stream), stored_stream)
                    if "stream" in item and not ok:
                        warn("param_invalid_value", "stream", f"节点「{provider_id}」的流式开关取值无效，已保留原值。")
                        stream = stored_stream
                else:
                    # 切离原生：流式字段归零（不残留）。
                    stream = False

                # 整数字段：坏值字段级拒绝；越界按钳制表夹紧。
                stored_ref = _safe_int(old.get("reference_image_limit"), 0, 0)
                ref_limit, ok = _int_checked(item.get("reference_image_limit", stored_ref), 0, None)
                if not ok:
                    if "reference_image_limit" in item:
                        warn("param_invalid_value", "reference_image_limit", f"节点「{provider_id}」的参考图上限不是有效整数，已保留原值。")
                    ref_limit = stored_ref
                stored_timeout = _safe_int(old.get("timeout"), 180, 10)
                timeout, ok = _int_checked(item.get("timeout", stored_timeout), 10, None)
                if not ok:
                    if "timeout" in item:
                        warn("param_invalid_value", "timeout", f"节点「{provider_id}」的超时不是有效整数，已保留原值。")
                    timeout = stored_timeout
                if "fallback_order" in item:
                    order, ok = _int_checked(item.get("fallback_order"))
                    fallback_order = order if ok else 0
                else:
                    fallback_order = _safe_int(old.get("fallback_order"), 0)

                stored_thinking = str(old.get("thinking", "") or "")
                thinking = stored_thinking
                if "thinking" in item:
                    candidate = item.get("thinking")
                    if not isinstance(candidate, str):
                        warn("param_invalid_value", "thinking", f"节点「{provider_id}」的思考档位必须是文本，已保留原值。")
                    else:
                        candidate = candidate.strip()
                        if candidate in thinking_values:
                            thinking = candidate
                        else:
                            warn("param_invalid_value", "thinking", f"节点「{provider_id}」的思考档位无效，已保留原值。")

                if "available_models" in item:
                    raw_models = item.get("available_models")
                    if isinstance(raw_models, list) and all(isinstance(value, str) for value in raw_models):
                        available_models = [value.strip() for value in raw_models if value.strip()]
                    elif isinstance(raw_models, str):
                        available_models = _line_items(raw_models)
                    else:
                        warn("param_invalid_value", "available_models", f"节点「{provider_id}」的可用模型必须是文本列表，已保留原值。")
                        available_models = _line_items(old.get("available_models", []))
                else:
                    available_models = _line_items(old.get("available_models", []))

                if native:
                    raw_provider_id = item.get("astrbot_provider_id", old.get("astrbot_provider_id", ""))
                    if not isinstance(raw_provider_id, str):
                        return _err(
                            f"原生节点「{provider_id}」的 Provider ID 形状无效",
                            400,
                            code="invalid_astrbot_provider_id",
                            field="astrbot_provider_id",
                            index=index,
                        )
                    astrbot_provider_id = raw_provider_id.strip()
                    if not astrbot_provider_id:
                        return _err(
                            f"原生节点「{provider_id}」必须选择 AstrBot Provider",
                            400,
                            code="native_missing_provider",
                            field="astrbot_provider_id",
                            index=index,
                        )
                else:
                    astrbot_provider_id = ""

                # 密钥三态（FF-02）：缺席/空=保留；非空=整体替换；clear_api_keys=true=清空。
                # 不再因为切到原生就丢弃休眠的 HTTP 密钥（切回来仍可用）。
                stored_keys = _line_items(old.get("api_keys", []))
                clear_keys, clear_ok = _as_bool(item.get("clear_api_keys", False), False)
                if "clear_api_keys" in item and not clear_ok:
                    warn("param_invalid_value", "clear_api_keys", f"节点「{provider_id}」的清空密钥标记取值无效，已忽略。")
                    clear_keys = False
                submitted_keys: list[str] = []
                keys_shape_ok = True
                if "api_keys" in item:
                    raw_keys = item.get("api_keys")
                    if isinstance(raw_keys, str):
                        submitted_keys = _line_items(raw_keys)
                    elif isinstance(raw_keys, list) and all(isinstance(value, str) for value in raw_keys):
                        submitted_keys = [value.strip() for value in raw_keys if value.strip()]
                    else:
                        keys_shape_ok = False
                        warn("param_invalid_value", "api_keys", f"节点「{provider_id}」的 API Key 必须是文本或文本列表，已保留原值。")
                # 回显占位符不是 Key：页面把已保存的密钥显示成固定占位符，客户端若原样回传，
                # 既不能当成"用户重填了 Key"（会换来一把假凭据），也不能当成换域授权。
                submitted_keys = [value for value in submitted_keys if value != MASKED_SECRET]
                if clear_keys:
                    api_keys = []
                elif not keys_shape_ok:
                    api_keys = stored_keys
                elif submitted_keys:
                    api_keys = submitted_keys
                else:
                    api_keys = stored_keys

                if clear_keys and not native:
                    # 服务端兜底：显式清空 HTTP key 必须落成“已停用”，
                    # 不接受客户端“清空但仍启用”的组合。
                    enabled = False

                # FF-R2-01 / FF-R3-01：显式清空按“原类型 + 最终类型”分治。
                # HTTP 节点由服务端强制停用；只有原本就是原生节点的显式清空才保留
                # 原有 enabled / provider / stream（即使请求里带了相反的值）。
                # HTTP→native 或新建 native 时，上一步校验过的 provider/stream/启停
                # 必须原样落盘，禁止用 old（通常为空）覆盖后 200 却让 load_config 丢节点。
                if clear_keys and native and old_api_type == "astrbot_native":
                    enabled = stored_enabled
                    astrbot_provider_id = str(old.get("astrbot_provider_id", "")).strip()
                    stream = _as_bool(old.get("stream", False), False)[0]

                base_url = text_field("base_url", str(old.get("base_url", "")).strip(), label="接口地址")

                # v1.4.3：宿主原生面板没有跨兄弟字段的实时联动（模板列表只在新建行套默认值），
                # 所以这里做一次可证明安全的「保存归一」：
                #   ① 新建节点没填地址 ⇒ 按协议默认地址补齐（仅当协议确实声明了默认值）；
                #   ② 已有节点地址仍等于「上一协议的默认地址」（＝未手改）且协议变了 ⇒ 跟到新协议默认地址。
                # 手填地址、出站代理地址与默认地址为空（原生 / 自定义）时一律原样保留，绝不猜测。
                protocol_meta = _api_type_meta(api_type)
                protocol_default = str(protocol_meta.get("default_base_url") or "").strip()
                old_api_type = str(old.get("api_type") or "").strip()
                old_default = ""
                if old_api_type and old_api_type != api_type:
                    old_default = str(_api_type_meta(old_api_type).get("default_base_url") or "").strip()
                if not native and not base_url and protocol_default:
                    base_url = protocol_default
                    warn(
                        "base_url_default_applied",
                        "base_url",
                        f"节点「{provider_id}」新建时没填接口地址，已按协议默认值补齐：{protocol_default}",
                    )
                elif (
                    not native
                    and base_url
                    and old_default
                    and protocol_default
                    and base_url == old_default
                    and protocol_default != old_default
                ):
                    base_url = protocol_default
                    warn(
                        "base_url_default_followed",
                        "base_url",
                        f"节点「{provider_id}」的地址仍是上一接口的默认值，已随接口类型改为：{protocol_default}",
                    )

                model = text_field("model", str(old.get("model", "")).strip(), label="模型")
                default_size = text_field(
                    "default_size",
                    str(old.get("default_size", "1024x1024")).strip(),
                    label="默认尺寸",
                )

                # v1.4.3：换主机不得把既有密钥悄悄发往新域。只要节点里还存着 Key，
                # 且本次提交的地址 origin（scheme/host/port）与已保存的不同（含从空地址
                # 变成有地址），就必须在本次一并提交新 Key 或显式清空，否则整单拒绝。
                if not native and stored_keys and base_url and not clear_keys:
                    new_origin = _origin(base_url)
                    stored_origin = _origin(str(old.get("base_url", "")).strip())
                    if new_origin is not None and new_origin != stored_origin:
                        if not submitted_keys:
                            return _err(
                                f"节点「{provider_id}」的目标主机已变更：已保存的 API Key 不会自动发往新域。"
                                "请重新填写该主机的 API Key，或先勾选“清空 API Key”并确认。",
                                400,
                                code="cross_host_requires_keys",
                                field="api_keys",
                                index=index,
                            )
                        # 提交了 Key 也不算"新凭据"：只要还是这个节点以前用过的 Key，
                        # 换域就等于把旧凭据发往新主机（多 Key 换序/只改一把同样算）。
                        bindings = getattr(self.plugin, "bindings", None)
                        blocker = getattr(bindings, "origin_change_blocked", None)
                        blocked = False
                        if callable(blocker):
                            try:
                                blocked = bool(blocker(provider_id, base_url, submitted_keys))
                            except Exception:
                                blocked = False
                        if blocked:
                            return _err(
                                f"节点「{provider_id}」的目标主机已变更：提交的 API Key 仍是该节点"
                                "在旧主机上使用过的旧凭据，不会发往新域。请填写新主机的 API Key，"
                                "或先勾选“清空 API Key”并确认。",
                                400,
                                code="cross_host_requires_keys",
                                field="api_keys",
                                index=index,
                            )

                # 未知键原样保留（升级/降级不吞字段），但已退役的节点级键绝不写回。
                extra = {
                    key: value
                    for key, value in old.items()
                    if key not in PROVIDER_FIELDS
                    and key not in RETIRED_PROVIDER_FIELDS
                    and key != "__template_key"
                }
                entry = {
                    **extra,
                    "id": provider_id,
                    "api_type": api_type,
                    "enabled": enabled,
                    "base_url": base_url,
                    "api_keys": api_keys,
                    "model": model,
                    "available_models": available_models,
                    "reference_image_limit": ref_limit,
                    "default_size": default_size,
                    "timeout": timeout,
                    "astrbot_provider_id": astrbot_provider_id,
                    "stream": stream,
                    "enable_proxy": enable_proxy,
                    "fallback_order": fallback_order,
                    "thinking": thinking,
                    "__template_key": "provider",
                }

                # FF-04：HTTP 节点必须带地址与密钥才能落盘；显式清空必须同时停用，
                # 普通新建 / 遗漏 key / 启用但不完整一律整单拒绝（原子，不写盘）。
                if not native and not api_keys:
                    already_keyless_disabled = (not is_new) and (not enabled) and bool(base_url)
                    if (is_new or enabled) or not already_keyless_disabled:
                        return _err(
                            f"节点「{provider_id}」配置不完整：缺 API Key。"
                            "如确实要清空密钥，请先勾选“清空 API Key”并确认，插件会自动停用该节点后再保存。",
                            400,
                            code="node_incomplete",
                            field="api_keys",
                            index=index,
                        )
                if not native and not base_url:
                    return _err(
                        f"节点「{provider_id}」配置不完整：缺接口地址。",
                        400,
                        code="node_incomplete",
                        field="base_url",
                        index=index,
                    )

                if is_new:
                    warnings.append(
                        {
                            "code": "new_node_no_key_inheritance",
                            "key": "id",
                            "node": provider_id,
                            "message": (
                                f"「{provider_id}」按新增节点保存，不会继承任何旧节点的密钥或配置；"
                                "如要替换旧节点，请显式删除旧节点。"
                            ),
                        }
                    )

                carrier = str(_api_type_meta(api_type).get("thinking", "none"))
                if thinking and carrier == "none":
                    warn(
                        "thinking_ignored",
                        "thinking",
                        f"节点「{provider_id}」的思考档位会保存但不会发送（{api_type} 没有思考字段）；切换接口后仍保留。",
                    )

                # v1.4.3（R7-F1b）：显式登记意图 = 新建 / 重填了 Key / 勾了清空 /
                # 地址变了。只保存无关组、只改模型或提示，都不算。
                if (
                    is_new
                    or clear_keys
                    or bool(submitted_keys)
                    or _origin(str(old.get("base_url", "")).strip()) != _origin(base_url)
                ):
                    explicit_nodes.add(provider_id)

                updates[provider_id] = entry
                seen.add(provider_id)
                if is_new and provider_id not in new_ids:
                    new_ids.append(provider_id)

            # FF-03：以旧顺序合并——未提交的旧节点原样保留（局部保存不会“改名”或删除它），
            # 新节点按提交顺序追加；删除只认显式 deleted_provider_ids，绝不按位置猜身份。
            assembled: list[dict[str, Any]] = []
            for old_id in old_order:
                if old_id in declared_deleted:
                    continue
                replacement = updates.pop(old_id, None)
                assembled.append(replacement if replacement is not None else copy.deepcopy(dict(old_by_id[old_id])))
            for new_id in new_ids:
                if new_id in declared_deleted:
                    continue
                replacement = updates.pop(new_id, None)
                if replacement is not None:
                    assembled.append(replacement)
            assembled.extend(updates.values())
            saved = assembled

        primary_present = "primary_provider_id" in body
        stored_primary = str(self.plugin.store.get_primary_provider_id() or "").strip()
        if primary_present:
            raw_primary = body.get("primary_provider_id")
            if raw_primary is not None and not isinstance(raw_primary, str):
                return _err("主节点 ID 形状无效", 400, code="invalid_primary", field="primary_provider_id")
            primary = (raw_primary or "").strip()
        else:
            primary = stored_primary
        # 删除已存主节点时持久化回退结果，而非仅在快照中临时回退；否则同名重建
        # 会意外恢复旧主节点。普通保存仍保留用户之前选择的停用主节点。
        stored_node = self._primary_node_id(stored_primary, old_items)
        replace_deleted_primary = bool(stored_node in declared_deleted and not primary_present)
        if replace_deleted_primary:
            candidates = sorted(
                enumerate(saved or []),
                key=lambda pair: (_safe_int(pair[1].get("fallback_order"), 0), pair[0]),
            )
            primary = next(
                (entry["id"] for _, entry in candidates if _provider_enabled(entry) and _provider_complete(entry)),
                "",
            )
        current_ids = {entry["id"] for entry in saved} if saved is not None else (set(old_by_id) - declared_deleted)
        if saved is not None and primary and primary not in current_ids and primary.partition("/")[0] not in current_ids:
            return _err("主节点不在当前列表中", 400, code="missing_field", field="primary_provider_id")

        # 组配置：缺席=保留；出现=按描述表逐键写入（非法键只告警）。
        # 组配置可用的候选节点必须是「本次保存后」已启用且配置完整的节点。
        if saved is not None:
            group_provider_ids = {
                entry["id"] for entry in saved if entry.get("enabled") and _provider_complete(entry)
            }
        else:
            group_provider_ids = {
                str(item.get("id", "")).strip()
                for item in old_items
                if str(item.get("id", "")).strip() not in declared_deleted
                and _provider_enabled(item)
                and _provider_complete(item)
            }
        merged_groups: dict[str, dict[str, Any]] = {}
        for name, definition in GROUP_DEFS.items():
            payload_key = definition["payload"]
            if payload_key not in body:
                continue
            payload = body.get(payload_key)
            if not isinstance(payload, Mapping):
                return _err(f"{definition['label']}配置格式无效", 400, code="invalid_request", field=payload_key)
            warnings.extend(_group_warnings(name, definition, payload, provider_ids=group_provider_ids))
            old_group = dict(self.plugin.raw_config.get(name) or {})
            # 已退役的键不再写回（迁移器已搬走/阻断；宿主 schema 也会判 stale）。
            for retired in RETIRED_GROUP_KEYS.get(name, frozenset()):
                old_group.pop(retired, None)
            for field in definition["fields"]:
                key = field["key"]
                if field.get("secret"):
                    # 密钥三态：缺席/空串/掩码占位符 = 保留；非空且不是占位符 = 替换；
                    # clear_<key>=true = 清除。真实值永不回显，也不进任何 warning 文本。
                    clear, clear_ok = _as_bool(payload.get(f"clear_{key}", False), False)
                    if f"clear_{key}" in payload and not clear_ok:
                        warnings.append({
                            "code": "param_invalid_value",
                            "key": f"{name}.{key}",
                            "message": f"{definition['label']}的「{field['label']}」清除标记取值无效，已忽略。",
                        })
                        clear = False
                    if clear:
                        old_group[key] = ""
                        continue
                    if key not in payload:
                        continue
                    raw_secret = payload.get(key)
                    if not isinstance(raw_secret, str):
                        warnings.append({
                            "code": "param_invalid_value",
                            "key": f"{name}.{key}",
                            "message": f"{definition['label']}的「{field['label']}」必须是文本，已保留原值。",
                        })
                        continue
                    candidate = raw_secret.strip()
                    if not candidate or candidate == MASKED_SECRET:
                        continue
                    old_group[key] = candidate
                    continue
                if key not in payload:
                    continue
                value, ok = _coerce_group_value(field, payload[key], strict=True, provider_ids=group_provider_ids)
                if ok:
                    old_group[key] = value
            merged_groups[name] = old_group

        # 百度合组：开关打开但两把 Key 未成对时如实提示（运行时会零请求，不静默计费）。
        baidu_group = merged_groups.get("baidu_config")
        if baidu_group is not None:
            paired = bool(
                _text(baidu_group.get("api_key", "")).strip()
                and _text(baidu_group.get("secret_key", "")).strip()
            )
            if not paired and (baidu_group.get("enable_enhance") or baidu_group.get("enable_upscale")):
                warnings.append({
                    "code": "baidu_keys_incomplete",
                    "key": "baidu_config.api_key",
                    "message": (
                        "百度开关已打开，但 API Key / Secret Key 未成对齐全："
                        "插件不会发起任何百度请求（也不会产生费用），补齐两把 Key 后自动生效。"
                    ),
                })

        optimizer_present = "optimizer_provider_id" in body or "vision_provider_id" in body
        old_optimizer = dict(self.plugin.raw_config.get("optimizer_config", {}) or {})
        new_optimizer = dict(old_optimizer)
        if "optimizer_provider_id" in body:
            new_optimizer["optimizer_provider_id"] = str(body.get("optimizer_provider_id", "")).strip()
        if "vision_provider_id" in body:
            new_optimizer["vision_provider_id"] = str(body.get("vision_provider_id", "")).strip()

        # FF-06：配置与主节点存储是两份持久化；任一步失败都要恢复“内存 + 磁盘 + 存储”，
        # 并在响应里如实说明回滚是否成功（不再出现 500 但磁盘已更新的假象）。
        state_before: dict[str, Any] = {
            "providers": copy.deepcopy(self.plugin.raw_config.get("providers")),
            "optimizer_config": copy.deepcopy(self.plugin.raw_config.get("optimizer_config")),
            **{name: copy.deepcopy(self.plugin.raw_config.get(name)) for name in GROUP_DEFS},
        }
        stored_before = str(self.plugin.store.get_primary_provider_id() or "").strip()
        save_fn = getattr(self.plugin.raw_config, "save_config", None)
        if not callable(save_fn):
            return _err("当前 AstrBot 配置对象不支持持久化", 500, code="config_unsupported")

        def restore_memory() -> None:
            for key, value in state_before.items():
                if value is None:
                    self.plugin.raw_config.pop(key, None)
                else:
                    self.plugin.raw_config[key] = value

        def untouched_bindings() -> dict[str, Any]:
            """前置事务失败时如实回报：归属登记一步都没执行。"""
            return {
                "state": "untouched",
                "registered": [],
                "forgotten": [],
                "absent": [],
                "unreadable": [],
                "unpersisted": [],
                "unforgotten": [],
            }

        try:
            if saved is not None:
                self.plugin.raw_config["providers"] = saved
            if optimizer_present:
                self.plugin.raw_config["optimizer_config"] = new_optimizer
            for name, group in merged_groups.items():
                self.plugin.raw_config[name] = group
            save_fn()
        except Exception as exc:
            restore_memory()
            rollback_ok = True
            rollback_error = ""
            try:
                save_fn()
            except Exception as rollback_exc:
                rollback_ok = False
                rollback_error = str(rollback_exc) or rollback_exc.__class__.__name__
            return _err(
                "无法保存节点配置" + ("；已恢复保存前状态" if rollback_ok else "；恢复保存前状态失败，请人工核对配置"),
                500,
                code="config_write_failed",
                rollback="ok" if rollback_ok else "failed",
                detail=str(exc) or exc.__class__.__name__,
                rollback_error=rollback_error or None,
                bindings=untouched_bindings(),
            )

        store_changed = (primary_present or replace_deleted_primary) and primary != stored_before
        if store_changed:
            try:
                self.plugin.store.set_primary_provider_id(primary)
            except Exception as exc:
                restore_memory()
                config_restored = True
                config_error = ""
                try:
                    save_fn()
                except Exception as rollback_exc:
                    config_restored = False
                    config_error = str(rollback_exc) or rollback_exc.__class__.__name__
                store_restored = True
                store_error = ""
                try:
                    self.plugin.store.set_primary_provider_id(stored_before)
                except Exception as rollback_exc:
                    store_restored = False
                    store_error = str(rollback_exc) or rollback_exc.__class__.__name__
                fully_rolled_back = config_restored and store_restored
                return _err(
                    "主节点保存失败" + ("；已回滚到保存前状态" if fully_rolled_back else "；回滚未完全成功，请人工核对"),
                    500,
                    code="primary_store_failed",
                    rollback="ok" if fully_rolled_back else "failed",
                    config_restored=config_restored,
                    store_restored=store_restored,
                    detail=str(exc) or exc.__class__.__name__,
                    rollback_error=(config_error or store_error) or None,
                    bindings=untouched_bindings(),
                )

        # v1.4.3（R8-F2）：凭据归属是第三份持久化，必须排在配置与主节点**都成功**之后。
        # 此前先写归属、再写主节点：主节点失败回滚配置后，归属却已经落盘，既让
        # rollback=ok 与事实不符，也给本来没被确认的节点发了新的可信授权。现在任何
        # 前置失败都在到达这里之前返回，归属一步未动（响应里 bindings.state=untouched）；
        # 登记本身写失败只影响该节点出站（如实提示），不回滚已成功的配置，也不撤销
        # 其它健康节点已经落盘的权利。
        # v1.4.3（R7-F1b）：只有本次**显式改动过**的节点才登记归属（新建 / 重填 Key /
        # 勾选清空 / 地址变化）；整表原样提交、只改其它组都不登记。
        binding_report: dict[str, Any] = {
            "state": "applied",
            "registered": [],
            "forgotten": [],
            "absent": [],
            "unreadable": [],
            "unpersisted": [],
            "unforgotten": [],
        }
        bindings = getattr(self.plugin, "bindings", None)
        if bindings is not None:
            deleted_ids = {str(item) for item in declared_deleted}
            saved_by_id = {
                str(entry.get("id") or ""): entry
                for entry in (saved if saved is not None else [])
            }
            remember = getattr(bindings, "remember", None)
            for node_id in sorted(explicit_nodes - deleted_ids):
                entry = saved_by_id.get(node_id)
                if entry is None or not callable(remember):
                    continue
                if str(entry.get("api_type") or "") == "astrbot_native":
                    # 原生节点的凭据由 AstrBot Provider 托管，插件不登记、也不拦。
                    continue
                try:
                    outcome = remember(
                        node_id, entry.get("base_url") or "", entry.get("api_keys") or ()
                    )
                except Exception as exc:  # 绑定失败只影响该节点出站，配置已经落盘
                    persisted, reason = False, type(exc).__name__
                else:
                    persisted, reason = (
                        outcome if isinstance(outcome, tuple) and len(outcome) == 2 else (True, "")
                    )
                if persisted:
                    binding_report["registered"].append(node_id)
                    continue
                binding_report["unpersisted"].append(node_id)
                warnings.append(
                    {
                        "code": str(reason or "credential_binding_unpersisted"),
                        "key": "api_keys",
                        "node": node_id,
                        "message": (
                            f"节点「{node_id}」的凭据归属没能写入状态文件（{reason}）。"
                            "在该问题解决前，插件不会用这个节点的凭据发送请求；"
                            f"{_BINDING_FAILURE_HINTS.get(str(reason), _BINDING_FAILURE_HINTS_DEFAULT)}"
                        ),
                    }
                )
            forget = getattr(bindings, "forget", None)
            if callable(forget):
                for node_id in sorted(deleted_ids):
                    try:
                        outcome = forget(node_id)
                    except Exception as exc:
                        forget_status, forget_reason = "unpersisted", type(exc).__name__
                    else:
                        if isinstance(outcome, tuple) and len(outcome) == 2:
                            forget_status = str(outcome[0] or "")
                            forget_reason = str(outcome[1] or "")
                        elif outcome is True:
                            # 兼容旧实现：明确返回 True 才算删除成功。
                            forget_status, forget_reason = "deleted", ""
                        else:
                            # None / False / 形状不对：不能把「没抛异常」当成删除成功。
                            forget_status = "unpersisted"
                            forget_reason = "credential_binding_unpersisted"
                    if forget_status == "deleted":
                        binding_report["forgotten"].append(node_id)
                        continue
                    if forget_status == "absent":
                        # 本来就没有这条绑定，配置删除不需要清除任何东西。
                        binding_report["absent"].append(node_id)
                        continue
                    if forget_status == "unreadable":
                        binding_report["unreadable"].append(node_id)
                        binding_report["unforgotten"].append(node_id)
                        warnings.append(
                            {
                                "code": "credential_binding_unreadable",
                                "key": "api_keys",
                                "node": node_id,
                                "message": (
                                    f"节点「{node_id}」已从配置删除，但凭据绑定状态文件不可判定，"
                                    "无法确认它的历史绑定是否已清除；记录按原字节保留，请按"
                                    "「整个文件读不出来」的恢复路径处理，不要删文件当解封。"
                                ),
                            }
                        )
                        continue
                    binding_report["unforgotten"].append(node_id)
                    warnings.append(
                        {
                            "code": str(forget_reason or "credential_binding_unpersisted"),
                            "key": "api_keys",
                            "node": node_id,
                            "message": (
                                f"节点「{node_id}」已从配置删除，但凭据绑定记录没能从状态文件"
                                "删除；记录仍保留，插件不会把它当成已清除。"
                                f"{_BINDING_FAILURE_HINTS.get(str(forget_reason), _BINDING_FAILURE_HINTS_DEFAULT)}"
                            ),
                        }
                    )

        snapshot = self._snapshot()
        return _snapshot_ok(snapshot, "节点配置已保存", warnings=warnings, bindings=binding_report)

    # ------------------------------------------------------------------ 额度
    async def quotas(self):
        try:
            policy = load_config(self.plugin.raw_config).quota
            return _ok(
                quotas=self.plugin.quota_store.list_rows(policy),
                quota_enabled=policy.enabled,
                daily_refresh_enabled=policy.daily_refresh_enabled,
                daily_quota_target=policy.daily_quota_target,
                checkin_enabled=policy.checkin_enabled,
                checkin_quota_min=policy.checkin_quota_min,
                checkin_quota_max=policy.checkin_quota_max,
            )
        except Exception:
            return _err("无法读取绘图额度", 500)

    async def save_quotas(self):
        try:
            body = await _json_object()
            items = body.get("quotas", [])
            deleted = body.get("deleted_user_ids", [])
            if not isinstance(items, list) or len(items) > 5000:
                return _err("额度列表格式无效")
            if not isinstance(deleted, list) or len(deleted) > 5000 or any(
                not isinstance(value, str) for value in deleted
            ):
                return _err("deleted_user_ids 必须是用户 ID 列表", code="invalid_quota_ids", field="deleted_user_ids")
            policy = load_config(self.plugin.raw_config).quota
            protected = set(policy.blacklist_ids) | set(policy.unlimited_whitelist_ids)
            if any(value.strip() in protected for value in deleted):
                return _err("请先从黑白名单移除该用户，再删除额度行", code="quota_policy_row", field="deleted_user_ids")
            rows = self.plugin.quota_store.set_many(items, policy, **({"deleted_user_ids": deleted} if deleted else {}))
            return _ok("绘图额度已保存", quotas=rows)
        except _PageInputError as exc:
            return _input_error(exc)
        except (TypeError, ValueError) as exc:
            return _err(str(exc))
        except Exception:
            return _err("无法保存绘图额度", 500)

    async def set_primary_provider(self):
        # 目前 WebUI 走 providers/save 一并提交 primary_provider_id，本路由未被
        # 前端调用；保留作为独立 API 入口（命令 /imago_fusion provider-primary 同功能）。
        try:
            body = await _json_object()
            provider_id = str(body.get("provider_id", "")).strip()
            configured = [str(item.get("id", "")).strip() for item in (self.plugin.raw_config.get("providers", []) or []) if isinstance(item, Mapping)]
            if provider_id not in configured:
                return _err("图片节点不存在", 404)
            self.plugin.store.set_primary_provider_id(provider_id)
            return _ok("主图片节点已更新", primary_provider_id=provider_id)
        except _PageInputError as exc:
            return _input_error(exc)
        except Exception:
            return _err("无法保存主图片节点", 500)
