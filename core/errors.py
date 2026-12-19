class ImagoFusionFusionError(Exception):
    code = "internal_error"


class ConfigurationError(ImagoFusionFusionError):
    code = "configuration_missing"


class NoAvailableNodes(ConfigurationError):
    """受理前节点不可用；只存由插件构造的公开文案。"""


class PersonaError(ImagoFusionFusionError):
    code = "persona_invalid"


class CharacterSelectionError(PersonaError):
    """由角色入口构造、允许公开的参数纠错文案。"""


class SummaryError(ValueError):
    """由插件构造的外观摘要错误，可在脱敏后显示给管理员。"""


class ReferenceImageError(ImagoFusionFusionError):
    code = "reference_invalid"


class QuotaError(ImagoFusionFusionError):
    code = "quota_denied"


class ProviderError(ImagoFusionFusionError):
    code = "provider_error"

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str = "",
        param: str = "",
        finish_reason: str = "",
        block_reason: str = "",
        source: str = "",
    ):
        super().__init__(message)
        self.status = status
        self.param = param  # 不可信的上游字段名，仅用于本地判定，禁止直接展示。
        # v1.3.0 rev3：拒绝分类优先读结构化字段，其次才看文本正则。这里的 ``code``
        # 是**上游**给出的错误码/原因码（与类属性 ``code`` 同名但实例覆盖），
        # ``finish_reason``/``block_reason`` 交由各适配器从响应体填充。
        if code:
            self.code = code
        self.finish_reason = finish_reason
        self.block_reason = block_reason
        # rev3.1：HTTP 200 的拒绝没有状态码，用 ``source`` 说明结构化证据来自响应体
        # 还是 AstrBot 运行态（native），分类器据此区分「无证据的 None」。
        self.source = source


class InvalidImageSize(ProviderError):
    """OpenAI Images 本地参数错误，未发出请求。"""

    code = "invalid_size"
    notice = "OpenAI 图片尺寸无效：请检查 size、aspect_ratio 或节点默认尺寸，使用正整数宽x高、正数比例或 auto。"

    def __init__(self):
        super().__init__(self.notice)


class ProviderTimeout(ProviderError):
    code = "provider_timeout"


class UnsupportedResponse(ProviderError):
    code = "unsupported_response"


class NoOutputError(UnsupportedResponse):
    """Provider 请求已完成，但响应中没有可用图片。

    v1.3.0 rev3：HTTP 200 的内容拒绝必须由适配器带**结构化** ``code`` /
    ``finish_reason`` / ``block_reason`` 抛出，拒绝分类器才认；否则一律 ``unknown``，
    绝不因为文本里出现 image 就降级。
    """

    code = "no_output"

    def __init__(
        self,
        message: str = "响应中没有可识别的图片",
        *,
        finish_reason: str = "",
        block_reason: str = "",
        code: str = "",
        status: int | None = None,
        source: str = "",
    ):
        super().__init__(
            message,
            code=code,
            finish_reason=finish_reason,
            block_reason=block_reason,
            status=status,
            source=source,
        )


class SendError(ImagoFusionFusionError):
    code = "send_failed"


class DuplicateImage(ImagoFusionFusionError):
    code = "duplicate_image"


class DuplicateRequest(ImagoFusionFusionError):
    """同一条用户消息重复调用绘图工具，或缺少消息 ID 时的同内容重复提交。"""

    code = "duplicate_request"

    def __init__(self, message: str = "刚刚已创建过相同画面，请稍后再试"):
        super().__init__(message)


class EnhanceError(Exception):
    """增强失败的分类错误；``kind`` 机器可读，``code`` 为百度 ``error_code``（可能为 0）。

    刻意不继承 :class:`ImagoFusionFusionError`：增强失败**不是**绘图失败，绝不能被
    ``main.py`` 的 ``task.errors`` 收下（否则用户会看到「部分图片绘制失败。」，
    任务状态也会被降级成 ``PARTIAL_SUCCESS``）。见 ``core/enhance_client.py`` 的降级语义。
    """

    def __init__(self, kind: str, detail: str = "", *, code: int = 0) -> None:
        super().__init__(detail or kind)
        self.kind = kind  # token | transient | input | permission | quota | config | unknown
        self.detail = detail
        self.code = code


class EnhanceSkipped(Exception):
    """本地预检判定「不增强」（不是失败）：``reason`` 见 ``core/enhance.plan()``。"""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail


class UpscaleError(Exception):
    """放大失败的分类错误；``kind`` 机器可读，``code`` 为百度 ``error_code``（可能为 0）。

    刻意**不复用** :class:`EnhanceError`（结构同构、类型独立）：放大与增强是两级独立
    链路，``except EnhanceError`` 误接放大异常（或反之）会让某一级的失败被当成另一级
    处理——例如把放大超时记进 ``task.runtime["enhance"]`` 的熔断标志里。同样刻意不
    继承 ``ImagoFusionFusionError``：放大失败**不是**绘图失败，绝不能被 ``main.py`` 的
    ``task.errors`` 收下（否则用户会看到「部分图片绘制失败。」，任务状态也会被降级成
    ``PARTIAL_SUCCESS``）。见 ``core/upscale_client.py`` 的降级语义。
    """

    def __init__(self, kind: str, detail: str = "", *, code: int = 0) -> None:
        super().__init__(detail or kind)
        self.kind = kind  # token | transient | input | permission | quota | config | unknown
        self.detail = detail
        self.code = code


class UpscaleSkipped(Exception):
    """本地预检判定「不放大」（不是失败）：``reason`` 见 ``core/upscale.plan()``。

    与 :class:`EnhanceSkipped` **互不继承**：两级跳过枚举不同（放大 7 条、增强 9 条），
    共用类型会让「跳过原因互相冒充」在运行期静默成立。
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail


def public_node_id(value: object) -> str:
    """节点配置 ID 只允许简单标识，绝不显示 URL、路径或任意异常正文。"""
    import re

    value = str(value or "")
    return value if re.fullmatch(r"[\w.-]{1,64}", value) else "未知节点"


_CREDENTIAL_HINTS = {
    "credential_binding_unregistered": "尚未登记，请先核实节点地址，再到插件管理台→节点重新填写凭据并保存该节点。",
    "credential_origin_changed": "节点地址或凭据归属已变，请核实地址并在插件管理台→节点重新填写凭据并保存。",
    "credential_binding_unreadable": "凭据归属记录不可读，请保留现场并从可信备份恢复归属记录。",
    "credential_binding_unpersisted": "凭据归属记录未能落盘，请检查插件数据目录写入权限并重新保存该节点。",
}


def credential_failure_text(rejected: list[tuple[str, str]]) -> str:
    if not rejected:
        return "当前没有可用节点：节点已停用或配置不完整，请检查插件管理台的节点配置。"
    parts = [f"节点 {public_node_id(node)}：{_CREDENTIAL_HINTS.get(reason, '凭据校验未通过，请检查节点配置。')}" for node, reason in rejected[:8]]
    return "当前没有可用节点：" + "；".join(parts)


def is_permanent_failure(exc: BaseException) -> bool:
    if isinstance(exc, (ConfigurationError, InvalidImageSize)):
        return True
    status = getattr(exc, "status", None)
    return isinstance(exc, ProviderError) and isinstance(status, int) and 400 <= status < 500 and status not in (408, 429)


def failure_notice(exc: BaseException, node: str = "", *, debug: bool = False) -> str:
    """只使用异常类型及结构化状态码生成公开文案，绝不拼接上游正文。"""
    if isinstance(exc, InvalidImageSize):
        return exc.notice
    label = f"节点 {public_node_id(node)}" if node else "绘图节点"
    status = getattr(exc, "status", None)
    if debug:
        if isinstance(exc, (TimeoutError, ProviderTimeout)) or status in (408, 504):
            return f"绘制失败：{label}请求超时，未在时限内收到可用结果。"
        if status == 429:
            return f"绘制失败：{label}被上游限流（HTTP 429），请稍后再试。"
        if type(status) is int and 500 <= status <= 599:
            return f"绘制失败：{label}上游服务异常（HTTP {status}）。"
        if isinstance(exc, ProviderError):
            if exc.code in ("model_not_found", "model_not_available", "native_provider_not_found"):
                return f"绘制失败：{label}找不到配置的模型或服务，请检查节点配置。"
            if status is None:
                finish = str(exc.finish_reason).upper()
                block = str(exc.block_reason).upper()
                if finish in ("SAFETY", "IMAGE_SAFETY", "CONTENT_FILTER") or block in (
                    "SAFETY", "IMAGE_SAFETY", "PROHIBITED_CONTENT",
                ):
                    return f"绘制失败：{label}被上游内容策略拒绝。"
                if isinstance(exc, NoOutputError):
                    return f"绘制失败：{label}未返回可用图片。"
                return f"绘制失败：{label}连接失败或未能完成请求，请检查后台诊断。"
    if isinstance(exc, ConfigurationError):
        return f"绘制失败：{label}配置不完整或不可用，请检查插件管理台的节点配置。"
    if isinstance(exc, ProviderError) and isinstance(status, int) and 400 <= status < 500 and status not in (408, 429):
        if status in (401, 403):
            reason = "鉴权失败或无权访问，请检查节点凭据和权限"
        elif status == 402:
            reason = "额度或账单不可用，请检查节点额度"
        elif status == 404:
            reason = "模型或接口不存在，请检查节点模型配置"
        else:
            reason = "请求被拒绝，请检查节点配置、模型和额度"
        return f"绘制失败：{label}{reason}。"
    return "绘制失败，请稍后再试。"


# 创建阶段允许透出的固定文案：前缀白名单（冒号结尾的条目允许后跟数字等参数，
# 如 "绘图额度不足: 3"、"不允许的附加参数: n"），不带冒号的只允许完全一致。
_ALLOWED_ERROR_MESSAGES = (
    "提示词不能为空",
    "未配置有效图片节点",
    "没有可用的绘图节点（全部停用或配置不完整）",
    "附加参数必须使用 --key value",
    "不允许的附加参数:",
    "当前 AstrBot 不支持 Persona 正式解析",
    "Persona 不存在或 prompt 为空",
    "任务准备超时",
    "引用消息图片无法获取",
    "插件正在关闭",
    "你当前无法使用绘图功能",
    "绘图额度不足:",
    "绘图额度不足：",
    "无法识别用户 ID",
    "用户 ID 无效",
    "额度不能小于 0",
    "请提供用户 ID 和额度整数",
    "额度必须是整数",
    "外观摘要不能为空",
    "请在同一条消息中附带图片",
    "刚刚已创建过相同画面，请稍后再试",
)

# 参考图/SSRF 相关的固定文案：必须与已知文案完全一致才透出，
# 防止拼接了 URL/路径/平台信息的变体被前缀误放行。
_REFERENCE_ERROR_MESSAGES = frozenset((
    "参考图重定向次数过多",
    "参考图重定向目标不安全",
    "参考图重定向缺少 Location",
    "参考图过大",
    "参考图无法获取",
    "远程响应不是图片",
    "base64 图片无效",
    "base64 图片格式无法识别",
    "data URL 无效",
    "data URL 图片格式无法识别",
    "本地参考图不存在",
    "本地参考图格式不支持",
    "图片格式或大小不符合要求",
    "不允许访问私网或本地地址",
    "无法解析远程主机",
    "只允许无内嵌凭据的 HTTP/HTTPS URL",
))


def safe_creation_error_message(exc: BaseException) -> str:
    """只向用户和主 LLM 返回任务创建阶段的可公开原因。"""
    from .security import redact

    message = redact(str(exc)).strip()
    if isinstance(exc, NoAvailableNodes):
        return message
    if isinstance(exc, (CharacterSelectionError, SummaryError)):
        return message if len(message) <= 300 else message[:299] + "…"
    for prefix in _ALLOWED_ERROR_MESSAGES:
        if message == prefix or (
            prefix.endswith((":", "：")) and message.startswith(prefix)
        ):
            return message
    if message in _REFERENCE_ERROR_MESSAGES:
        return message
    # “参考图 HTTP <3 位状态码>” 只含状态码，不包含 URL/路径/平台信息。
    if message.startswith("参考图 HTTP "):
        status = message[len("参考图 HTTP "):]
        if len(status) == 3 and status.isdigit():
            return message
    if isinstance(exc, (TypeError, ValueError, OverflowError)):
        return "任务参数无效"
    return "插件暂时无法创建任务"
