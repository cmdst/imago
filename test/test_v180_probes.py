"""Exercise model probes through Studio; no real providers or credentials."""
import base64
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from astrbot.api.provider import DecisionBooleanAnswer, DecisionProvider, Provider
from imago_fusion.integrations.web_api import PageAPI
from PIL import Image
from web_client import page_call


def _setup(*, native=False, image=True):
    provider = Mock(spec=DecisionProvider if native else Provider)
    provider.provider_config = {'modalities': ['image'] if image else ['text']}
    provider.meta.return_value = SimpleNamespace(id='probe')
    context = SimpleNamespace(
        provider_manager=SimpleNamespace(get_provider_by_id=AsyncMock(return_value=provider),
                                         get_using_provider_async=AsyncMock(return_value=provider)),
        decision=SimpleNamespace(ask=AsyncMock(return_value={'probe': DecisionBooleanAnswer(probability=0.99)})),
        llm_generate=AsyncMock(return_value=SimpleNamespace(completion_text='OK')),
    )
    api = PageAPI(SimpleNamespace(context=context))
    return context, lambda **body: page_call(api, 'POST', 'models/test', body)


@pytest.mark.parametrize('purpose', ['vision', 'review', 'decision'])
def test_recognize_random_grid_once_no_answer_in_text(purpose):
    ctx, call = _setup()

    def recognize(**kw):
        [image] = kw['image_urls']
        assert kw['request_max_retries'] == 1
        data = base64.b64decode(image.removeprefix('data:image/png;base64,'), validate=True)
        assert len(data) < 1024
        with Image.open(BytesIO(data)) as im:
            assert im.size == (96, 96)
            colors = {(255, 0, 0): '红', (0, 255, 0): '绿', (0, 0, 255): '蓝',
                      (255, 255, 0): '黄', (0, 0, 0): '黑', (255, 255, 255): '白'}
            answer = ''.join(colors[im.getpixel((x, y))] for y in (24, 72) for x in (24, 72))
        assert answer not in kw['prompt'] + kw['system_prompt']
        return SimpleNamespace(completion_text=answer)

    ctx.llm_generate.side_effect = recognize
    status, result = call(provider_id='probe', purpose=purpose, **({'mode': 'vision'} if purpose == 'decision' else {}))
    assert status == 200 and result['online'] and result['vision'] and result['elapsed_ms'] >= 0
    ctx.llm_generate.assert_awaited_once()


def test_text_wrong_vision_auth_and_invalid_requests():
    ctx, call = _setup()
    assert call(purpose='unknown', provider_id='probe')[0] == 400
    assert call(purpose='vision', provider_id='probe', prompt='abc')[0] == 400
    ctx.llm_generate.assert_not_awaited()
    _, result = call(purpose='optimizer', provider_id='probe')
    assert result['online'] and result['vision'] is None and not ctx.llm_generate.call_args.kwargs['image_urls']
    _, result = call(purpose='review', provider_id='', decision_provider_id='probe')
    assert result['online'] and result['vision'] is False
    error = RuntimeError('SYNTHETIC_KEY https://test.invalid')
    error.status_code = 401
    ctx.llm_generate.side_effect = error
    _, result = call(purpose='vision', provider_id='probe')
    assert not result['online'] and '401' in result['message'] and 'SYNTHETIC' not in str(result) and 'invalid' not in str(result)
    assert ctx.llm_generate.await_count == 3


def test_native_text_and_incompatible_vision_are_not_equivalent():
    ctx, call = _setup(native=True, image=False)
    _, text = call(purpose='decision', provider_id='', mode='tags')
    assert text['online'] and text['vision'] is None
    _, vision = call(purpose='decision', provider_id='probe', mode='vision')
    assert vision['vision'] is False
    ctx.decision.ask.assert_awaited_once()
    ctx.llm_generate.assert_not_awaited()
