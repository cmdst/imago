from __future__ import annotations

import asyncio
import hashlib
import random
import time
import uuid
from contextlib import asynccontextmanager
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from aiohttp import ClientError as _AiohttpClientError

from ..core import credential_binding, diagnostics, smart_params, task_progress
from ..core.config import available_providers, matches_template
from ..core.errors import (
    ConfigurationError, InvalidImageSize, NoOutputError, ProviderError, ProviderTimeout,
    credential_failure_text, failure_notice, is_permanent_failure,
)
from ..core.models import (
    DEFAULT_FALLBACK_CAPTION_PROMPT,
    DrawTask,
    GenerationRequest,
    ImageInput,
    ImageResult,
    TaskStage,
    TaskState,
    deliverable_image_count,
)
from ..core import prompting
from ..core.prompting import (
    REFERENCE_RELATION_SUFFIX as REFERENCE_RELATION_SUFFIX,
    fallback_notice_text,
    fallback_text_prompt,
    reference_caption_user_prompt,
)
from ..core.prompt_snapshot import configured_secrets, format_snapshot, native_secrets, redact_snapshot_text
from ..core.references import CAPTION_MAX_IMAGES, bad_request_label, classify_rejection, parameter_verdict
from ..core.security import safe_label
from ..providers import ADAPTERS, NativeAdapter
from . import persona_store
from .reference_selection import public_decision


# -------------------------------------------- 文字降级常量（v1.4.3 唯一事实源 = prompting）
# 文案与拼装逻辑统一在 ``core.prompting``：``fallback_text_prompt`` 负责 A/B 合成，
# ``fallback_notice_text`` 按可归因原因取告知文案，``fallback_caption_system`` 负责
# 「自定义提示词 + 不可覆盖的安全规约」。这里只做**无逻辑再导出**，供 ``main.py`` 与
# 既有调用点按原名引用，不得再在本地演化出第二套文案。
FALLBACK_TEXT_HEADER = prompting.FALLBACK_TEXT_HEADER
FALLBACK_IDENTITY_HEADER = prompting.FALLBACK_IDENTITY_HEADER
FALLBACK_NOTICE_TEXT = prompting.FALLBACK_NOTICE_TEXT
#: 降级专用识图默认提示词（= ``core.models.DEFAULT_FALLBACK_CAPTION_PROMPT``，文本
#: 冻结）。空白 ``caption_prompt`` 落到这段；它**不是** ``optimizer_prompt``，B 腿
#: 与副脑都不读它。
FALLBACK_CAPTION_SYSTEM = DEFAULT_FALLBACK_CAPTION_PROMPT
# 收尾守卫：单次调用至少留 15 秒；进入文字阶段前要求 ``15 + 20`` 的余量
# （契约 §5.1：超时/取消要及时前进或终止）。
_TEXT_GUARD_SECONDS = 15.0
_TEXT_STAGE_MARGIN_SECONDS = 20.0

#: 成功记录里的模型标签口径（**不得**改成 "remote" / "actual" 之类的措辞）。
#:
#: ``astrbot_native`` 等节点把请求交给 AstrBot Provider，插件既看不到服务端最终
#: 用了哪个模型、也拿不到"回执"；插件唯一能证明的只有"调度器请求了哪个节点/模型"。
#: 因此清单与终态日志统一写 ``model_basis="dispatch"``，任何字段都不得把调度标签
#: 冒充远端实际模型（v1.4.2 冻结口径）。
SUCCESS_MODEL_BASIS = "dispatch"


# ------------------------------------------------- 逐腿参考图实发计划（v1.4.2 C-PERSONA）
# 值域封闭：每个 attempt 只能落进下面这些原因之一。**"原始池张数"与"实际送进
# adapter 的张数"是两件事**，历史日志把前者当后者（persona_refs 读上一次 attempt
# 的覆盖值）导致纯文字腿也被报成带着人格图，这里用不可变计划切断该错误来源。
REFERENCE_REASON_OK = "ok"
REFERENCE_REASON_UNLIMITED = "limit_unlimited"
REFERENCE_REASON_COVERS = "limit_covers_pool"
REFERENCE_REASON_TRIMMED = "limit_trimmed"
REFERENCE_REASON_EXHAUSTED = "limit_exhausted_by_explicit"
REFERENCE_REASON_LIBRARY_MISSING = "library_missing"
REFERENCE_REASON_LIBRARY_EMPTY = "library_empty"
REFERENCE_REASON_LIBRARY_ERROR = "library_error"
REFERENCE_REASON_NO_POOL = "no_persona_pool"
REFERENCE_REASON_TEXT_FALLBACK = "text_fallback"
#: 逐腿参考图计划的保留条数（manifest 侧同样有界投影）。
REFERENCE_PLAN_ENTRIES = 16

REFERENCE_REASONS = (
    REFERENCE_REASON_OK,
    REFERENCE_REASON_UNLIMITED,
    REFERENCE_REASON_COVERS,
    REFERENCE_REASON_TRIMMED,
    REFERENCE_REASON_EXHAUSTED,
    REFERENCE_REASON_LIBRARY_MISSING,
    REFERENCE_REASON_LIBRARY_EMPTY,
    REFERENCE_REASON_LIBRARY_ERROR,
    REFERENCE_REASON_NO_POOL,
    REFERENCE_REASON_TEXT_FALLBACK,
)


def _split_persona_groups(
    metadata: object, images: Sequence[ImageInput],
) -> list[tuple[str, Sequence[ImageInput]]]:
    """按有序角色计数切开平铺的实发素材；元数据失配时拒绝猜测归属。"""
    if not isinstance(metadata, list) or not metadata:
        raise ConfigurationError("合照参考图分组无效")
    groups = []
    start = 0
    for item in metadata:
        if not isinstance(item, tuple) or len(item) != 2:
            raise ConfigurationError("合照参考图分组无效")
        label, count = item
        if not isinstance(label, str) or not label.strip() or type(count) is not int or count < 0:
            raise ConfigurationError("合照参考图分组无效")
        end = start + count
        groups.append((label, images[start:end]))
        start = end
    if start != len(images):
        raise ConfigurationError("合照分组张数与参考图不一致")
    return groups


def _sample_persona_groups(
    groups: Sequence[tuple[str, Sequence[ImageInput]]], budget: int,
) -> tuple[list[ImageInput], tuple[tuple[str, int], ...]]:
    """名额逐轮分配，出站仍按组连续排列（组内图不足时不占下一组名额）。"""
    quotas = [0] * len(groups)
    remaining = min(budget, sum(len(images) for _, images in groups))
    while remaining > 0:
        for index, (_, images) in enumerate(groups):
            if remaining <= 0:
                break
            if quotas[index] < len(images):
                quotas[index] += 1
                remaining -= 1
    selected = []
    for (_, images), quota in zip(groups, quotas):
        if quota:
            selected.extend(images if quota == len(images) else random.sample(images, quota))
    sent = tuple((label, quota) for (label, _), quota in zip(groups, quotas))
    return selected, sent


@dataclass(frozen=True, slots=True)
class ReferencePlan:
    """一次 adapter 调用的参考图**实发**计划（不可变，逐腿记录用）。

    ``persona_pool`` 是采样前的可用候选数，``persona_sent`` 才是真的进
    ``adapter.generate`` 的张数 —— 观测字段只认后者，``reason`` 解释差在哪。
    """

    request: GenerationRequest
    explicit_count: int
    persona_count: int
    persona_pool: int
    persona_budget: int
    reference_limit: int
    reason: str
    library_status: str = ""
    # 内存传给文字腿作同节点归因；不进入 as_record/manifest（角色名不是诊断字段）。
    persona_groups: tuple[tuple[str, int], ...] = ()
    raw_reference_bytes: int = 0
    relation: str = ""
    decision: dict | None = None
    buckets: tuple[prompting.ReferenceBucket, ...] = ()
    external_uses: tuple[str, ...] = ()
    scene: str = ""  # final dynamic layer, never reconstructed from user history
    scene_parts: tuple[str, str] = ("", "")
    parameter_decision: dict | None = None

    def assignment(self, secrets, runtime=None) -> dict:
        rows = []
        for kind, name, first, last in self.buckets:
            row = {"kind": kind, "character": redact_snapshot_text(name, secrets)[:256], "first": first, "last": last}
            if kind == "external" and self.external_uses:
                row["uses"] = [redact_snapshot_text(note, secrets) for note in self.external_uses]
            rows.append(row)
        result = {
            "parameter_decision": dict(self.parameter_decision or {}),
            "reference_buckets": rows,
            "reference_relation": redact_snapshot_text(self.relation, secrets),
        }
        if runtime and runtime.get("companion_members"):
            changed = runtime.get("collage_outfits")
            status = "disabled"
            if runtime.get("optimizer_in_use"):
                status = "fallback" if runtime.get("optimizer_fallback") else "plain" if changed is None else "structured"
            sent = dict(self.persona_groups)
            result["collage"] = {
                "optimizer": status,
                "roles": [
                    {"name": redact_snapshot_text(name, secrets)[:256], "count": sent.get(name, 0),
                     "outfit_changed": name in changed if changed is not None else None}
                    for name, _ in runtime.get("persona_reference_groups", ())
                ],
            }
        return result

    @property
    def total(self) -> int:
        return len(self.request.references)

    def as_record(self, *, node: str, model: str, kind: str = "normal") -> dict:
        """投影成可写进 runtime/manifest 的**脱敏**观测记录（键固定、值有界）。"""
        return {
            "node": str(node or ""),
            "model": str(model or ""),
            "kind": str(kind or "normal"),
            "reference_limit": max(0, int(self.reference_limit)),
            "explicit_sent": max(0, int(self.explicit_count)),
            "persona_sent": max(0, int(self.persona_count)),
            **({"scene_sent": 1} if self.total > self.explicit_count + self.persona_count else {}),
            "persona_pool": max(0, int(self.persona_pool)),
            "persona_budget": max(0, int(self.persona_budget)),
            "library": str(self.library_status or ""),
            "reason": str(self.reason or ""),
        }


@dataclass(slots=True)
class _TextStageOutcome:
    """节点内纯文字阶段的结果：成功给 ``results``，文字失败给 ``error``。

    两者皆空表示门禁挡下或识图失败（调用方不追加告警，直接换下一个节点）。
    """

    results: list[ImageResult] | None = None
    error: BaseException | None = None


class _DynamicLimiter:
    """动态并发闸门；降低上限时不取消已运行任务。"""

    def __init__(self, limit_getter):
        self._limit_getter = limit_getter
        self._active = 0
        self._condition = asyncio.Condition()

    def _limit(self) -> int:
        return max(1, int(self._limit_getter()))

    @property
    def active(self) -> int:
        return self._active

    async def acquire(self) -> None:
        async with self._condition:
            while self._active >= self._limit():
                try:
                    await asyncio.wait_for(self._condition.wait(), timeout=0.1)
                except asyncio.TimeoutError:
                    # 配置对象可能由 AstrBot 管理页原地更新；轮询让“提高上限”
                    # 无需等待已有任务释放槽位即可生效。
                    pass
            self._active += 1

    async def release(self) -> None:
        async with self._condition:
            self._active = max(0, self._active - 1)
            self._condition.notify_all()

    @asynccontextmanager
    async def slot(self):
        await self.acquire()
        try:
            yield
        finally:
            await self.release()


class _ProxySession:
    """把 ``proxy`` 注入每次请求的 session 代理。

    节点级 ``enable_proxy`` 只影响 HTTP 直连节点：aiohttp 的 ``proxy`` 是**逐请求**
    参数，而 session 由插件共享，因此这里用一层极薄的包装把 ``get``/``post`` 的
    ``proxy`` 补上，而不是为每个节点新建 session（那会多出一份连接池生命周期，
    且节点配置在运行期随时可变）。``astrbot_native`` 节点不使用它——原生路由的
    代理由 AstrBot provider_source 自己决定。

    Attributes:
        session: 底层 aiohttp ``ClientSession``。
        proxy: 形如 ``http://127.0.0.1:7890`` 的出站代理；为空时原样直连。
    """

    def __init__(self, session: Any, proxy: str) -> None:
        self.session = session
        self.proxy = proxy

    def get(self, url: str, **kwargs: Any):
        """带代理的 GET；``kwargs`` 中的 ``proxy`` 优先（显式传入即不被覆盖）。"""
        kwargs.setdefault("proxy", self.proxy)
        return self.session.get(url, **kwargs)

    def post(self, url: str, **kwargs: Any):
        """带代理的 POST；``kwargs`` 中的 ``proxy`` 优先。"""
        kwargs.setdefault("proxy", self.proxy)
        return self.session.post(url, **kwargs)


class _SnapshotSession:
    """Observe POST after the HTTP adapter has built its wire payload."""

    def __init__(self, session, snapshot):
        self._session = session
        self._snapshot = snapshot

    def __getattr__(self, name):
        return getattr(self._session, name)

    def post(self, url, **kwargs):
        outgoing = self._session.post(url, **kwargs)
        self._snapshot()
        return outgoing


class TaskScheduler:
    def __init__(
        self,
        config_getter,
        session,
        runner: Callable[[DrawTask, list[ImageResult]], Awaitable[bool]],
        logger,
        debug=None,
        *,
        captioner=None,
        info=None,
        warn=None,
        bindings=None,
        prompt_log=None,
        safety_rewriter=None,
        size_advisor=None,
    ):
        self.config_getter = config_getter
        self.session = session
        self.runner = runner
        self.logger = logger
        self.debug = debug or (lambda *args, **kwargs: None)
        # v1.4.0：参考图被安全拒绝后的**识图摘要**由 main 侧执行（只有它持有
        # ``context.llm_generate``），调度器负责闸门、快照、额度与调用编排。
        # 签名：``captioner(task, config, prompt_text, images, *, timeout, max_chars) -> str``；
        # 返回空串表示识图失败，调用方据此判 ``vision_failed``，绝不伪造成功。
        self.captioner = captioner
        self.safety_rewriter = safety_rewriter
        self.size_advisor = size_advisor
        self.info = info or (lambda *args, **kwargs: None)
        self.warn = warn or (lambda *args, **kwargs: None)
        # 专用 INFO 接口不二次清洗已经脱敏的完整正文；保留旧调用方的 INFO hook 兼容。
        self.prompt_log = prompt_log or (lambda task, snapshot: self.info(task, "%s", snapshot))
        # v1.4.3（T8-F2）：凭据与目标主机的绑定。宿主管理页保存不走插件 WebAPI，
        # 所以"换域必须重填 Key"的保护必须落在**真正使用凭据之前**；绑定对象由
        # main 注入（持有 plugin_data 目录），缺失时退化为不干预。
        self.bindings = bindings
        self.accepting = True
        self.tasks: dict[str, tuple[DrawTask, asyncio.Task]] = {}
        self.recent: dict[str, tuple[DrawTask, float]] = {}
        self._limiter = _DynamicLimiter(
            lambda: self.config_getter().max_concurrent_tasks,
        )
        self._key_indices: dict[str, int] = {}

    def submit(self, task: DrawTask) -> str:
        if not self.accepting: raise RuntimeError("插件正在关闭")
        task.id = task.id or uuid.uuid4().hex
        now = time.monotonic()
        task.created_at = task.created_at or now
        task.runtime["queued_at"] = int(time.time() - max(0, now - task.created_at))
        task.updated_at = now
        task.state = TaskState.QUEUED
        task.stage = TaskStage.QUEUED
        handle = asyncio.create_task(self._execute(task), name=f"imago_fusion:{task.id}")
        self.tasks[task.id] = (task, handle)
        handle.add_done_callback(lambda _: self._archive(task.id))
        return task.id

    async def submit_and_wait(self, task: DrawTask) -> None:
        """Use the same bounded queue; HTTP disconnect does not cancel a paid task."""
        task_id = self.submit(task)
        await asyncio.shield(self.tasks[task_id][1])

    def _archive(self, task_id: str) -> None:
        item = self.tasks.pop(task_id, None)
        if not item:
            return
        task, _ = item
        if task.state != TaskState.CANCELLED:
            self.recent[task_id] = (task, time.monotonic() + 30.0)
        self._prune_recent()

    def _prune_recent(self) -> None:
        now = time.monotonic()
        for task_id, (_, expires_at) in list(self.recent.items()):
            if expires_at <= now:
                self.recent.pop(task_id, None)

    @staticmethod
    def _request_for_attempt(task: DrawTask, provider, cfg):
        """Build the request for one model attempt, sampling Persona references if configured.

        ``cfg`` 是调用方已解析好的 ``RuntimeConfig``（**必填、不给默认值**）：参考图关系
        声明的注入开关（``task_config.inject_reference_note``）就在里面。漏传必须炸，
        不许静默按 True/False 走 —— 这是 ``core/enhance.plan(*, remaining)`` 的同一条教训。

        v1.4.2：本方法保留为**纯请求**薄包装（既有静态签名/三个 ``current_*`` runtime
        键的语义不变）；需要"这一腿到底发了什么"的调用方改用
        :meth:`_plan_attempt_request` 拿 :class:`ReferencePlan`。
        """
        return TaskScheduler._plan_attempt_request(task, provider, cfg).request

    @staticmethod
    def _plan_attempt_request(task: DrawTask, provider, cfg) -> ReferencePlan:
        """Reserve first pins, uploads, remaining identities, then candidates; send in role blocks."""
        # v1.4.1 C-COMPRESS：主流程在 ``_prepare`` 末尾把"发往 provider 的副本"算好并
        # 放进 runtime（``send_references`` / ``send_persona_references``）。这里优先取
        # 副本；缺失时退回原图（例如压缩关闭、单元测试直接调本方法）。**不得**在这里
        # 现场压缩——同一任务多次 attempt 会重复解码，且违反"一次性"约束（§3.13）。
        original_explicit = task.request.references
        original_persona = task.runtime.get("persona_references", ()) or ()
        explicit_references = list(
            task.runtime["send_references"]
            if "send_references" in task.runtime
            else task.request.references
        )
        persona_references = list(
            task.runtime["send_persona_references"]
            if "send_persona_references" in task.runtime
            else (task.runtime.get("persona_references", []) or [])
        )
        library_status = str(task.runtime.get("persona_library_status", "") or "")
        limit = max(0, int(getattr(provider, "reference_image_limit", 0) or 0))
        collage = "persona_reference_groups" in task.runtime
        selection = task.runtime.get("reference_selection")
        reserved = len(selection.identity_order) if selection else 0
        if limit:
            first = selection.before_uploads if selection else 0
            explicit_references = explicit_references[:max(0, limit - first)]
        persona_budget = limit - len(explicit_references) if limit else len(persona_references)
        # Reserve capacity in priority order; the actual scene attachment is always last.
        free = max(0, persona_budget - reserved) if limit else None
        apply_scene = bool(selection and selection.include_scene(free))
        original_scene = task.runtime.get("scene_reference")
        scene = task.runtime.get("send_scene_reference", original_scene) if apply_scene else None
        if scene and limit:
            persona_budget -= 1
        persona_groups: tuple[tuple[str, int], ...] = ()
        decision = None
        outfits = set()
        if selection and (reserved or selection.mode != "off"):
            groups = task.runtime.get("persona_reference_groups")
            if collage:
                _split_persona_groups(groups, persona_references)  # validate counts before attributing roles
            sent, persona_groups = selection.allocate(len(persona_references), persona_budget, groups)
            selected_persona = [persona_references[i] for i in sent]
            outfits = {position for position, index in enumerate(sent) if index in selection.selected}
            decision = selection.snapshot(sent, scene_sent=apply_scene)
        else:
            # Unconfigured libraries keep their pre-1.6 sampling and collage rotation.
            if collage:
                groups = _split_persona_groups(task.runtime["persona_reference_groups"], persona_references)
                selected_persona, persona_groups = _sample_persona_groups(groups, persona_budget)
            elif limit > 0:
                selected_persona = random.sample(
                    persona_references, min(persona_budget, len(persona_references)),
                ) if persona_budget else []
            else:
                selected_persona = persona_references
            if selection:
                decision = selection.snapshot(range(len(selected_persona)), scene_sent=apply_scene)
        # 实发原因：只解释"人格图为什么不是全量"，绝不把池大小当实发张数。
        # ``persona_pool`` 报的是**可读池**（原始张数，`_prepare` 落盘的那个），
        # 不是本次采样集合的大小：压缩去重可能让副本比原图少，"池"若跟着副本变
        # 就等于拿实发冒充实有。采样/裁剪判定仍以真正参与采样的集合为准。
        readable_pool = task.runtime.get("persona_reference_pool")
        persona_pool = int(readable_pool) if isinstance(readable_pool, int) and readable_pool >= 0 else len(persona_references)
        if decision and decision["truncated"]:
            reason = REFERENCE_REASON_TRIMMED
        elif not persona_references:
            if library_status == "missing":
                reason = REFERENCE_REASON_LIBRARY_MISSING
            elif library_status == "empty":
                reason = REFERENCE_REASON_LIBRARY_EMPTY
            elif library_status == "error":
                reason = REFERENCE_REASON_LIBRARY_ERROR
            else:
                reason = REFERENCE_REASON_NO_POOL
        elif limit == 0:
            reason = REFERENCE_REASON_UNLIMITED
        elif persona_budget <= 0:
            reason = REFERENCE_REASON_EXHAUSTED
        elif len(selected_persona) < len(persona_references):
            reason = REFERENCE_REASON_TRIMMED
        else:
            reason = REFERENCE_REASON_COVERS
        references = [*explicit_references, *selected_persona]
        if scene:
            references.append(scene)
        groups = persona_groups or (("", len(selected_persona)),)
        buckets = prompting.reference_buckets(len(explicit_references), groups, outfits, bool(scene))
        # After a safety rewrite never re-introduce the discarded text on a
        # subsequent model. Rebuild only this model's reference assignment.
        prompt = task.runtime.get("safe_scene") or task.request.prompt
        dynamic = task.runtime.get("safe_scene") or task.runtime.get("current_scene") or prompt
        pos = prompt.rfind(dynamic)
        if pos < 0:
            dynamic, pos = prompt, 0
        hint = task.runtime.get("scene_hint") if apply_scene else ""
        if hint:
            prompt += "\n\n" + prompting.SCENE_HINT_PREFIX + hint
        # External attachments retain upload order and may be shortened to a prefix per node.
        uses = task.runtime.get("external_uses", ())[:len(explicit_references)]
        relation = prompting.assignment_suffix(
            buckets, uses, collage_outfits=task.runtime.get("collage_outfits"),
        ) if cfg.inject_reference_note else ""
        if relation and not prompt.endswith("\n\n" + relation):
            prompt = f"{prompt}\n\n{relation}"
        task.runtime["current_explicit_reference_count"] = len(explicit_references)
        task.runtime["current_persona_reference_count"] = len(selected_persona)
        task.runtime["current_reference_count"] = len(references)
        task.runtime["current_reference_reason"] = reason
        raw_reference_bytes = 0
        request, parameters = smart_params.plan_parameters(task, provider, cfg, references=references)
        if task.kind == "playground":
            originals = {id(send): raw for send, raw in zip(explicit_references, original_explicit)}
            originals.update({id(send): raw for send, raw in zip(persona_references, original_persona)})
            if scene:
                originals[id(scene)] = original_scene
            raw_reference_bytes = sum(len(originals.get(id(image), image).data) for image in references)
        return ReferencePlan(
            request=replace(request, prompt=prompt),
            parameter_decision=parameters,
            explicit_count=len(explicit_references),
            persona_count=len(selected_persona),
            persona_pool=persona_pool,
            persona_budget=persona_budget,
            reference_limit=limit,
            reason=reason,
            library_status=library_status,
            persona_groups=persona_groups,
            raw_reference_bytes=raw_reference_bytes,
            relation=relation,
            decision=decision, buckets=buckets, external_uses=uses,
            scene=dynamic, scene_parts=(prompt[:pos], prompt[pos + len(dynamic):]),
        )

    @staticmethod
    def set_stage(task: DrawTask, stage: TaskStage) -> None:
        task.stage = stage
        task.updated_at = time.monotonic()

    def query(self, *, umo: str, owner_user_id: str, bot_instance_id: str) -> list[DrawTask]:
        self._prune_recent()
        values = [task for task, _ in self.tasks.values()]
        values.extend(task for task, _ in self.recent.values())
        return [
            task for task in values
            if task.umo == umo
            and task.owner_user_id == owner_user_id
            and task.bot_instance_id == bot_instance_id
        ]

    async def _execute(self, task: DrawTask) -> None:
        config = self.config_getter()
        scope = None
        try:
            remaining = config.generation_timeout - max(0.0, time.monotonic() - task.created_at)
            if remaining <= 0:
                raise asyncio.TimeoutError
            self.debug(
                task,
                "task=%s 开始执行 kind=%s timeout=%.0fs queued=%.1fs request_count=%d",
                task.id[:8], task.kind, remaining,
                max(0.0, time.monotonic() - task.created_at),
                task.request.count,
            )
            scope = asyncio.timeout(remaining)
            async with scope:
                async with self._limiter.slot():
                    task.state = TaskState.RUNNING
                    self.set_stage(task, TaskStage.PREPARING_REFERENCES)
                    prepare = task.runtime.get("prepare")
                    if prepare:
                        await prepare(task)
                    if "finished_result" in task.runtime:
                        results = [task.runtime.pop("finished_result")]
                    else:
                        self.set_stage(task, TaskStage.REQUESTING_PROVIDER)
                        results = await self._generate(task)
                    task.runtime["provider_output_count"] = 0 if task.runtime.get("finished_hit") else len(results)
                    if len(results) < task.request.count:
                        task.errors.append(f"missing_results:{task.request.count - len(results)}")
                    task.runtime["runner_started"] = True
                    outcome = await self.runner(task, results)
                    generation_success = self._record_outcome(task, outcome, results)
                    sent = bool(getattr(outcome, "success", outcome))
                    if not generation_success:
                        task.state = TaskState.NO_OUTPUT
                    elif sent:
                        task.state = TaskState.SUCCEEDED if not task.errors else TaskState.PARTIAL_SUCCESS
                    else:
                        task.state = TaskState.DELIVERY_FAILED
                        error = str(getattr(outcome, "error", "") or "")
                        if error:
                            task.errors.append(f"delivery:{error}")
        except asyncio.TimeoutError as exc:
            # v1.4.1 C-TIMEOUT：只有**任务总预算真的到期**才是 TIMED_OUT。准备/投递/
            # 节点适配器内部抛出的 TimeoutError 不是总超时，必须按普通失败结算
            # （否则"节点超时"会伪装成"总超时"：契约 §5.1 / §5.3）。
            if not self._deadline_expired(task, config, scope):
                self._record_failure(task, exc)
                if not task.runtime.get("runner_started"):
                    await self._send_terminal_notice(task)
                return
            self._record_task_timeout(task, config)
            # 超时时若主发送流程尚未完成（runner 未运行，或已运行但平台发送没
            # 走完且没有成功投递记录），补发一次超时通知：配文/发送把预算耗尽时
            # 用户不应静默收不到任何消息。runner 已完成主发送（_finish_task 已置
            # runner_send_completed）则不再补发，避免平台已收到主消息又被终态
            # 通知重复打扰。_send_terminal_notice 会以空结果重跑 _finish_task
            # （预算已尽的失败通知路径，配文会因 remaining 不足直接跳过，不会
            # 再次拖超时）。
            delivery_success = bool(
                task.runtime.get("image_delivery_success", False)
                or task.runtime.get("notification_delivery_success", False)
            )
            send_completed = bool(task.runtime.get("runner_send_completed", False))
            if not send_completed and (
                not task.runtime.get("runner_started") or not delivery_success
            ):
                await self._send_terminal_notice(task)
        except asyncio.CancelledError:
            task.state = TaskState.CANCELLED
            raise
        except Exception as exc:
            self._record_failure(task, exc)
            if not task.runtime.get("runner_started"):
                await self._send_terminal_notice(task)
        finally:
            task.runtime.pop("_deadline_attempt", None)
            task.runtime.pop("review_plan", None)
            self.set_stage(task, TaskStage.FINISHED)
            finalize = task.runtime.get("finalize")
            if finalize:
                try:
                    value = finalize(task)
                    if asyncio.iscoroutine(value):
                        await value
                except Exception as exc:
                    task.errors.append(f"finalize:{type(exc).__name__}")

    def _record_success(
        self,
        task: DrawTask,
        attempt,
        model: str,
        *,
        mode: str,
        route: dict | None = None,
        plan_seq: int | None = None,
    ) -> dict[str, Any]:
        """记录**唯一**最终成功 attempt 的调度事实（清单与终态 INFO 的同源锚点）。

        只有"适配器真的返回了图"的调用点才允许走到这里：失败/无结果/取消/超时
        一概不写。因此 ``task.runtime["succeeded"]`` 存在即证明**生成侧**成功，
        任务整体是否成功仍由 state 与投递事实决定（物化失败/全回吐/投递失败时
        状态不是 succeeded）。

        Args:
            task: 当前任务；记录写进 ``task.runtime["succeeded"]``。
            attempt: 胜出的 attempt 配置（节点 id 与 ``api_type`` 从这里取）。
            model: 胜出的模型名（同节点备用模型时与 ``attempt.model`` 不同）。
            mode: ``"normal"`` 或 ``"text_fallback"``。
            route: ``_generate`` 里算出的调度位置事实（route/node_index/
                node_count/model_index/model_attempts）；缺省时不写这些键，绝不猜。
            plan_seq: 这次胜出调用对应逐腿记录的 ``seq``（任务内本地标识）。写进
                ``runtime["succeeded_reference_plan_seq"]``，供 finalizer 把"胜出腿"
                与真实 reference plan 关联 —— 里头的节点/模型是**显示标签**（截到
                64 字符），长模型名会与逐腿记录逐字不等，按标签匹配会漏掉挤占提示
                （t17 R2-06）。该键不进 ``succeeded``（不进清单/INFO），不改变任何
                脱敏长度。

        Returns:
            写进 runtime 的那份记录（有界、脱敏、不含身份原文与提示词）。
        """
        record: dict[str, Any] = {
            "provider_id": safe_label(getattr(attempt, "id", ""), 64),
            "model": safe_label(model, 64),
            "mode": str(mode),
            "api_type": safe_label(getattr(attempt, "api_type", ""), 32),
            # 明确标注"这是调度器请求的节点/模型"，不是远端实际使用的模型。
            "model_basis": SUCCESS_MODEL_BASIS,
        }
        if isinstance(route, dict):
            label = safe_label(route.get("route"), 16)
            if label:
                record["route"] = label
            for key in ("node_index", "node_count", "model_index", "model_attempts"):
                value = route.get(key)
                if isinstance(value, int) and not isinstance(value, bool):
                    record[key] = max(0, value)
        task.runtime["succeeded"] = record
        if isinstance(plan_seq, int) and not isinstance(plan_seq, bool) and plan_seq > 0:
            # 任务内本地标识：finalizer 据此定位"胜出腿"那条逐腿记录，不依赖
            # 可能被截断/碰撞的显示标签（R2-06）。只写 runtime，不进清单/INFO。
            task.runtime["succeeded_reference_plan_seq"] = plan_seq
        return record

    @staticmethod
    def _record_outcome(task: DrawTask, outcome, results: list[ImageResult]) -> bool:
        value = getattr(outcome, "generation_success", None)
        generation_success = bool(results) if value is None else bool(value)
        usable = getattr(outcome, "usable_output_count", None)
        usable_output_count = len(results) if usable is None and generation_success else int(usable or 0)
        delivery_kind = str(
            getattr(outcome, "delivery_kind", "")
            or ("image" if generation_success else "notification")
        )
        task.runtime["generation_success"] = generation_success
        task.runtime["usable_output_count"] = max(0, usable_output_count)
        prefix = {
            "image": "image_delivery", "playground": "playground_delivery",
        }.get(delivery_kind, "notification_delivery")
        success = bool(getattr(outcome, "success", outcome))
        error = str(getattr(outcome, "error", "") or "")
        dispatched = getattr(outcome, "dispatched_image_count", None)
        if dispatched is not None:
            dispatched_images = max(0, int(dispatched or 0))
            task.runtime[f"{prefix}_dispatched_images"] = dispatched_images
            if delivery_kind == "image" and success and dispatched_images <= 0:
                # 图片任务只发出文字/没有图：适配器虽然被调用过，但没有图片派发，
                # 不得记送图成功（这条是「派发」，不是成员实际收件）。
                success = False
                error = error or "NoImageDispatched"
        task.runtime[f"{prefix}_attempted"] = True
        task.runtime[f"{prefix}_success"] = success
        task.runtime[f"{prefix}_error"] = error
        task.runtime[f"{prefix}_side_effects_started"] = bool(
            getattr(outcome, "side_effects_started", False)
        )
        task.runtime[f"{prefix}_side_send_started"] = bool(
            getattr(outcome, "side_send_started", False)
        )
        task.runtime[f"{prefix}_side_send_error"] = str(
            getattr(outcome, "side_send_error", "") or ""
        )
        if not generation_success and results and "no_usable_outputs" not in task.errors:
            task.errors.append("no_usable_outputs")
        return generation_success

    async def _send_terminal_notice(self, task: DrawTask) -> None:
        if task.kind == "playground":
            return
        task.runtime["runner_started"] = True
        try:
            async with asyncio.timeout(15):
                outcome = await self.runner(task, [])
            self._record_outcome(task, outcome, [])
            if not bool(getattr(outcome, "success", outcome)):
                error = str(getattr(outcome, "error", "") or "")
                task.errors.append(f"terminal_notice:{error or 'SendFailed'}")
        except Exception as exc:
            task.errors.append(f"terminal_notice:{type(exc).__name__}")

    @staticmethod
    def _deadline_expired(task: DrawTask, config, scope) -> bool:
        """任务总预算是否**真的**到期（不把内部 TimeoutError 误判成总超时）。

        判据只有三条硬事实：外层 ``asyncio.timeout`` 自己过期、预算非正、或者按
        ``created_at`` 算出的真实耗时已经走满预算。**不看阶段、不看人为标志位**：
        准备参考图/配文/发送阶段抛出的 TimeoutError 属于内部异常，按普通失败结算。
        """
        try:
            if scope is not None and scope.expired():
                return True
        except Exception:  # pragma: no cover - 旧版 asyncio 没有 expired()
            pass
        budget = float(getattr(config, "generation_timeout", 0) or 0)
        if budget <= 0:
            return True
        elapsed = max(0.0, time.monotonic() - float(task.created_at or time.monotonic()))
        return elapsed >= budget

    def _record_task_timeout(self, task: DrawTask, config) -> None:
        """TIMED_OUT 的统一结算：状态 + 非空 errors + 可诊断的余量事实（§5.4）。"""
        task.state = TaskState.TIMED_OUT
        rows = task.runtime.get("timeline")
        if rows and rows[-1]["status"] == "cancelled":
            rows[-1].update(status="timed_out", error_code="task_budget", error="任务总时限已到。")
        task.runtime.setdefault("generation_success", False)
        task.runtime.setdefault("usable_output_count", 0)
        # 总超时压过此前任何节点错误，供任务诊断读取。
        task.runtime["last_provider_error"] = "任务超时"
        budget = float(getattr(config, "generation_timeout", 0) or 0)
        elapsed = max(0.0, time.monotonic() - float(task.created_at or time.monotonic()))
        task.runtime.setdefault("timeout_kind", "task_budget")
        task.runtime["timeout_budget"] = budget
        task.runtime["timeout_elapsed"] = round(elapsed, 1)
        # 契约 §5.4：FAILED/TIMED_OUT/DELIVERY_FAILED 的 errors 必须非空；这里只加**一条**
        # 与 v1.4.0 兼容的稳定标记，避免同一任务被同一原因刷屏。
        if "timeout" not in task.errors:
            task.errors.append("timeout")
        facts = task.runtime.pop("_deadline_attempt", None)
        if facts is None:
            facts = {
                "provider_id": "", "model": "", "phase": diagnostics.PHASE_UNKNOWN,
                "elapsed": elapsed, "up_bytes": None, "status": None,
                "cause_type": "TimeoutError",
            }
        self._record_attempt_timeout(task, facts, kind="task_budget", budget=budget)
        self._append_timeout_markers(task)

    @staticmethod
    def _append_timeout_markers(task: DrawTask) -> None:
        """失败终态只保留脱敏的尝试归因；成功回退不污染 errors。"""
        entries = task.runtime.get("timeouts")
        if not isinstance(entries, list):
            return
        for entry in entries[-4:]:
            budget = entry["timeout"]
            limit = "unknown" if budget is None else f"{budget:g}s"
            marker = (
                f"ProviderTimeout node={entry['node']} timeout={limit} "
                f"kind={entry['timeout_kind']} cause={entry['cause_type']}"
            )
            if marker not in task.errors:
                task.errors.append(marker)

    def _record_attempt_timeout(
        self, task: DrawTask, entry: dict, *, kind: str, budget: float | None,
    ) -> None:
        diagnostic = diagnostics.record(
            task, **entry, timeout=budget, timeout_kind=kind,
            error_type="TimeoutError" if kind == "task_budget" else "ProviderTimeout",
        )
        if kind != "task_budget":
            entries = task.runtime.setdefault("timeouts", [])
            entries.append({
                "node": diagnostic["provider_id"],
                **{key: diagnostic[key] for key in (
                    "model", "timeout", "elapsed", "timeout_kind", "cause_type", "phase", "up_bytes", "status",
                )},
            })
            del entries[:-6]
        label = {
            "task_budget": "任务总超时",
            "node_budget": "节点超时",
            "text_stage_budget": "节点文字阶段超时",
            "session_connect": "共享会话连接超时",
            "unknown": "适配器内部超时（来源未知）",
        }[kind]
        limit = "unknown" if budget is None else f"{budget:g}s"
        self.info(
            task, "%s node=%s model=%s timeout=%s elapsed=%.2fs kind=%s cause=%s phase=%s up_bytes=%s status=%s",
            label, diagnostic["provider_id"], diagnostic["model"], limit, diagnostic["elapsed"],
            kind, diagnostic["cause_type"], diagnostic["phase"], diagnostic["up_bytes"], diagnostic["status"],
        )

    @staticmethod
    def _timeout_facts(attempt, trace, exc: BaseException) -> dict:
        # 不保留异常对象、异常消息或 trace 参数（可能含 URL、头或正文）。
        return {
            "provider_id": safe_label(attempt.id) or "unknown",
            "model": safe_label(attempt.model),
            "phase": trace.phase(exc),
            "elapsed": trace.elapsed,
            "up_bytes": trace.up_bytes if trace.chunks else None,
            "status": trace.response_status,
            "cause_type": diagnostics.exception_type(exc),
        }

    def _snapshot_for_attempt(self, task, attempt, plan: ReferencePlan, config):
        observed = False

        def observe(prompt: str = plan.request.prompt, native_provider=None) -> None:
            nonlocal observed
            observed = True
            try:
                capture = task.runtime.get("playground_capture")
                secrets = configured_secrets(config) | task.runtime.get("playground_secrets", set())
                model = attempt.model
                if native_provider is not None:
                    secrets.update(native_secrets(getattr(native_provider, "provider_config", None)))
                    get_model = getattr(native_provider, "get_model", None)
                    if callable(get_model):
                        try:
                            model = get_model() or model
                        except Exception:
                            pass
                task.runtime["diagnostic_secrets"] = secrets
                task.runtime["outbound_prompt"] = redact_snapshot_text(prompt, secrets)[:64000]
                if task.runtime.get("timeline"):
                    task.runtime["timeline"][-1].update(
                        prompt=task.runtime["outbound_prompt"],
                        node=redact_snapshot_text(attempt.id, secrets, identifier=True)[:128],
                        model=redact_snapshot_text(str(model), secrets, identifier=True)[:256],
                    )
                task.runtime["outbound_original"] = redact_snapshot_text(
                    task.runtime.get("original_user_prompt", ""), secrets,
                )[:16000]
                task.runtime["outbound_references"] = (plan.request.references, plan.explicit_count)
                task.runtime["outbound_assignment"] = plan.assignment(secrets, task.runtime)
                task.runtime["outbound_decision"] = public_decision(plan.decision, secrets)
                if capture:
                    capture(prompt, attempt, model, secrets, plan)
                if config.debug_mode:
                    groups = plan.persona_groups or ((task.persona_id, plan.persona_count),)
                    snapshot = format_snapshot(
                        task_id=task.id, node=attempt.id, model=model, protocol=attempt.api_type,
                        prompt=prompt, explicit_count=plan.explicit_count,
                        persona_groups=groups, secrets=secrets,
                        scene_count=plan.total - plan.explicit_count - plan.persona_count,
                    )
                    self.prompt_log(task, snapshot)
            except Exception:  # 观测失败不得改变绘图流程，更不能回退打印原始正文。
                return

        def ensure_observed() -> None:
            if not observed:
                observe()

        return observe, ensure_observed

    async def _call_attempt(self, task, attempt, adapter, plan, key, config, trace, *,
                            deadline, budget, budget_kind="node_budget", trigger="", feedback=""):
        """One bounded canvas exception, independent of scene softening and model fallback."""
        clock = min(deadline, time.monotonic() + budget) if budget_kind == "text_stage_budget" else deadline
        try:
            return await self._call_once(task, attempt, adapter, plan, key, config, trace,
                                         deadline=deadline, budget=budget, budget_kind=budget_kind,
                                         trigger=trigger, feedback=feedback)
        except ProviderError as exc:
            verdict = self._attempt_verdict(exc, attempt)
            field = smart_params.size_parameter(exc, verdict)
            if not field or task.runtime.get("size_recovery"):
                raise
            # Lock the whole task before awaiting advice. Neither an unchanged value nor
            # a failure of the new attempt may enter the other retry/fallback trees.
            task.runtime["size_recovery"] = True
            reason = self._public_attempt_failure(exc, verdict)[1]
            state = smart_params.repair_state(attempt, plan.parameter_decision or {}, field, reason)
            if not state:
                task_progress.explain_fallback(task, "没有可安全替换的实发尺寸，未重发")
                raise
            text_stage = budget_kind == "text_stage_budget"
            guard = _TEXT_GUARD_SECONDS if text_stage else 0.0
            if (text_stage and not task.runtime.get("text_slots_left")) or clock - time.monotonic() <= guard:
                task_progress.explain_fallback(task, "尺寸恢复次数或时间不足，未重发")
                raise
            reply = ""
            if (self.size_advisor and config.optimizer_enabled and not task.runtime.get("playground_dry_run")
                    and (task.kind != "playground" or (task.runtime.get("playground_optimizer") and config.optimizer_provider_id))):
                self.set_stage(task, TaskStage.REWRITING)
                try:
                    system, prompt = smart_params.repair_messages(config, state)
                    async with asyncio.timeout(min(20.0, budget, clock - time.monotonic() - guard)):
                        reply = await self.size_advisor(task, system, prompt)
                except Exception as advisor_error:  # noqa: BLE001 - SDK failures use the same local candidates as disabled advice.
                    self.debug(task, "task=%s 尺寸建议不可用，改用本地候选 type=%s", task.id[:8], type(advisor_error).__name__)
            retry = smart_params.repair_plan(plan, attempt, state, reply)
            if retry is None:
                task_progress.explain_fallback(task, "尺寸恢复未得到不同的合法值，未重发")
                raise
            if not self.accepting or task.state == TaskState.CANCELLED:
                raise asyncio.CancelledError
            if time.monotonic() >= deadline:
                raise TimeoutError() from None
            if clock - time.monotonic() <= guard:
                task_progress.explain_fallback(task, "尺寸恢复时间不足，未重发")
                raise
            if self.bindings is not None and not self.bindings.check(attempt)[0]:
                task_progress.explain_fallback(task, "凭据绑定已变更，未重发")
                raise
            if text_stage:
                info = self._fallback_info(task)
                info["text_attempts"] += 1
                info["extra_attempts"] = task.runtime["text_attempts"] = info["text_attempts"]
                task.runtime["text_slots_left"] -= 1
            self.set_stage(task, TaskStage.RETRYING_TEXT if text_stage else TaskStage.REQUESTING_PROVIDER)
            note = retry.parameter_decision["note"]
            task_progress.explain_fallback(task, note)
            retry_adapter = ADAPTERS[attempt.api_type](attempt)
            self._record_reference_plan(task, retry, node=attempt.id, model=attempt.model, kind="size_recovery")
            retry_trace = diagnostics.AttemptTrace().begin()
            token = diagnostics.push(retry_trace)
            try:
                return await self._call_once(task, attempt, retry_adapter, retry, key, config, retry_trace,
                                             deadline=deadline, budget=min(budget, clock - time.monotonic()),
                                             budget_kind=budget_kind, trigger="size_recovery", feedback=note)
            except Exception as retry_error:
                task_progress.explain_fallback(task, "尺寸恢复失败，已停止重试")
                if isinstance(retry_error, _AiohttpClientError):
                    raise ProviderError("连接绘图节点失败", source="transport") from None
                raise
            finally:
                diagnostics.pop(token)

    async def _call_once(self, task, attempt, adapter, plan, key, config, trace, *,
                         deadline, budget, budget_kind, trigger, feedback):
        """One row per adapter invocation. A failure before POST has no wire prompt."""
        row = task_progress.begin(task, attempt, plan, config, trigger, feedback)
        try:
            results = await self._dispatch(task, attempt, adapter, plan, key, config, trace,
                                           deadline=deadline, budget=budget, budget_kind=budget_kind)
            if not deliverable_image_count(results):
                raise NoOutputError("适配器未返回可用的图片")
        except asyncio.CancelledError:
            task_progress.end(task, row, "cancelled", "cancelled", "已取消")
            raise
        except Exception as exc:
            if isinstance(exc, ProviderError):
                verdict = self._attempt_verdict(exc, attempt)
                code, reason = self._public_attempt_failure(exc, verdict)
            elif isinstance(exc, TimeoutError):
                code, reason = "task_budget", "任务总时限已到。"
            elif isinstance(exc, _AiohttpClientError):
                code, reason = "network_error", "连接绘图节点失败。"
            else:
                code, reason = "provider_error", "节点请求失败。"
            task.runtime["attempt_failure"] = (code, reason)
            timed_out = isinstance(exc, (ProviderTimeout, TimeoutError))
            task_progress.end(task, row, "timed_out" if timed_out else "failed", code, reason)
            raise
        task_progress.end(task, row, "succeeded")
        task.runtime["review_plan"] = (attempt, plan)
        return results

    async def _dispatch(
        self, task, attempt, adapter, plan: ReferencePlan, key, config, trace, *,
        deadline: float, budget: float, budget_kind: str = "node_budget",
    ):
        """保留兼容的 ProviderTimeout 回退语义，但预算只归给实际到期的一层。"""
        scope = asyncio.timeout(budget)
        try:
            async with scope:
                proxy_url = config.proxy_url
                session = (
                    _ProxySession(self.session, proxy_url)
                    if attempt.enable_proxy and proxy_url else self.session
                )
                capture = task.runtime.get("playground_capture")
                observe, ensure_observed = self._snapshot_for_attempt(task, attempt, plan, config)
                if isinstance(adapter, NativeAdapter):
                    adapter.prompt_snapshot = observe
                else:
                    # Reuse the real transport boundary; do not inspect JSON, auth or multipart.
                    session = _SnapshotSession(session, observe)
                result = await adapter.generate(session, plan.request, key)
                if capture and result:
                    ensure_observed()
                return result
        except asyncio.CancelledError as exc:
            # 外层总时钟或用户取消都会先表现为取消。只留脱敏事实，交给外层确证；
            # 用户取消绝不变成超时，也不触发下一腿。
            task.runtime["_deadline_attempt"] = self._timeout_facts(attempt, trace, exc)
            raise
        except (TimeoutError, ProviderError) as exc:
            # 有些适配器保留结构化 HTTP 失败，底层超时在显式 cause 上；不解析异常文本。
            if isinstance(exc, ProviderError) and isinstance(exc.__cause__, TimeoutError):
                cause = exc.__cause__
            elif isinstance(exc, (TimeoutError, ProviderTimeout)):
                cause = exc
            else:
                raise
            entry = self._timeout_facts(attempt, trace, cause)
            if entry["status"] is None and isinstance(exc, ProviderError):
                status = exc.status
                if type(status) is int and 100 <= status <= 599:
                    entry["status"] = status
            if time.monotonic() >= deadline:
                task.runtime["_deadline_attempt"] = entry
                raise TimeoutError() from None
            if scope.expired():
                kind, limit = budget_kind, budget
            elif trace.connect_timeout(cause):
                kind = "session_connect"
                limit = getattr(getattr(self.session, "timeout", None), "connect", None)
            else:
                kind, limit = "unknown", None
            self._record_attempt_timeout(task, entry, kind=kind, budget=limit)
            if isinstance(exc, ProviderError) and not isinstance(exc, ProviderTimeout):
                raise  # 保留 HTTP 状态和原有的永久失败、拒绝及回退判定。
            raise ProviderTimeout(f"绘图请求超时 kind={kind}", status=entry["status"]) from None
        finally:
            self._record_adapter_subcalls(task, adapter)

    @staticmethod
    def _attempt_verdict(exc, attempt):
        verdict = classify_rejection(exc, api_type=attempt.api_type, model=attempt.model)
        verdict = parameter_verdict(exc, verdict)
        field = smart_params.size_parameter(exc, verdict)
        if field and not verdict.parameter:
            return replace(verdict, kind="unknown", convertible=False, evidence="param", parameter=field)
        return verdict

    @staticmethod
    def _public_attempt_failure(exc, verdict) -> tuple[str, str]:
        # Never serialize the remote body, arbitrary code, headers or exception string.
        if isinstance(exc, InvalidImageSize):
            return exc.code, exc.notice
        status = getattr(exc, "status", None)
        code = str(status) if type(status) is int and 400 <= status <= 599 else ""
        if status == 400:
            label = bad_request_label(exc)
            if verdict.parameter:
                return code, f"上游拒绝了参数 {verdict.parameter}（{label}），请检查取值及模型支持范围。"
            summary = {
                "image_invalid": "上游拒绝了参考图参数",
                "image_unsupported": "该节点不接受附件图片",
                "safety": "上游内容安全策略拒绝了本次请求",
                "text_rejected": "上游拒绝了提示词",
            }.get(verdict.kind, "上游拒绝了请求参数")
            return code, f"{summary}（{label}）。"
        if verdict.kind == "safety":
            return (code or "content_policy", "上游内容安全策略拒绝了本次请求。")
        if not code and verdict.convertible:
            return verdict.kind, "上游拒绝了参考图。"
        if not code:
            code = ("provider_timeout" if isinstance(exc, ProviderTimeout) else
                    "no_output" if isinstance(exc, NoOutputError) else
                    "network_error" if getattr(exc, "source", "") == "transport" else "provider_error")
        return code, failure_notice(exc, debug=True)

    async def _attempt_with_softening(self, task, attempt, adapter, plan, key, config, trace, *,
                                      deadline, budget, budget_kind="node_budget", trigger="", feedback=""):
        start = time.monotonic()
        try:
            return await self._call_attempt(task, attempt, adapter, plan, key, config, trace,
                                            deadline=deadline, budget=budget, budget_kind=budget_kind,
                                            trigger=trigger, feedback=feedback)
        except ProviderError as exc:
            if task.runtime.get("size_recovery"):
                raise
            verdict = self._attempt_verdict(exc, attempt)
            code, reason = self._public_attempt_failure(exc, verdict)
            task.runtime["attempt_failure"] = (code, reason)
            status = getattr(exc, "status", None)
            if verdict.parameter:
                task_progress.explain_fallback(task, "参数错误，改写提示词无效，未重发")
                raise
            # A same-image rewrite used to replace an actionable attachment rejection
            # with its *second* exception (e.g. 503), preventing text conversion.
            fb = config.reference_fallback
            if plan.total and self._conversion_verdict(verdict):
                if fb.enable and fb.max_retries_per_node > 0:
                    raise
                task_progress.explain_fallback(task, "未启用参考图文字降级或次数为零")
            elif verdict.kind == "safety":
                task_progress.explain_fallback(task, "内容安全拒绝，仅允许移除风险内容后重写")
            elif plan.total and status == 400:
                task_progress.explain_fallback(task, "未能归因到参考图，不转文字")
            # A transport/timeout/429/5xx must never enter the optimizer, even if its
            # response contains policy-looking strings. Keep the task-wide budget and cap.
            if (self.safety_rewriter is None or not config.optimizer_enabled
                    or task.runtime.get("safety_rewrite_attempted")
                    or (task.kind == "playground" and not task.runtime.get("playground_optimizer"))
                    or isinstance(exc, ProviderTimeout) or getattr(exc, "source", "") == "transport"
                    or isinstance(exc.__cause__, (TimeoutError, OSError, _AiohttpClientError))
                    or status in (408, 429) or (type(status) is int and status >= 500)
                    or (status != 400 and verdict.kind != "safety")):
                raise
            rewrite_deadline = deadline
            if trigger == "text_fallback":
                if task.runtime["text_slots_left"] < 1:
                    task_progress.explain_fallback(task, "本节点文字重试次数已用完")
                    raise
                rewrite_deadline = min(deadline, start + budget)
            remaining = rewrite_deadline - time.monotonic()
            if remaining <= 0 or task.state == TaskState.CANCELLED:
                raise
            self.set_stage(task, TaskStage.REWRITING)
            task.runtime["safety_rewrite_attempted"] = True
            number = task.runtime.get("reference_plan_seq", 1)
            clean = task.runtime.get("outbound_prompt") or redact_snapshot_text(plan.request.prompt, configured_secrets(config))
            # Keep the relationship statement out of the rewrite: it is reattached
            # verbatim, and the retry uses the same model, key and reference images.
            if plan.relation:
                clean = clean.removesuffix("\n\n" + redact_snapshot_text(plan.relation, configured_secrets(config)))
            try:
                async with asyncio.timeout(min(20.0, budget, remaining)):
                    revised = await self.safety_rewriter(task, clean, attempt=number, error_code=code, reason=reason)
            except Exception:
                revised = ""
            if not isinstance(revised, str) or not revised.strip() or revised.strip() == clean.strip():
                task_progress.explain_fallback(task, "副脑未返回可用的新场景，未重发")
                raise
            if trigger == "text_fallback":
                if rewrite_deadline - time.monotonic() <= _TEXT_GUARD_SECONDS:
                    task_progress.explain_fallback(task, "budget")
                    raise
                info = self._fallback_info(task)
                info["text_attempts"] += 1
                info["extra_attempts"] = task.runtime["text_attempts"] = info["text_attempts"]
                task.runtime["text_slots_left"] -= 1
            if time.monotonic() >= deadline:
                raise TimeoutError() from None
            prompt = revised.strip()[:16000]
            task.runtime["safe_scene"] = prompt
            self.set_stage(task, TaskStage.RETRYING_TEXT if trigger == "text_fallback" else TaskStage.REQUESTING_PROVIDER)
            if plan.relation:
                prompt += "\n\n" + plan.relation
            retry = replace(plan, request=replace(plan.request, prompt=prompt), scene=revised.strip()[:16000],
                            scene_parts=("", "\n\n" + plan.relation if plan.relation else ""))
            self._record_reference_plan(task, retry, node=attempt.id, model=attempt.model, kind="safety_rewrite")
            retry_trace = diagnostics.AttemptTrace().begin()
            token = diagnostics.push(retry_trace)
            try:
                return await self._call_attempt(task, attempt, ADAPTERS[attempt.api_type](attempt), retry, key,
                                                config, retry_trace, deadline=deadline,
                                                budget=min(budget, max(0, rewrite_deadline - time.monotonic())),
                                                budget_kind=budget_kind, trigger="safety_rewrite",
                                                feedback=f"{reason} 副脑已改写场景。")
            except ProviderError as retry_error:
                retry_verdict = self._attempt_verdict(retry_error, attempt)
                task.runtime["attempt_failure"] = self._public_attempt_failure(retry_error, retry_verdict)
                raise
            finally:
                diagnostics.pop(token)

    def _record_failure(self, task: DrawTask, exc: BaseException) -> None:
        """普通失败结算（异常路径的唯一入口，TIMED_OUT 不走这里）。"""
        task.errors.append(type(exc).__name__)
        # 不把上游正文留下来：HTTP 或原生 Provider 可能在错误里回显凭据和请求体。
        task.runtime["last_provider_error"] = diagnostics.exception_type(exc)
        known_notice = task.runtime.get("no_nodes_notice") or task.runtime.get("permanent_failure_notice")
        node = task.runtime.get("failure_node_id", "")
        task.runtime["failure_notice"] = known_notice or failure_notice(exc, node)
        task.runtime["debug_failure_notice"] = known_notice or failure_notice(exc, node, debug=True)
        # 节点超时是"有事实可查"的失败原因，和异常类型一起进 errors。
        self._append_timeout_markers(task)
        if task.runtime.get("generation_success"):
            task.state = TaskState.DELIVERY_FAILED
        elif isinstance(exc, NoOutputError):
            task.state = TaskState.NO_OUTPUT
        elif task.runtime.get("output_processing_completed"):
            task.state = TaskState.NO_OUTPUT
        else:
            task.state = TaskState.FAILED
        task.runtime.setdefault("generation_success", False)
        task.runtime.setdefault("usable_output_count", 0)

    @staticmethod
    def _record_adapter_subcalls(task: DrawTask, adapter) -> None:
        """把适配器内部子请求数累加进 runtime（仅原生节点会 >0）。"""
        subcalls = int(getattr(adapter, "subcalls", 0) or 0)
        if subcalls:
            task.runtime["native_subcalls"] = int(task.runtime.get("native_subcalls", 0) or 0) + subcalls

    @staticmethod
    def _record_reference_plan(
        task: DrawTask,
        plan: ReferencePlan,
        *,
        node: str,
        model: str,
        kind: str = "normal",
        route: dict | None = None,
    ) -> dict:
        """逐腿记录"这一腿实际发了什么参考图"（有界、脱敏、可还原全局腿序）。

        记录的是**插件交给 adapter 的入参事实**，不是远端收件、也不是可用池大小。
        ``persona_library_status`` 一起带上，便于把"没有图"和"有图没发"分开看。

        v1.4.2 rev3.2（t11 R1-12）：**只在真正要调用 ``adapter.generate`` 之前**记录。
        适配器构造失败、门禁提前返回、被取消的腿都不产生记录 —— 逐腿清单不得把
        "没进 generate 的腿"冒充实发。每条记录带``seq``（任务级单调，从 1 起）与
        调度位置（主/后备、节点/模型序号），裁切到最近 ``REFERENCE_PLAN_ENTRIES``
        条时把丢弃条数累计到 ``reference_plans_dropped``，因此 ``seq`` 仍是原始全局
        腿序、首条 ``seq`` 恒等于 ``dropped+1``，范围可读且不歧义。
        """
        records = task.runtime.get("reference_plans")
        if not isinstance(records, list):
            records = task.runtime["reference_plans"] = []
        seq = int(task.runtime.get("reference_plan_seq", 0) or 0) + 1
        task.runtime["reference_plan_seq"] = seq
        record = plan.as_record(node=node, model=model, kind=kind)
        record["seq"] = seq
        record["library"] = str(
            plan.library_status or task.runtime.get("persona_library_status", "") or ""
        )
        if isinstance(route, dict):
            # 调度位置事实（主/后备、第几个节点/模型）由调用方现算后传进来，
            # 不在这里按事后配置重猜。缺省时留空，读侧用 ``.get`` 兼容。
            record["route"] = str(route.get("route", "") or "")
            record["node_index"] = int(route.get("node_index", 0) or 0)
            record["node_count"] = int(route.get("node_count", 0) or 0)
            record["model_index"] = int(route.get("model_index", 0) or 0)
            record["model_attempts"] = int(route.get("model_attempts", 0) or 0)
        records.append(record)
        overflow = len(records) - REFERENCE_PLAN_ENTRIES
        if overflow > 0:
            del records[:overflow]
            task.runtime["reference_plans_dropped"] = (
                int(task.runtime.get("reference_plans_dropped", 0) or 0) + overflow
            )
        return record

    def _record_rejection(self, task: DrawTask, verdict, attempt, *, status=None) -> None:
        """记录首个非 ``unknown`` 的拒绝事件（只做排障留痕）。

        v1.4.0：降级作用域改成**节点内**——调用点直接持有本次失败的 ``attempt`` 与
        ``attempt_request``（见 ``_text_stage``），因此 v1.3.0 的 ``fallback_locked`` /
        ``fallback_request`` 两个跨节点内存副本整体删除：它们会让后续节点复用上一个
        节点的 prompt/key，并造成"任务级首次拒绝锁"，正是本版要消除的缺陷。
        """
        if verdict.kind == "unknown":
            return
        runtime = task.runtime
        if "reference_rejection" not in runtime:
            # 判据仍读取原 verdict；这里只保留判据来源类别，不持久化上游任意字段值。
            evidence = str(verdict.evidence or "").partition(":")[0]
            if evidence not in {"code", "finish", "block", "source", "status", "transport", "structured", "text", "param"}:
                evidence = "unknown"
            runtime["reference_rejection"] = {
                "provider_id": attempt.id,
                "model": attempt.model,
                "api_type": attempt.api_type,
                "status": status if type(status) is int and 100 <= status <= 599 else None,
                "kind": verdict.kind,
                "convertible": bool(verdict.convertible),
                "evidence": evidence,
                "reason": verdict.kind,
            }

    @staticmethod
    def _conversion_verdict(verdict) -> bool:
        """v1.4.3 唯一触发判据：**可归因到附件、且允许转文字**的拒绝。

        * ``convertible`` 只由判定器在 ``image_unsupported`` / ``image_invalid`` 上给出
          （``core.references.classify_rejection``），并要求带 ``evidence``；
        * ``safety`` / ``text_rejected`` / ``unknown`` 一律不转文字 —— 明确的整次内容
          政策拒绝、鉴权/限流、5xx、超时与传输故障都不能用文字绕开（契约 §5.2）。
        """
        if not bool(getattr(verdict, "convertible", False)):
            return False
        return bool(str(getattr(verdict, "evidence", "") or "").strip())

    @staticmethod
    def _fallback_info(task: DrawTask) -> dict:
        """``task.runtime["reference_fallback"]`` 台账（§8.2 冻结形状，节点内累计）。"""
        info = task.runtime.get("reference_fallback")
        if not isinstance(info, dict):
            info = {}
            task.runtime["reference_fallback"] = info
        info.setdefault("attempted", False)
        info.setdefault("mode", "text")
        info.setdefault("vision_calls", 0)
        info.setdefault("text_attempts", 0)
        # E1：保留 v1.3.0 字段名 ``extra_attempts``，语义=累计纯文字调用数。
        info.setdefault("extra_attempts", 0)
        info.setdefault("reason", "")
        info.setdefault("nodes", [])
        info.setdefault("notice", "")
        return info

    def _fallback_node(
        self,
        task: DrawTask,
        provider_id: str,
        model: str,
        *,
        outcome: str,
        reason: str,
        vision_calls: int,
        text_attempts: int,
        caption_chars: int,
        kind: str = "unknown",
    ) -> None:
        """给本节点记一条降级留痕；``outcome != "skipped"`` 表示真的进过文字阶段。

        ``kind`` 是**判定器给出的拒绝类别**（``image_unsupported`` / ``image_invalid``
        等），只作为可解释性字段，绝不回填成 ``safety`` 冒充内容政策拒绝。
        """
        info = self._fallback_info(task)
        info["reason"] = reason
        task_progress.explain_fallback(task, reason)
        info["nodes"].append(
            {
                "node": provider_id,
                "model": model,
                "kind": str(kind or "unknown"),
                "vision_calls": int(vision_calls),
                "text_attempts": int(text_attempts),
                "caption_chars": int(caption_chars),
                "outcome": outcome,
                "reason": reason,
            }
        )
        if outcome == "skipped":
            self.debug(
                task,
                "task=%s 参考图文字降级 跳过 reason=%s node=%s",
                task.id[:8], reason, provider_id,
            )
            return
        info["attempted"] = True
        info["mode"] = "text"
        self.info(
            task,
            "task=%s 参考图文字降级 结束 node=%s model=%s outcome=%s text_attempts=%d vision_calls=%d",
            task.id[:8], provider_id, model, outcome, int(text_attempts), int(vision_calls),
        )

    def _fallback_skip(self, task, provider_id, model, reason, *, kind="unknown") -> None:
        """门禁挡下：只留痕（``outcome=skipped``），不产生任何调用。"""
        self._fallback_node(
            task,
            provider_id,
            model,
            outcome="skipped",
            reason=reason,
            vision_calls=0,
            text_attempts=0,
            caption_chars=0,
            kind=kind,
        )

    @staticmethod
    def _fallback_a_images(rejected_request, explicit_count: int) -> list:
        """A 腿允许识图的图集：**只有真正随本轮请求提交的显式用户参考图**。

        ``explicit_count`` 来自 ``ReferencePlan``（用户图实发张数）；人设图与未入选的
        图池一律不进 A 腿，顺序与角色沿用原请求切片。任一选中图缺字节时返回空列表
        —— 缺字节属于"没有可用证据"，不猜、不重读、不发起视觉调用（契约 §5.2）。
        """
        references = list(getattr(rejected_request, "references", ()) or ())
        try:
            count = int(explicit_count)
        except (TypeError, ValueError):
            count = 0
        if count <= 0 or count > len(references):
            return []
        selected = references[:count]
        for image in selected:
            if not (getattr(image, "data", b"") or b""):
                return []
        return selected[:CAPTION_MAX_IMAGES]

    @staticmethod
    def _fallback_identity_text(
        task: DrawTask, persona_count: int, persona_groups: Sequence[tuple[str, int]],
    ) -> str:
        """B 腿只用预验证身份，且只描述本节点随请求发送的角色。"""
        if persona_count <= 0:
            return ""
        if "persona_reference_groups" not in task.runtime:
            return persona_store.verified_identity_text(task)
        verified = task.runtime.get("collage_identities")
        if not isinstance(verified, tuple):
            return ""
        selected_names = {name for name, count in persona_groups if count > 0}
        selected = []
        for item in verified:
            if not isinstance(item, tuple) or len(item) != 2:
                continue
            name, text = item
            if isinstance(name, str) and name in selected_names and isinstance(text, str) and text.strip():
                selected.append((name, text))
        return prompting.collage_identity_text(selected)

    @staticmethod
    def _caption_digest(images) -> str:
        """A 腿输入的稳定摘要：同一批图在任务内只识图一次（换节点也不重复花钱）。"""
        digest = hashlib.sha256()
        for image in images:
            digest.update(hashlib.sha256(getattr(image, "data", b"") or b"").digest())
            digest.update(str(getattr(image, "mime_type", "") or "").encode("utf-8"))
        return digest.hexdigest()

    @staticmethod
    def _text_failure_retryable(exc) -> bool:
        """纯文字腿失败后是否值得再花一次额度（``text_quota`` 是**总次数**）。

        只有"这次调用根本没走完"的故障值得重试：超时、5xx、传输层失败。内容政策、
        鉴权、限流、参数类失败重试只会撞同一面墙，因此立即结束本节点文字阶段，
        让下一个节点重新带原图尝试（不绕过供应商策略）。
        """
        if isinstance(exc, (asyncio.TimeoutError, ProviderTimeout)):
            return True
        if str(getattr(exc, "source", "") or "") == "transport":
            return True
        status = getattr(exc, "status", None)
        return isinstance(status, int) and status >= 500

    async def _text_stage(
        self,
        task: DrawTask,
        config,
        attempt,
        rejected_request,
        verdict,
        *,
        status,
        deadline: float,
        text_quota: int,
        route: dict | None = None,
        explicit_count: int = 0,
        persona_count: int = 0,
        persona_groups: Sequence[tuple[str, int]] = (),
        parameter_decision: dict | None = None,
        stage_deadline: float | None = None,
    ) -> _TextStageOutcome:
        """单节点内的**一次**纯文字请求（v1.4.3 契约 §5）。

        证据只有两条本地来源：

        * **A**：专用提示词（``caption_prompt`` + 不可覆盖的安全规约）对**实际提交的
          显式用户参考图**做**一次**识图；同一批图在任务内复用缓存，不重复调用。
        * **B**：``_prepare`` 写入并已校验的静态身份文本（单人 ``character_identity``，
          合照 ``collage_identities`` 与本腿实发角色的交集），无需模型调用。

        两者合成一段纯文字 prompt（``references=()``、无关系声明、无上一轮图片指令），
        每节点最多 ``text_quota`` 次真实生成调用，全程共用一个 ``deadline``。返回
        ``results`` 表示拿到图；``error`` 表示文字腿失败；皆空表示门禁挡下。

        v1.4.3（复核 ②）：本阶段有**两个**时钟，用途不同，不能互换：

        * ``stage_deadline``：节点内降级的唯一预算起点，由调用方一次算好
          （``min(任务剩余, 节点单次可用时长, 配置的非零阶段时长)``）。识图与之后
          **每一次**纯文字尝试都读它，任何一次尝试都不重置、不延长；
        * ``deadline``：任务总预算，只用来判定"这次超时是不是任务级超时"（该抛还是
          包装成 ``ProviderTimeout``），绝不拿来放宽或收紧阶段预算。

        B 腿（静态身份文本）只在**人设图真的随本轮请求发出去**时才成立；没发人设图
        却拿身份文本冒充 B，会把"用户图被拒"说成"人设图被拒"，并凭空多花一次调用。
        """
        fb = getattr(config, "reference_fallback", None)
        provider_id = attempt.id
        model = attempt.model
        kind = str(getattr(verdict, "kind", "") or "")
        if fb is None or not getattr(fb, "enable", False) or text_quota < 1:
            # 关闭态：连 ``runtime["reference_fallback"]`` 都不建——零识图、零文字、
            # 零日志、零费用。因此这里不能走 ``_fallback_skip``。
            return _TextStageOutcome()
        if task.state == TaskState.CANCELLED:
            # 取消必须停止整个任务：异常向外传播，由 ``_execute`` 落 CANCELLED。
            raise asyncio.CancelledError()
        self.set_stage(task, TaskStage.RETRYING_TEXT)
        # Use the isolated dynamic layer, never a composed persona prompt. Old
        # direct callers that predate _prepare only have original_user_prompt.
        base_prompt = str(task.runtime.get("safe_scene") or task.runtime.get("current_scene")
                          or task.runtime.get("original_user_prompt") or "")
        if not base_prompt.strip():
            self._fallback_skip(task, provider_id, model, "prompt_unrebuildable", kind=kind)
            return _TextStageOutcome()
        # 两个时钟（复核 ②）：``clock`` 是节点内降级阶段的唯一预算，视觉与全部
        # 文字尝试共享、不逐次重置；``deadline`` 只判"是不是任务级超时"。
        clock = float(stage_deadline) if stage_deadline is not None else float(deadline)
        remaining = clock - time.monotonic()
        if remaining <= 0.0:
            # 阶段预算已经用光：连识图都不发（必然被切断的请求只会计费不产出）。
            # 15s 保护线只约束**纯文字**调用（见下面文字循环），识图有自己的
            # ``vision_budget``，两者不共用一个阈值。
            self._fallback_skip(task, provider_id, model, "budget", kind=kind)
            return _TextStageOutcome()
        # 实际提交的显式用户图（未入选的图池、人设图都在切片外）。
        explicit_sources = list(getattr(rejected_request, "references", ()) or ())[
            : max(0, int(explicit_count))
        ]
        # B 腿只在**人设图真的随本轮请求发出去**时才成立：静态身份文本描述的就是
        # 本轮已提交的那张人设图。没发人设图却拿身份文本当 B，既会把"用户图被拒"
        # 误说成"人设图被拒"，也会让本节点凭空多一次纯文字调用（§5.1 归因要求）。
        persona_sent = max(0, int(persona_count))
        identity = self._fallback_identity_text(task, persona_sent, persona_groups)
        if not explicit_sources and not identity:
            # 两类附件都没真正发出去，或人设图发了但身份文本不可用：这次拒绝无法
            # 归因到"我们的附件"，一律不转文字。
            reason = "no_identity_text" if persona_sent > 0 else "no_explicit_references"
            self._fallback_skip(task, provider_id, model, reason, kind=kind)
            return _TextStageOutcome()
        images = self._fallback_a_images(rejected_request, explicit_count)
        info = self._fallback_info(task)
        vision_provider_id = str(getattr(config, "vision_provider_id", "") or "").strip()
        vision_timeout = float(getattr(fb, "timeout_seconds", 0) or 0)
        if vision_timeout <= 0:
            # 0 = 继承节点超时；仍不得越过节点/任务剩余时钟（下面按余量夹断）。
            vision_timeout = float(getattr(attempt, "timeout", 0) or 0)
        # 配置里给了时间也不许超出节点与任务剩余时钟：按剩余余量夹断；一点余量都
        # 没有就不发（绝不发一个必然被切断的视觉请求）。
        vision_budget = max(
            0.0,
            min(max(0.0, vision_timeout), clock - time.monotonic()),
        )
        a_skip = ""
        if not explicit_sources:
            # 本轮只发了人设图（或根本没发图）：A 腿没有可描述的显式用户图。这是
            # "没有输入"而不是"读不出来"，与缺字节分开记账，日志不冒充解码失败。
            a_skip = "no_explicit_references"
        elif not images:
            # 选中图缺字节/不可读：没有可用证据，不猜、不重读、不发视觉请求。
            a_skip = "no_image_bytes"
        elif not vision_provider_id or self.captioner is None:
            a_skip = "no_vision_provider"
        elif vision_budget <= 0.0:
            a_skip = "budget"
        if a_skip:
            info["a_reason"] = a_skip
        # v1.4.3（T8-F1）：任务级**额度**在真正发起识图时占用（见下），与"同组
        # 成功后可复用说明"分开记账。没有安全输入（缺显式图/缺字节/没配视觉）
        # 一律不占额度、也不降级；额度已被占用后换组不再识图。
        if a_skip and not identity:
            # 既没有可描述的图、也没有已校验的身份文本：不降级、不猜（§5.1）。
            self._fallback_skip(task, provider_id, model, a_skip, kind=kind)
            return _TextStageOutcome()
        self.info(
            task,
            "task=%s 参考图文字降级 触发 node=%s model=%s kind=%s status=%s a=%d b=%d",
            task.id[:8], provider_id, model, kind, status, len(images), 1 if identity else 0,
        )
        caption = ""
        if not a_skip:
            digest = self._caption_digest(images)
            cached = info.get("caption_cache")
            if isinstance(cached, dict) and str(cached.get("digest") or "") == digest:
                # 同一批图已经识过：直接复用，零新增视觉调用（含换节点重试）。
                # 这是"可复用说明"，与下面的额度占用是两件事。
                caption = str(cached.get("text") or "").strip()
                info["caption_reused"] = int(info.get("caption_reused", 0) or 0) + 1
            elif info.get("vision_attempted"):
                # v1.4.3（T8-F1）：任务级视觉名额只有一次，**失败也已占用**；
                # 换了实发组也不能再识一次，更不能把别组的旧说明套过来。
                info["a_reason"] = "vision_exhausted"
                a_skip = "vision_exhausted"
            else:
                # 名额在**真正发起**时占用：后面的失败/超时都不退还（付费事实），
                # 但缺输入的分支走不到这里，所以不会空耗。
                info["vision_attempted"] = True
                info["vision_calls"] = int(info.get("vision_calls", 0) or 0) + 1
                # 同一时钟的两种用法：识图的**上限**是阶段余量，但一旦余量够大就
                # 先扣掉纯文字尝试的 15s 保护线，避免识图把整段预算吃光；阶段本身
                # 比保护线还短时（用户把时长配得很小）仍允许识图，否则等于没开启。
                budget = vision_budget
                room = clock - time.monotonic() - _TEXT_GUARD_SECONDS
                if 0.0 < room < budget:
                    budget = room
                try:
                    caption = await self.captioner(
                        task,
                        config,
                        reference_caption_user_prompt(base_prompt),
                        images,
                        timeout=budget,
                        max_chars=int(fb.caption_max_chars),
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # 识图失败不得打断任务，也不得伪造成功
                    self.debug(
                        task,
                        "task=%s 参考图文字降级 识图失败 node=%s type=%s",
                        task.id[:8], provider_id, type(exc).__name__,
                    )
                    caption = ""
                caption = str(caption or "").strip()
                if caption:
                    info["caption_cache"] = {"digest": digest, "text": caption}
                else:
                    info["a_reason"] = "vision_failed"
        caption_chars = len(caption)
        if not caption and not identity:
            # v1.4.3（T8-F1）：本组没有有效 A（没识到 / 识过但失败 / 换组后名额已
            # 用尽），也没有"人设图真的随本轮请求发出"的 B —— 就没有任何可归因证据。
            # 此时**本节点零文字生成**，绝不"因为试过识图"就裸画一次：那等于把用户
            # 图被拒当成多花一次调用的理由，也不是契约里的 A/B 任何一条腿。
            reason = str(info.get("a_reason") or "vision_failed")
            self._fallback_node(
                task, provider_id, model,
                # 同组识图失败 / 名额已被上一个节点用掉，要能分辨：前者是"试过但没
                # 拿到说明"，后者是"本轮不允许再试"，两者都不是"可以裸画"的理由。
                outcome="vision_exhausted" if reason == "vision_exhausted" else "vision_failed",
                reason=reason,
                vision_calls=int(info.get("vision_calls", 0) or 0), text_attempts=0,
                caption_chars=0, kind=kind,
            )
            return _TextStageOutcome()
        # A/B 只用可用来源拼一次，本节点内逐字节复用；绝不虚构"已发送的图片"。
        text_prompt = fallback_text_prompt(base_prompt, caption=caption, identity=identity)
        per_node = max(1, min(3, int(text_quota)))
        text_attempts = 0
        last_error: BaseException | None = None
        # 只有"额度撞满"才是 exhausted；不可重试的文字失败是 text_failed（§4.2 X4）。
        stop_reason = "exhausted"
        task.runtime["text_slots_left"] = per_node
        while task.runtime["text_slots_left"]:
            number = per_node - task.runtime["text_slots_left"] + 1
            if task.state == TaskState.CANCELLED:
                raise asyncio.CancelledError()
            remaining = clock - time.monotonic()
            if remaining <= _TEXT_GUARD_SECONDS:
                # 契约 §5.1：发起纯文字调用前至少要有 15s 余量，否则这次调用几乎必然
                # 被总 deadline 打断。总预算是否真的到期只由 ``_execute`` 的真实
                # deadline 判定，不在这里打标志位伪造 TIMED_OUT。
                if text_attempts > 0:
                    self._fallback_node(
                        task, provider_id, model,
                        outcome="budget", reason="budget",
                        vision_calls=int(info.get("vision_calls", 0) or 0),
                        text_attempts=text_attempts, caption_chars=caption_chars, kind=kind,
                    )
                    return _TextStageOutcome(error=last_error)
                self._fallback_skip(task, provider_id, model, "budget", kind=kind)
                return _TextStageOutcome()
            # 额度在**发起前**占用：该次调用即使失败/超时也不再赠送（X3）。
            text_attempts = number
            task.runtime["text_slots_left"] -= 1
            info["text_attempts"] = int(info.get("text_attempts", 0) or 0) + 1
            info["extra_attempts"] = int(info["text_attempts"])
            # 顶层同口径计数：manifest 的 attempts.text_attempts 直接读这个键。
            task.runtime["text_attempts"] = int(info["text_attempts"])
            text_request = replace(rejected_request, prompt=text_prompt, references=())
            # 纯文字腿**没有**任何参考图：显式写死 0/0，绝不沿用上一轮带图 attempt
            # 的 ``current_persona_reference_count``（历史 DEBUG 会把人格图报成实发）。
            text_plan = ReferencePlan(
                request=text_request,
                # xAI's optional multipart pixel field is absent on the JSON text leg.
                parameter_decision=(dict(parameter_decision, size="") if parameter_decision
                                    and attempt.api_type == "xai_image" else parameter_decision),
                scene=base_prompt.strip(), scene_parts=("", text_prompt[len(base_prompt.strip()):]),
                explicit_count=0,
                persona_count=0,
                persona_pool=int(task.runtime.get("persona_reference_pool", 0) or 0),
                persona_budget=0,
                reference_limit=max(0, int(getattr(attempt, "reference_image_limit", 0) or 0)),
                reason=REFERENCE_REASON_TEXT_FALLBACK,
                decision=(task.runtime["reference_selection"].snapshot([], text_only=True)
                          if "reference_selection" in task.runtime else None),
                library_status=str(task.runtime.get("persona_library_status", "") or ""),
            )
            self.debug(
                task,
                "task=%s 参考图文字降级 尝试 node=%s model=%s attempt=%d/%d prompt_len=%d",
                task.id[:8], provider_id, model, number, per_node, len(text_prompt),
            )
            adapter = ADAPTERS[attempt.api_type](attempt)
            key_index = self._key_indices.get(attempt.id, 0)
            key = attempt.api_keys[key_index % len(attempt.api_keys)] if attempt.api_keys else ""
            self._key_indices[attempt.id] = key_index + 1
            text_trace = diagnostics.AttemptTrace().begin()
            trace_token = diagnostics.push(text_trace)
            try:
                self.debug(
                    task,
                    "task=%s 绘图节点尝试 node=%s type=%s model=%s model_attempt=%d/%d size=%s aspect=%s count=%d references=%d persona_refs=%d explicit=%d pool=%d limit=%d reason=%s",
                    task.id[:8], attempt.id, attempt.api_type, model,
                    number, per_node,
                    text_request.size or attempt.default_size, text_request.aspect_ratio,
                    text_request.count, len(text_request.references),
                    text_plan.persona_count, text_plan.explicit_count,
                    text_plan.persona_pool, text_plan.reference_limit, text_plan.reason,
                )
                # 纯文字腿同样只在真正进入 generate 前记账；该腿 references 恒为空，
                # 实发计数严格 0/0，不沿用带图腿的旧值。
                self._record_reference_plan(
                    task, text_plan, node=attempt.id, model=model,
                    kind="text_fallback", route=route,
                )
                results = await self._attempt_with_softening(
                    task, attempt, adapter, text_plan, key, config, text_trace,
                    deadline=deadline, budget=min(float(attempt.timeout), remaining),
                    budget_kind="text_stage_budget", trigger="text_fallback",
                    feedback="不再附图，改用" + "、".join(k for k, v in (("识图说明", caption), ("角色摘要", identity)) if v),
                )
                self.debug(
                    task,
                    "task=%s 绘图模型成功 node=%s model=%s results=%d references=%d persona_refs=%d explicit=%d forms=%s bytes=%d",
                    task.id[:8], attempt.id, model, len(results),
                    len(text_request.references),
                    text_plan.persona_count, text_plan.explicit_count,
                    ["bytes" if item.data is not None else "local" if item.local_path else "url" for item in results],
                    sum(len(item.data or b"") for item in results),
                )
                # 告知文案按**可归因的真实原因**取，不冒充平台政策结论。
                info["notice"] = (
                    fallback_notice_text(kind) if bool(getattr(fb, "notify_user", True)) else ""
                )
                info["b_used"] = bool(identity and not caption)
                # 纯文字请求**没有**带任何参考图（``references=()``）：显式写空快照，
                # 让回吐闸知道"这一轮不需要比"，而不是拿上一轮带图请求的旧快照去比。
                task.runtime["delivered_references"] = []
                task.runtime["delivered_reference_files"] = []
                task.runtime["delivered_reference_digests"] = []
                task.runtime["delivered_references_text"] = True
                # 文字腿的胜出同样记账：模式是 text_fallback，清单与终态 INFO 因此能
                # 和普通成功区分开（同源同一份记录）。
                self._record_success(
                    task, attempt, model, mode="text_fallback", route=route,
                    plan_seq=task.runtime["reference_plan_seq"],
                )
                self._fallback_node(
                    task, provider_id, model,
                    outcome="succeeded", reason="succeeded",
                    vision_calls=int(info.get("vision_calls", 0) or 0),
                    text_attempts=per_node - task.runtime["text_slots_left"], caption_chars=caption_chars, kind=kind,
                )
                return _TextStageOutcome(results=results)
            except ProviderError as exc:
                last_error = exc
                task.runtime.setdefault("attempt_errors", []).append(
                    f"{attempt.id}:{model}:text:{type(exc).__name__}"
                )
                if not isinstance(exc, ProviderTimeout) and not isinstance(exc.__cause__, TimeoutError):
                    diagnostics.record(
                        task, provider_id=attempt.id, model=model, phase=text_trace.phase(exc),
                        elapsed=text_trace.elapsed, up_bytes=text_trace.up_bytes if text_trace.chunks else None,
                        timeout=min(float(attempt.timeout), remaining), error_type=type(exc).__name__,
                        status=getattr(exc, "status", None),
                    )
                self.debug(
                    task,
                    "task=%s 绘图模型失败 node=%s model=%s references=%d persona_refs=%d explicit=%d reason=%s error_type=%s",
                    task.id[:8], attempt.id, model,
                    len(text_request.references),
                    text_plan.persona_count, text_plan.explicit_count, text_plan.reason,
                    type(exc).__name__,
                )
                self.logger(attempt, exc, task)
                text_attempts = per_node - task.runtime["text_slots_left"]
                if task.runtime.get("size_recovery"):
                    stop_reason = "text_failed"
                    break
                if text_attempts > number:
                    # A 5xx after successful sanitization must retry the *new* text.
                    base_prompt = text_prompt = task.runtime["safe_scene"]
                if self._text_failure_retryable(exc):
                    # 只有"没走完"的故障继续花额度；不改 prompt、不重新识图、不回本
                    # 节点其它模型。
                    if text_attempts < per_node:
                        continue
                    # 可重试故障把整份额度用完：这是"额度耗尽"，不是"文字被拒"。
                    stop_reason = "exhausted"
                    break
                stop_reason = "text_failed"
                break
            except _AiohttpClientError as exc:
                wrapped = ProviderError(f"网络请求失败 ({type(exc).__name__})")
                last_error = wrapped
                task.runtime.setdefault("attempt_errors", []).append(
                    f"{attempt.id}:{model}:text:{type(wrapped).__name__}"
                )
                self.debug(
                    task,
                    "task=%s 绘图模型失败 node=%s model=%s references=%d persona_refs=%d explicit=%d reason=%s error_type=%s",
                    task.id[:8], attempt.id, model,
                    len(text_request.references),
                    text_plan.persona_count, text_plan.explicit_count, text_plan.reason,
                    type(wrapped).__name__,
                )
                self.logger(attempt, wrapped, task)
                # 文字阶段的网络失败同样留一份脱敏诊断：阶段按异常类型定，判不出来
                # 就是 unknown；没有分片回调事实时 up_bytes 记 unknown。
                phase = text_trace.phase(exc)
                elapsed = text_trace.elapsed
                observed_up = text_trace.up_bytes if text_trace.chunks else None
                budget = min(float(attempt.timeout), max(0.0, remaining))
                diagnostics.record(
                    task,
                    provider_id=attempt.id,
                    model=model,
                    phase=phase,
                    elapsed=elapsed,
                    up_bytes=observed_up,
                    timeout=budget,
                    error_type=type(exc).__name__,
                )
                self.warn(
                    diagnostics.log_line(
                        provider_id=attempt.id,
                        model=model,
                        phase=phase,
                        elapsed=elapsed,
                        up_bytes=observed_up,
                        timeout=budget,
                        error_type=type(exc).__name__,
                    )
                )
                stop_reason = "text_failed"
                break
            finally:
                diagnostics.pop(trace_token)
        self._fallback_node(
            task, provider_id, model,
            outcome=stop_reason, reason=stop_reason,
            vision_calls=int(info.get("vision_calls", 0) or 0), text_attempts=text_attempts,
            caption_chars=caption_chars, kind=kind,
        )
        return _TextStageOutcome(error=last_error)

    @staticmethod
    def _credential_hint(reason: str) -> str:
        """凭据闸门的恢复路径：只给操作步骤，不再复述任何密钥/地址。"""
        hint = getattr(credential_binding, "recovery_hint", None)
        if callable(hint):
            try:
                return str(hint(reason))
            except Exception:  # pragma: no cover - 纯文案，绝不因它失败
                pass
        return "请检查该节点的地址与 API Key 后重试"

    def _credential_scoped(self, task: DrawTask, providers: list, *, record: bool = True) -> list:
        """按"凭据与主机绑定"过滤节点（T8-F2）；缺失绑定对象时原样返回。"""
        bindings = self.bindings
        if bindings is None:
            return [] if task.kind == "playground" else list(providers)
        allowed = []
        for provider in providers:
            try:
                ok, reason = bindings.check(provider)
            except Exception as exc:  # 绑定判定是旁路：出错不得拦住绘图
                self.debug(task, "task=%s 凭据绑定判定异常 node=%s type=%s",
                           task.id[:8], provider.id, type(exc).__name__)
                ok, reason = (False, "binding_unavailable") if task.kind == "playground" else (True, "")
            if ok:
                allowed.append(provider)
                continue
            if not record:
                continue
            if task.kind == "playground":
                # 跳过不可用的候选不是一张图的生成失败；不给画廊写原始配置或异常。
                self.warn(task, "测试台跳过凭据未通过校验的节点")
                continue
            task.errors.append(f"credential:{provider.id}:{reason}")
            self.warn(
                task,
                "节点凭据未通过校验 node=%s reason=%s：%s；本轮跳过该节点。",
                provider.id, reason, self._credential_hint(reason),
            )
        return allowed

    def _route_providers(self, task, config, *, record: bool = True) -> list:
        providers = available_providers(config)
        explicit = task.runtime.get("playground_node_id") if task.kind == "playground" else ""
        if explicit:
            # 显式使用真实节点 ID，而非模板/模型覆写或主节点回退。
            providers = [provider for provider in providers if provider.id == explicit]
        providers = self._credential_scoped(task, providers, record=record)
        if explicit:
            return providers[:1]
        primary_id = str(task.runtime.get("primary_provider_id", ""))
        # ``模板名/模型名`` 覆写：仅当开关开启且前缀确实是已配置模板名时生效，因此
        # ``cpa_Gemini/web-gemini-image`` 这类原生 id 不会被劫持（DESIGN §4 A4）。
        override_model = ""
        if primary_id and matches_template(providers, primary_id, enabled=config.template_override):
            primary_id, _, override_model = primary_id.partition("/")
            override_model = override_model.strip()
        if primary_id:
            primary = next((item for item in providers if item.id == primary_id), None)
            if primary is not None:
                providers = [primary, *(item for item in providers if item.id != primary_id)]
                if override_model:
                    # 覆写只作用于主节点：把它插到该节点的模型尝试序列最前面，失败后
                    # 仍按 available_models 回退。
                    providers[0] = replace(primary, model=override_model)
        return providers

    def preview_provider(self, task, config):
        return next(iter(self._route_providers(task, config, record=False)), None)

    def preview_attempt(self, task, provider, config) -> ReferencePlan:
        """Build the same first-outbound reference plan without invoking an adapter."""
        return self._plan_attempt_request(task, provider, config)

    async def _generate(self, task: DrawTask, remaining: float | None = None) -> list[ImageResult]:
        config = self.config_getter()
        # v1.4.0：整轮尝试共用**一个** deadline（``created_at + generation_timeout``），
        # 文字降级阶段不重置、不延长（契约 §6 D1）。显式 ``remaining`` 只给测试/工具
        # 路径用，语义仍然是"从现在起的余量"。
        deadline = float(task.created_at or time.monotonic()) + float(config.generation_timeout)
        if remaining is not None:
            deadline = time.monotonic() + max(0.0, float(remaining))
        fallback = getattr(config, "reference_fallback", None)
        # 每节点纯文字调用的总次数（0 关闭；节点私有，不按模型刷新）。配置只在函数
        # 开头取一次，文字阶段不再 load_config（契约 §4.2 S5 / T-S10）。
        text_quota = (
            max(0, min(3, int(getattr(fallback, "max_retries_per_node", 0) or 0)))
            if fallback is not None else 0
        )
        # v1.3.0 F1：停用节点完全不参与路由；"完整"口径与 load_config 一致。
        providers = self._route_providers(task, config)
        if not providers:
            rejected = [tuple(item[len("credential:"):].rsplit(":", 1)) for item in task.errors if item.startswith("credential:") and ":" in item[len("credential:"):]]
            task.runtime["no_nodes_notice"] = credential_failure_text(rejected)
            raise ConfigurationError("没有可用的绘图节点（全部停用、配置不完整或凭据待重填）")
        last_error = None
        last_error_node = ""
        no_output_error = None
        no_output_node = ""
        for provider_index, provider in enumerate(providers):
            models = []
            for model in (provider.model, *provider.available_models):
                if model not in models:
                    models.append(model)
            if not models:
                models = [""]
            for model_index, model in enumerate(models, start=1):
                # v1.4.3（T8-F1 复核）：任务预算一旦真的到期，就**不得**再开新的
                # 节点/模型尝试。此前只有外层 ``asyncio.timeout`` 会在真实墙上时钟
                # 到点时掐断，模拟时钟或"文字腿刚好跨过 deadline"的情形仍会再发
                # 一个必然计费的请求。这里在每次尝试前用同一时钟复核一次。
                if time.monotonic() >= deadline:
                    raise asyncio.TimeoutError()
                attempt = replace(provider, model=model)
                # 调度位置事实：主/后备节点、同节点第几个模型。终态 INFO 与清单都
                # 从这里取，**不**在事后按"当前配置"重新猜一次（配置可能已变，且
                # 主节点覆写会重排 providers）。
                route = {
                    "route": "primary" if provider_index == 0 else "fallback",
                    "node_index": provider_index + 1,
                    "node_count": len(providers),
                    "model_index": model_index,
                    "model_attempts": len(models),
                }
                # ``config`` 是本函数开头已取好的 RuntimeConfig，不新增一次
                # load_config（逐图重复解析的教训就在那儿）。
                plan = self._plan_attempt_request(task, attempt, config)
                if plan.decision and plan.decision["truncated"] and model_index == 1:
                    self.warn(task, "节点参考图上限 %d，本次分配省略了 %d 张核心必传图。",
                              plan.reference_limit, plan.decision["truncated"])
                attempt_request = plan.request
                task.runtime["current_provider_id"] = attempt.id
                task.runtime["current_model"] = model
                # rev3.2（t11 R1-12）：逐腿记录必须发生在**真正进入 generate 之前**，
                # 所以这里不再 append —— 记录点下移到 ``await adapter.generate`` 前。
                # rev3.1 §7.2：``attempt_meta`` 每次尝试覆盖写，只存元数据。
                # 计数与角色**只认本腿计划**：历史实现用 ``task.request.references``
                # （全量池）当 explicit_count，纯文字/被裁减的腿都会虚报。
                task.runtime["attempt_meta"] = {
                    "provider_id": attempt.id,
                    "model": model,
                    "api_type": attempt.api_type,
                    "explicit_count": plan.explicit_count,
                    "persona_count": plan.persona_count,
                    "persona_pool": plan.persona_pool,
                    "reference_limit": plan.reference_limit,
                    "reference_reason": plan.reason,
                    "references": [
                        {
                            "role": "explicit"
                            if index < plan.explicit_count else ("persona" if index < plan.explicit_count + plan.persona_count else "scene"),
                            "index": index,
                            "mime_type": image.mime_type,
                            "bytes": len(image.data or b""),
                        }
                        for index, image in enumerate(attempt_request.references)
                    ],
                    "prompt_len": len(attempt_request.prompt),
                }
                self.set_stage(task, TaskStage.REQUESTING_PROVIDER)
                # ``astrbot_native`` 节点由 AstrBot provider 自理鉴权，api_keys 可以
                # 为空；空元组上取模会抛 ZeroDivisionError（异常发生在 try 之外，
                # 任务只会记一个不可诊断的除零错误）。
                adapter = ADAPTERS[attempt.api_type](attempt)
                # v1.4.1：每次 attempt 一份上传事实（aiohttp trace 回调写入），
                # 失败时只记录 phase/耗时/上行字节/预算，绝不落图片或 URL。
                trace = diagnostics.AttemptTrace().begin()
                trace_token = diagnostics.push(trace)
                key_index = self._key_indices.get(attempt.id, 0)
                key = attempt.api_keys[key_index % len(attempt.api_keys)] if attempt.api_keys else ""
                self._key_indices[attempt.id] = key_index + 1
                try:
                    self.debug(
                        task,
                        "task=%s 绘图节点尝试 node=%s type=%s model=%s model_attempt=%d/%d size=%s aspect=%s count=%d references=%d persona_refs=%d explicit=%d pool=%d limit=%d reason=%s",
                        task.id[:8], attempt.id, attempt.api_type, model,
                        model_index, len(models),
                        attempt_request.size or attempt.default_size, attempt_request.aspect_ratio,
                        attempt_request.count, len(attempt_request.references),
                        plan.persona_count, plan.explicit_count, plan.persona_pool,
                        plan.reference_limit, plan.reason,
                    )
                    # 真实调用边界：只有走到这里（适配器已构造、密钥已选好）才把这条腿
                    # 记进逐腿清单，构造/门禁失败不会留下"已实发"的假记录。
                    self._record_reference_plan(
                        task, plan, node=attempt.id, model=model, route=route
                    )
                    results = await self._attempt_with_softening(
                        task, attempt, adapter, plan, key, config, trace,
                        deadline=deadline, budget=attempt.timeout,
                    )
                    self.debug(
                        task,
                        "task=%s 绘图模型成功 node=%s model=%s results=%d references=%d persona_refs=%d explicit=%d forms=%s bytes=%d",
                        task.id[:8], attempt.id, model, len(results),
                        len(attempt_request.references),
                        plan.persona_count, plan.explicit_count,
                        ["bytes" if item.data is not None else "local" if item.local_path else "url" for item in results],
                        sum(len(item.data or b"") for item in results),
                    )
                    # v1.4.1 C-ECHO：基线只能是**这次成功 attempt 实际发出的**图集
                    # （压缩后的副本 + 实际采样到的 Persona）。原素材在 inputs/，
                    # 但文件名/字节都已不同，不能用它重建基线（契约 rev2 §1）。
                    delivered = list(attempt_request.references)
                    task.runtime["delivered_references"] = delivered
                    task.runtime["delivered_reference_files"] = [
                        str(image.filename or "")[:120] for image in delivered
                    ]
                    task.runtime["delivered_reference_digests"] = [
                        hashlib.sha256(image.data or b"").hexdigest()
                        for image in delivered
                    ]
                    task.runtime["delivered_references_text"] = False
                    # 成功节点/模型/模式：manifest 与终态 INFO 都读这一份记录，
                    # 直接回答"这次是谁、以什么模式出的图"（普通 / 文字降级）。
                    self._record_success(
                        task, attempt, model, mode="normal", route=route,
                        plan_seq=task.runtime["reference_plan_seq"],
                    )
                    return results
                except ProviderError as exc:
                    last_error = exc
                    last_error_node = attempt.id
                    if is_permanent_failure(exc):
                        task.runtime.setdefault("permanent_failure_notice", failure_notice(exc, attempt.id))
                    if isinstance(exc, NoOutputError):
                        no_output_error = exc
                        no_output_node = attempt.id
                    task.runtime.setdefault("attempt_errors", []).append(f"{attempt.id}:{model}:{type(exc).__name__}")
                    self.debug(
                        task,
                        "task=%s 绘图模型失败 node=%s model=%s references=%d persona_refs=%d explicit=%d reason=%s error_type=%s",
                        task.id[:8], attempt.id, model,
                        len(attempt_request.references),
                        plan.persona_count, plan.explicit_count, plan.reason,
                        type(exc).__name__,
                    )
                    verdict = self._attempt_verdict(exc, attempt)
                    self._record_rejection(
                        task, verdict, attempt, status=getattr(exc, "status", None),
                    )
                    self.logger(attempt, exc, task)
                    if task.runtime.get("size_recovery"):
                        break  # No text conversion, key rotation or model fallback after a size refusal.
                    feature_on = fallback is not None and bool(
                        getattr(fallback, "enable", False)
                    )
                    if self._conversion_verdict(verdict) and feature_on and text_quota >= 1:
                        # v1.4.3：只有"可归因到附件、且允许转文字"的拒绝（判定器的
                        # ``convertible`` + evidence）**且特性开启**才进节点内文字阶段；
                        # 特性关闭或 N=0 时与普通失败同路径，继续用本节点下一个模型带图
                        # 尝试，而不是 break。
                        # 一个节点最多一次：不管成功、识图失败还是额度耗尽，处理完就
                        # ``break`` 结束本节点——下一个节点重新带自己的参考图尝试，
                        # 这不是任务级救援，也不复用本节点的 prompt/key。
                        # ``explicit_count`` 让 A 腿只描述**真正提交的用户图**；
                        # ``persona_count`` 决定 B 腿（静态身份文本）是否成立 ——
                        # 只有人设图真的发出去，那个身份文本才描述得到本轮附件。
                        #
                        # 节点内降级只跑一个时钟（复核 ②）：阶段截止 =
                        # ``min(任务剩余, 节点单次可用时长, 配置的非零阶段时长)``，
                        # 识图与之后每一次纯文字尝试都读它，不逐次重置；任务总
                        # 预算仍由 ``deadline`` 单独把关（只判"是否任务级超时"）。
                        stage_budget = float(getattr(attempt, "timeout", 0) or 0)
                        configured_stage = float(
                            getattr(fallback, "timeout_seconds", 0) or 0
                        )
                        if configured_stage > 0:
                            stage_budget = (
                                min(stage_budget, configured_stage)
                                if stage_budget > 0 else configured_stage
                            )
                        stage_deadline = min(
                            deadline, time.monotonic() + max(0.0, stage_budget)
                        )
                        text_outcome = await self._text_stage(
                            task,
                            config,
                            attempt,
                            attempt_request,
                            verdict,
                            status=getattr(exc, "status", None),
                            deadline=deadline,
                            text_quota=text_quota,
                            route=route,
                            explicit_count=max(0, int(getattr(plan, "explicit_count", 0) or 0)),
                            persona_count=max(0, int(getattr(plan, "persona_count", 0) or 0)),
                            persona_groups=plan.persona_groups,
                            parameter_decision=plan.parameter_decision,
                            stage_deadline=stage_deadline,
                        )
                        if text_outcome.results is not None:
                            return text_outcome.results
                        if text_outcome.error is not None:
                            last_error = text_outcome.error
                            last_error_node = attempt.id
                            if is_permanent_failure(text_outcome.error):
                                task.runtime.setdefault("permanent_failure_notice", failure_notice(text_outcome.error, attempt.id))
                            if isinstance(text_outcome.error, NoOutputError):
                                no_output_error = text_outcome.error
                                no_output_node = attempt.id
                        break
                except _AiohttpClientError as exc:
                    phase = trace.phase(exc)
                    elapsed = trace.elapsed
                    # 只有真的观察到请求体分片回调时才写整数；否则记 unknown，
                    # 不拿图片大小/响应长度顶替（队长口径 CORE-05）。
                    observed_up = trace.up_bytes if trace.chunks > 0 else None
                    diagnostics.record(
                        task,
                        provider_id=attempt.id,
                        model=model,
                        phase=phase,
                        elapsed=elapsed,
                        up_bytes=observed_up,
                        timeout=attempt.timeout,
                        error_type=type(exc).__name__,
                    )
                    self.warn(
                        diagnostics.log_line(
                            provider_id=attempt.id,
                            model=model,
                            phase=phase,
                            elapsed=elapsed,
                            up_bytes=observed_up,
                            timeout=attempt.timeout,
                            error_type=type(exc).__name__,
                        )
                    )
                    task.runtime["attempt_failure"] = ("network_error", "连接绘图节点失败，请检查网络。")
                    wrapped = ProviderError(f"网络请求失败 ({type(exc).__name__})", source="transport")
                    last_error = wrapped
                    last_error_node = attempt.id
                    task.runtime.setdefault("attempt_errors", []).append(
                        f"{attempt.id}:{model}:{type(wrapped).__name__}"
                    )
                    self.debug(
                        task,
                        "task=%s 绘图模型失败 node=%s model=%s references=%d persona_refs=%d explicit=%d reason=%s error_type=%s",
                        task.id[:8], attempt.id, model,
                        len(attempt_request.references),
                        plan.persona_count, plan.explicit_count, plan.reason,
                        type(wrapped).__name__,
                    )
                    self.logger(attempt, wrapped, task)
                finally:
                    diagnostics.pop(trace_token)
            if task.runtime.get("size_recovery"):
                break
        # 零输出说明至少一次 Provider 请求已经完成并可能产生费用。
        # 全部尝试结束后仍以 no_output 优先结算，避免误按 failed 退款。
        self.debug(
            task,
            "task=%s 全部节点尝试结束 attempts=%d no_output=%s last_error=%s",
            task.id[:8],
            len(task.runtime.get("attempt_errors", [])),
            bool(no_output_error),
            type(last_error).__name__ if last_error else "-",
        )
        # 结算仍优先 no_output；公开文案另行优先显示可操作的永久失败，绑定原节点。
        task.runtime["failure_node_id"] = no_output_node if no_output_error else last_error_node
        # v1.4.0：这里**不再**有任何节点外救援/末次降级调用——降级只发生在节点内。
        raise no_output_error or last_error or ProviderError("所有节点都失败")

    async def redraw(self, task, plan: ReferencePlan, feedback: str) -> list[ImageResult]:
        """One paid retry, same node/model and actual attachment set, no nested retry tree."""
        attempt, _ = task.runtime["review_plan"]
        config = self.config_getter()
        deadline = task.created_at + config.generation_timeout
        if not self.accepting or task.state == TaskState.CANCELLED:
            raise asyncio.CancelledError
        if time.monotonic() >= deadline:
            raise TimeoutError
        # A mid-task endpoint/key change invalidates the old plan, never reuse a
        # credential on a different origin or switch the image destination.
        current = next((p for p in available_providers(config) if p.id == attempt.id), None)
        if (not current or replace(current, model=attempt.model) != attempt
                or (self.bindings is not None and not self.bindings.check(attempt)[0])
                or (self.bindings is None and task.kind == "playground")):
            raise ConfigurationError("重画节点已变更或不可用")
        self.set_stage(task, TaskStage.REDRAWING)
        adapter = ADAPTERS[attempt.api_type](attempt)
        index = self._key_indices.get(attempt.id, 0)
        key = attempt.api_keys[index % len(attempt.api_keys)] if attempt.api_keys else ""
        self._key_indices[attempt.id] = index + 1
        self._record_reference_plan(task, plan, node=attempt.id, model=attempt.model, kind="review_redraw")
        trace = diagnostics.AttemptTrace().begin()
        token = diagnostics.push(trace)
        try:
            results = await self._call_attempt(task, attempt, adapter, plan, key, config, trace,
                                               deadline=deadline, budget=attempt.timeout,
                                               trigger="review_redraw", feedback=feedback)
        finally:
            diagnostics.pop(token)
        task.runtime["succeeded_reference_plan_seq"] = task.runtime["reference_plan_seq"]
        task.runtime["provider_output_count"] += len(results)
        return results[:plan.request.count]

    async def invoke(
        self,
        provider,
        request,
        *,
        timeout: float | None = None,
        task: DrawTask | None = None,
    ):
        """单次适配器调用，复用与 ``_generate`` 一致的 key 轮转/代理/超时语义。

        供运维脚本与回归用例做"单元节点探针"用；词法上它是 ``_generate`` 的
        最小化副本（key 轮转 + ``enable_proxy`` 透传 + ``asyncio.timeout``）。

        ``task`` 用于把适配器内部真实发生的子请求数（原生适配器 ``subcalls``）
        在 ``finally`` 里累加进 ``task.runtime["native_subcalls"]``——成功、异常、
        超时、取消都要计入，费用审计不能漏（R2-01）。正常 ``_generate`` 走自己的
        finally，两条路径互不重叠，因此不会双算。
        """
        # v1.4.3（T8-F2）：单节点探针同样是"真的会发凭据"的路径，必须走同一道
        # 换域检查；否则宿主只改地址时，运维探针会先把旧 Key 发到新域去。
        if self.bindings is not None:
            allowed, reason = self.bindings.check(provider)
            if not allowed:
                raise ProviderError(
                    f"节点凭据未通过校验（{reason}）：{self._credential_hint(reason)}",
                    code=reason,
                )
        adapter = ADAPTERS[provider.api_type](provider)
        try:
            key_index = self._key_indices.get(provider.id, 0)
            key = provider.api_keys[key_index % len(provider.api_keys)] if provider.api_keys else ""
            self._key_indices[provider.id] = key_index + 1
            proxy_url = self.config_getter().proxy_url
            async with asyncio.timeout(provider.timeout if timeout is None else timeout):
                return await adapter.generate(
                    _ProxySession(self.session, proxy_url)
                    if provider.enable_proxy and proxy_url else self.session,
                    request,
                    key,
                )
        finally:
            if task is not None:
                self._record_adapter_subcalls(task, adapter)

    async def close(self) -> None:
        self.accepting = False
        handles = [handle for _, handle in self.tasks.values()]
        for handle in handles: handle.cancel()
        if handles: await asyncio.gather(*handles, return_exceptions=True)
        self.tasks.clear()
        self.recent.clear()
