"""Text-only reuse decision. Image bytes, filenames and session identity stay local."""
from __future__ import annotations

import asyncio
import json
import re
import time
import unicodedata
from collections.abc import Mapping

from ..core.config import load_config
from ..core.models import TaskStage
from ..core.prompt_rules import reuse_messages
from ..core.prompt_snapshot import (
    SENSITIVE_MARKER,
    configured_secrets,
    native_secrets,
    redact_snapshot_text,
)
from ..core.security import redact_debug, unique_object
from ..services.finished_library import FinishedLibrary, cast_aliases
from .reference_decision import _identifier, _score

# Check both the tool's normalized description and the triggering message: the main
# agent might paraphrase away a request for a *different* picture.
_NEW = re.compile(
    r'重[画畫绘繪拍做制来來]|重新|再(?:给我|帮我)?(?:来|画|拍|生成)|另(?:一|外)|新(?:的)?(?:一张|图|图片|姿势|衣服)'
    r'|(?:更?换|換|改|变|調整|调整|修改|替换).{0,10}(?:张|張|幅|个|個|件|套|种|姿|动作|衣|装|服|造型|表情|角度|构图|机位|背景|颜色|图|图像|画风|成)'
    r'|换装|換裝|修图|改图|图生图|重构|不要(?:复用|重复|旧图|原图|一样)|不一样|不同的'
    r'|新(?:画|畫|绘|拍|做|生成)|再出(?:一|个|张)|(?:别|別|请勿|不要|不用|禁止|拒绝|不许|不想).{0,6}(?:复用|重复|旧图|原图|之前的|上次的|用库|素材库)'
    r'|(?:draw|make|generate)(?:me)?a?new|donotreuse|dontreuse|redraw|regenerate|reroll|remix|another(?:one|image|picture)|different(?:pose|outfit|image)|change(?:the)?(?:pose|clothes|outfit)',
)
_THRESHOLD = .95
_LIMIT = 24
_REQUIRED = '只有已确认所有关键要求都高度匹配且无需新画、改图或换图时才可选用。信息不足或不确定一律不选。'
_OUTPUT = ('只返回 JSON 对象 {"index":候选整数编号,"score":0到1的数值}；无匹配返回 {"index":null,"score":0}。'
           'score 表示可直接发送的置信度，至少 0.95 才会使用。')


def requests_new_image(text: str) -> bool:
    text = unicodedata.normalize('NFKC', text).lower()
    return bool(_NEW.search(re.sub(r'[\s\W_]+', '', text)))


async def _decide(context, cfg, candidates, prompt):
    from astrbot.api.provider import (
        DecisionBooleanAnswer,
        DecisionBooleanQuestion,
        DecisionProvider,
        Provider,
    )

    provider_id = cfg.reference_decision.provider_id
    secrets = configured_secrets(cfg)
    chat = False
    if provider_id:
        if not _identifier(provider_id):
            return None
        provider = await context.provider_manager.get_provider_by_id(provider_id)
        if isinstance(provider, DecisionProvider):
            pass
        elif isinstance(provider, Provider):
            chat = True
        else:
            return None
        secrets.update(native_secrets(provider.provider_config))
    scene = redact_debug(redact_snapshot_text(prompt, secrets))
    if not scene.strip() or scene != prompt or SENSITIVE_MARKER.search(scene):
        return None  # Redacting part of a scene can change the requested subject.
    state = {'prompt': scene, 'cast': candidates[0]['cast'], 'candidates': [
        {'index': i, 'tags': row['tags'], 'note': row['note']} for i, row in enumerate(candidates)
    ]}
    if any(SENSITIVE_MARKER.search(value) or redact_snapshot_text(value, secrets, identifier=True) != value
           for value in state['cast']):
        return None
    if any(SENSITIVE_MARKER.search(value) or redact_snapshot_text(value, secrets) != value
           for row in candidates for value in (*row['tags'], row['note'])):
        return None
    system, data = reuse_messages(cfg, state, _REQUIRED + (_OUTPUT if chat else ''))
    if chat:
        reply = await context.llm_generate(chat_provider_id=provider_id, system_prompt=system, prompt=data,
                                           image_urls=[], request_max_retries=1)
        text = reply.completion_text
        if (not isinstance(text, str) or len(text) > 1024 or getattr(reply, 'is_chunk', False)
                or getattr(reply, 'tools_call_name', None) or getattr(reply, 'role', 'assistant') != 'assistant'):
            return None
        obj = json.loads(text, object_pairs_hook=unique_object)
        if not isinstance(obj, dict) or obj.keys() != {'index', 'score'}:
            return None
        index = obj['index']
        if type(index) is not int or not 0 <= index < len(candidates) or _score(obj['score']) < _THRESHOLD:
            return None
    else:
        # Questions carry trusted rules; the state contains only input data.
        batch = json.loads(data)
        questions = {f'image_{i}': DecisionBooleanQuestion(
            f'{system}\n候选 index={i} 的成图是否已高度匹配本轮要求，可原样直接发送？'
        ) for i in range(len(candidates))}
        answers = await context.decision.ask(questions, state=batch, provider_id=provider_id or None)
        if not isinstance(answers, Mapping) or answers.keys() != questions.keys():
            return None
        scores = []
        for name in questions:
            answer = answers[name]
            if not isinstance(answer, DecisionBooleanAnswer):
                return None
            scores.append(_score(answer.probability))
        if max(scores) < _THRESHOLD:
            return None
        index = scores.index(max(scores))
    return candidates[index]


async def try_reuse(plugin, task, cfg) -> bool:
    rt, request = task.runtime, task.request
    if (not cfg.finished_library.enable or task.kind not in ('draw', 'persona') or not task.umo
            or request.count != 1 or request.references or request.size or request.aspect_ratio or request.extra_params
            or rt.get('requested_thinking') or rt.get('new_image_required') or requests_new_image(request.prompt)
            or not 0 < len(request.prompt) <= 16000):
        return False
    started = time.monotonic()
    library = FinishedLibrary(plugin.store)
    try:
        async with asyncio.timeout(5):
            scope = library.scope(rt['route_identity'])
            aliases = cast_aliases(task, plugin.store)
            prompt = request.prompt.strip()
            if rt.get('requested_style'):
                prompt += '\n成像基准：' + rt['requested_style']
            seconds = cfg.finished_library.cooldown_seconds
            rows = await asyncio.to_thread(library.candidates, scope, aliases, seconds)
            if not rows:
                return False
            if len(rows) > _LIMIT:
                # Bounded local shortlist, then exactly one semantic decision. A
                # lexical overlap alone is never sufficient to send an image.
                rows.sort(key=lambda r: sum(len(t) for t in r['tags'] if t in prompt) +
                          len(set(r['note']) & set(prompt)), reverse=True)
            plugin.scheduler.set_stage(task, TaskStage.DECIDING_REFERENCES)
            chosen = await _decide(plugin.context, cfg, rows[:_LIMIT], prompt)
            if not chosen:
                return False
            revision = plugin.store.finished_revision
            result = await asyncio.to_thread(library.material, chosen)
            current = load_config(plugin.raw_config)
            if (current.finished_library != cfg.finished_library
                    or current.reference_decision.provider_id != cfg.reference_decision.provider_id):
                return False
            # No await between reserving and handing ownership to the task finalizer.
            if not library.reserve(scope, chosen, seconds, revision=revision):
                return False
    except Exception as exc:  # noqa: BLE001 - a broken decision provider must not disable drawing.
        plugin._debug('[ImagoFusion] 成图复用不可用，继续绘图 type=%s', type(exc).__name__)
        return False
    rt.update(finished_result=result, finished_hit=True, finished_reservation=(scope, chosen['digest'], seconds),
              outbound_original=request.prompt[:16000], diagnostic_secrets=configured_secrets(cfg),
              timeline=[{
                  'round': 1, 'trigger': 'finished_reuse', 'status': 'succeeded', 'node': '', 'model': '',
                  'reference_count': 0, 'prompt': '', 'feedback': '命中成图素材库，未请求绘图节点。',
                  'reviews': [], 'error_code': '', 'error': '', 'elapsed_seconds': round(time.monotonic() - started, 3),
              }])
    return True
