"""Single, bounded capability probe. No user input is forwarded to a model."""
from __future__ import annotations

import asyncio
import base64
import secrets
from io import BytesIO
from time import monotonic

from .image_review import _http_status
from .reference_decision import _identifier, _supports_image

_EXTRA = {'optimizer': '', 'vision': '', 'decision': 'mode', 'review': 'decision_provider_id'}
_COLORS = {'红': (255, 0, 0), '绿': (0, 255, 0), '蓝': (0, 0, 255),
           '黄': (255, 255, 0), '黑': (0, 0, 0), '白': (255, 255, 255)}


def _challenge():
    from PIL import Image

    image = Image.new('RGB', (96, 96))
    answer = ''.join(secrets.choice(tuple(_COLORS)) for _ in range(4))
    for i, color in enumerate(answer):
        x, y = (i % 2) * 48, (i // 2) * 48
        image.paste(_COLORS[color], (x, y, x + 48, y + 48))
    buffer = BytesIO()
    image.save(buffer, format='PNG')
    return answer, 'data:image/png;base64,' + base64.b64encode(buffer.getvalue()).decode('ascii')


async def _test(context, purpose, selected, visual):
    from astrbot.api.provider import (
        DecisionBooleanAnswer,
        DecisionBooleanQuestion,
        DecisionProvider,
        Provider,
        ProviderType,
    )

    manager = context.provider_manager
    if selected:
        model = await manager.get_provider_by_id(selected)
    elif purpose == 'vision':
        return False, '请先指定识图模型'
    else:
        kind = ProviderType.CHAT_COMPLETION if purpose == 'optimizer' else ProviderType.DECISION
        model = await manager.get_using_provider_async(kind)
        selected = model.meta().id if model else ''
    if not _identifier(selected) or not isinstance(model, (Provider, DecisionProvider)):
        return False, '模型未启用或不可用'
    if isinstance(model, DecisionProvider):
        if purpose == 'decision' and not visual:
            result = await context.decision.ask({'probe': DecisionBooleanQuestion('1 + 1 等于 2 吗？')},
                                                state={}, provider_id=selected)
            answer = result.get('probe')
            if isinstance(answer, DecisionBooleanAnswer) and 0.5 < answer.probability <= 1:
                return True, ''
            return False, '决策响应异常'
        if purpose != 'review' or not callable(getattr(model, 'text_chat', None)):
            return False, '此决策接口不支持当前用途，请选择对话模型'
    if visual and not _supports_image(model):
        return False, '模型未声明图片输入能力，请先检查宿主的模态设置'
    if visual:
        expected, image = _challenge()
        prompt = '按左上、右上、左下、右下顺序识别图中各格的颜色。每个区域从红、绿、蓝、黄、黑、白中选一字，允许重复。只返回四个汉字。'
    else:
        expected, prompt = 'OK', '只返回 OK'
    args = {'system_prompt': 'IMAGO probe. 按要求简短回答，不作解释。', 'prompt': prompt,
            'image_urls': [image] if visual else [], 'request_max_retries': 1}
    if isinstance(model, Provider):
        result = await context.llm_generate(chat_provider_id=selected, **args)
    else:
        result = await model.text_chat(**args)
    value = getattr(result, 'completion_text', None)
    if (getattr(result, 'role', 'assistant') != 'assistant' or getattr(result, 'is_chunk', False)
            or getattr(result, 'tools_call_name', None) or not isinstance(value, str) or not value.strip()):
        return False, '未收到有效答复'
    if value.strip().upper() != expected:
        return visual, '未正确识别测试图' if visual else '未按约定返回 OK'
    return True, ''


async def probe(context, body):
    purpose = body.get('purpose')
    if not isinstance(purpose, str) or purpose not in _EXTRA:
        raise ValueError
    allowed = {'purpose', 'provider_id'}
    if _EXTRA[purpose]:
        allowed.add(_EXTRA[purpose])
    if (body.keys() - allowed or 'provider_id' not in body or body.get('mode', 'tags') not in ('tags', 'vision')
            or any(v != '' and not _identifier(v) for k, v in body.items() if k.endswith('provider_id'))):
        raise ValueError
    selected = body['provider_id'] or body.get('decision_provider_id', '')
    visual = purpose in ('vision', 'review') or body.get('mode') == 'vision'
    start = monotonic()
    online = False
    try:
        async with asyncio.timeout(15):
            online, message = await _test(context, purpose, selected, visual)
    except TimeoutError:
        message = '测试超时（15 秒内未完成）'
    except Exception as exc:  # noqa: BLE001 - provider-specific errors expose only a validated HTTP status.
        status = _http_status(exc)
        reason = {401: '鉴权失败', 403: '没有权限', 429: '请求受限', 400: '请求不被支持'}.get(status, '请求失败')
        message = f'{reason}（HTTP {status}）' if status else '调用失败，请检查模型和连接设置'
    return {'online': online, 'elapsed_ms': round((monotonic() - start) * 1000),
            'vision': (online and not message) if visual else None, 'message': message}
