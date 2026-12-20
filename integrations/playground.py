"""Admin playground: validate untrusted inputs, then use the production drawing pipeline."""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import re
import time
import uuid
from collections.abc import Mapping

from ..core.config import STYLES, STYLE_OPTIONS, load_config
from ..core.images import raster_mime
from ..core.models import DrawTask, GenerationRequest, ImageInput, TaskState
from ..core.params import PIXEL_SIZE, THINKING_VALUES
from ..core.persona_lookup import companion_capacity
from ..core.prompt_snapshot import configured_secrets, native_secrets, redact_snapshot_text
from ..core.prompting import playground_prompt_layers
from ..services import persona_store
from ..services.reference_selection import public_decision

MAX_REFERENCE_IMAGES = 20
MAX_REFERENCE_BYTES = 32 * 1024 * 1024
PLAYGROUND_MAX_BODY_BYTES = 45 * 1024 * 1024
_MIME_EXTENSION = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}
_RATIO = re.compile(r"[1-9][0-9]?:[1-9][0-9]?\Z")
_FIELDS = frozenset({"mode", "prompt", "node_id", "style_override", "ratio", "size", "thinking", "main_persona_id",
                     "companion_ids", "use_optimizer", "reference_images", "use_baidu", "scene_preset_id", "scene_revision"})


class PlaygroundError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "invalid_request", *, task_id: str = ""):
        super().__init__(message)
        self.message, self.status, self.code, self.task_id = message, status, code, task_id


def _text(value, max_chars: int) -> str:
    if not isinstance(value, str) or len(value) > max_chars or any(
        ord(c) < 32 and c not in "\n\r\t" or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value
    ):
        raise PlaygroundError("文本字段格式无效或超过长度上限")
    return value.strip()


def scene_preset_fields(body, *, max_companions: int, max_image_bytes: int = MAX_REFERENCE_BYTES) -> tuple[str, dict]:
    keys = {"id", "name", "prompt", "mode", "ratio", "style_override", "main_persona_id", "companion_ids",
            "tags", "note", "candidate", "image", "scene_image"}
    if not isinstance(body, Mapping) or body.keys() - keys:
        raise PlaygroundError("未知的场景预设字段")
    preset_id = scene_preset_id(body["id"]) if "id" in body else ""
    name = _text(body.get("name", ""), 80)
    prompt = _text(body.get("prompt", ""), 16000)
    mode = body.get("mode", "")
    if not name or mode not in ("t2i", "i2i", "persona"):
        raise PlaygroundError("请填写预设名称和有效的模式")
    # On edits an omitted upload means retain the stored image; check again under the store lock.
    if not prompt and body.get("scene_image") is None and (not preset_id or "scene_image" in body):
        raise PlaygroundError("请填写提示词或上传场景图")
    ratio = _text(body.get("ratio", ""), 5)
    if ratio and not _RATIO.fullmatch(ratio):
        raise PlaygroundError("图片比例必须如 1:1 或 16:9")
    style = _text(body.get("style_override", ""), 64)
    style = "" if style == "__follow__" else STYLE_OPTIONS.get(style, style)
    if style and style not in STYLES:
        raise PlaygroundError("未知的风格基准")
    main = _text(body.get("main_persona_id", ""), 256)
    companions = body.get("companion_ids", [])
    if not isinstance(companions, list) or len(companions) > max_companions:
        raise PlaygroundError("客串角色数量超过配置上限")
    companions = [_text(item, 256) for item in companions]
    selected = ([main] if main else []) + companions
    if not all(companions) or len(set(selected)) != len(selected) or (selected and mode != "persona"):
        raise PlaygroundError("角色不得重复，且仅人设模式可保存角色")
    fields = {"name": name, "prompt": prompt, "mode": mode, "ratio": ratio,
              "style_override": style, "main_persona_id": main, "companion_ids": companions}
    metadata = {key: body[key] for key in ("tags", "note") if key in body}
    if metadata:
        try:
            fields.update(persona_store.reference_patch(metadata))
        except ValueError as exc:
            raise PlaygroundError(str(exc), 400, "invalid_preset_metadata") from None
    if "candidate" in body:
        fields["candidate"] = _flag(body, "candidate")
    if "image" in body:
        # Legacy clients may echo the row. Only the store can check this against the current version.
        if not isinstance(body["image"], str) or len(body["image"]) > 255 or (not preset_id and body["image"]):
            raise PlaygroundError("不能指定场景图文件")
        fields["image"] = body["image"]
    if "scene_image" in body:
        upload = body["scene_image"]
        if upload is not None:
            if not isinstance(upload, Mapping) or upload.keys() != {"data", "mime_type"}:
                raise PlaygroundError("场景图仅支持一张内嵌图片")
            upload, = _references([upload], max_image_bytes)
        fields["scene_image"] = upload
    return preset_id, fields


def scene_preset_id(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise PlaygroundError("无效的场景预设 ID")
    return value


def _flag(body, key: str) -> bool:
    value = body.get(key, False)
    if not isinstance(value, bool):
        raise PlaygroundError("开关字段必须为布尔值")
    return value


def _references(raw, max_bytes: int) -> list[ImageInput]:
    if not isinstance(raw, list):
        raise PlaygroundError("参考图必须为数组")
    if len(raw) > MAX_REFERENCE_IMAGES:
        raise PlaygroundError("参考图数量超过上限", 413, "too_many_images")
    images, seen = [], set()
    total = 0
    for index, image in enumerate(raw, 1):
        if not isinstance(image, Mapping) or image.keys() - {"name", "data", "mime_type"}:
            raise PlaygroundError("参考图仅支持内嵌图片数据")
        data, mime = image.get("data"), image.get("mime_type")
        if not isinstance(data, str) or not isinstance(mime, str) or mime not in _MIME_EXTENSION:
            raise PlaygroundError("参考图格式不受支持", 415, "unsupported_image")
        prefix = f"data:{mime};base64,"
        if len(data) > ((min(max_bytes, MAX_REFERENCE_BYTES - total) + 2) // 3) * 4 + len(prefix):
            raise PlaygroundError("参考图超过大小上限", 413, "image_too_large")
        encoded = data.removeprefix(prefix)
        if not encoded or len(encoded) % 4 or ":" in encoded:
            raise PlaygroundError("参考图必须是有效的 Base64 图片")
        if len(encoded) > ((min(max_bytes, MAX_REFERENCE_BYTES - total) + 2) // 3) * 4:
            raise PlaygroundError("参考图超过大小上限", 413, "image_too_large")
        try:
            decoded = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise PlaygroundError("参考图必须是有效的 Base64 图片") from None
        total += len(decoded)
        if len(decoded) > max_bytes or total > MAX_REFERENCE_BYTES:
            raise PlaygroundError("参考图超过大小上限", 413, "image_too_large")
        _validate_raster(decoded, mime)
        digest = hashlib.sha256(decoded).digest()
        if digest not in seen:
            seen.add(digest)
            # 客户端名称无论包含什么都不参与路径、文件名或上行 multipart。
            images.append(ImageInput(decoded, mime, f"reference-{index}.{_MIME_EXTENSION[mime]}"))
    return images


def _validate_raster(data: bytes, mime: str) -> None:
    try:
        detected = raster_mime(data)
    except ImportError:
        raise PlaygroundError("当前运行环境无法验证图片", 503, "image_decoder_unavailable") from None
    except OverflowError:
        raise PlaygroundError("参考图像素数超过上限", 413, "image_too_large") from None
    except ValueError:
        detected = ""
    if detected != mime:
        raise PlaygroundError("参考图损坏或声明格式与内容不符", 415, "unsupported_image")


class PlaygroundService:
    def __init__(self, plugin):
        self.plugin = plugin

    async def _task(self, body, cfg, *, dry_run: bool):
        if not isinstance(body, Mapping) or body.keys() - _FIELDS:
            raise PlaygroundError("未知的测试台请求字段")
        mode = _text(body.get("mode", ""), 10)
        prompt = _text(body.get("prompt", ""), 16000)
        if mode not in {"t2i", "i2i", "persona"} or not prompt:
            raise PlaygroundError("请选择有效模式并填写提示词")
        node_id = _text(body.get("node_id", "auto"), 256) or "auto"
        ratio = _text(body.get("ratio", ""), 5)
        if ratio and not _RATIO.fullmatch(ratio):
            raise PlaygroundError("图片比例必须如 1:1 或 16:9")
        size = _text(body.get("size", ""), 64).lower()
        if size and (ratio or (size != "auto" and not PIXEL_SIZE.fullmatch(size))):
            raise PlaygroundError("尺寸请填写正整数宽x高或 auto，与比例二选一")
        thinking = _text(body.get("thinking", ""), 16).lower()
        if thinking not in THINKING_VALUES:
            raise PlaygroundError("未知的绘图思考强度")
        style = _text(body.get("style_override", ""), 64)
        if style == "__follow__":
            style = ""
        style = STYLE_OPTIONS.get(style, style)
        if style and style not in STYLES:
            raise PlaygroundError("未知的风格基准")
        use_optimizer, use_baidu = _flag(body, "use_optimizer"), _flag(body, "use_baidu")
        main = _text(body.get("main_persona_id", ""), 256)
        companions = body.get("companion_ids", [])
        if not isinstance(companions, list) or len(companions) > cfg.max_companions:
            raise PlaygroundError("客串角色数量超过配置上限")
        companions = [_text(name, 256) for name in companions]
        if mode != "persona" and (main or companions):
            raise PlaygroundError("仅人设模式可选择角色")
        if mode == "persona" and (not main or not all(companions) or len(set([main, *companions])) != 1 + len(companions)):
            raise PlaygroundError("请选择主角，且角色不得重复")
        raw_images = body.get("reference_images", [])
        if not isinstance(raw_images, list) or (mode == "t2i" and raw_images):
            raise PlaygroundError("当前模式不能使用这些参考图")
        images = await asyncio.to_thread(_references, raw_images, min(cfg.max_upload_bytes, MAX_REFERENCE_BYTES))
        if mode == "i2i" and not images:
            raise PlaygroundError("图生图模式至少需要一张参考图")
        task = DrawTask(uuid.uuid4().hex, "", GenerationRequest(prompt, size=size, aspect_ratio=ratio, references=images),
                        kind="playground", created_at=time.monotonic())
        task.runtime.update(
            requested_thinking=thinking,
            primary_provider_id=self.plugin.store.get_primary_provider_id(),
            playground_node_id="" if node_id == "auto" else node_id,
            playground_mode=mode, playground_style=style, playground_optimizer=use_optimizer,
            playground_baidu=use_baidu, playground_dry_run=dry_run,
            playground_main=main, playground_companions=companions, playground_node_requested=node_id,
        )
        if "scene_preset_id" in body:
            preset_id = scene_preset_id(body["scene_preset_id"])
            try:
                rows = await asyncio.to_thread(self.plugin.store.list_scene_presets)
                scene = next((row for row in rows if row["id"] == preset_id), None)
                if not scene or body.get("scene_revision", scene["image"]) != scene["image"]:
                    raise ValueError
                task.runtime["manual_scene"] = scene
                if scene["image"]:
                    if len(images) >= MAX_REFERENCE_IMAGES:
                        raise OverflowError
                    budget = MAX_REFERENCE_BYTES - sum(len(img.data) for img in images)
                    task.runtime["manual_scene_image"] = await asyncio.to_thread(
                        self.plugin.store.read_scene_image, scene, max_bytes=min(budget, cfg.max_upload_bytes),
                    )
            except OverflowError:
                raise PlaygroundError("场景图与上传图合计超过上限", 413, "scene_budget") from None
            except (ValueError, OSError, KeyError):
                raise PlaygroundError("场景预设已变更或不可用，请重新载入", 409, "scene_changed") from None
        elif "scene_revision" in body:
            raise PlaygroundError("缺少场景预设 ID")
        return task, main, companions

    async def _prepare(self, task, main, companions, cfg, *, provider=None):
        if main:
            registry = await self.plugin._character_registry()
            if any(name not in registry for name in (main, *companions)):
                raise PlaygroundError("所选角色不存在", 404, "persona_not_found")
            limit = companion_capacity(cfg.max_companions, getattr(provider, "reference_image_limit", 0))
            if len(companions) > limit:
                raise PlaygroundError("客串角色数量超过所选节点的参考图名额")
            task.persona_id = registry[main]
            task.persona_prompt = await self.plugin.get_persona_prompt(task.persona_id)
            # Local characters use their production storage ID; their saved summary is independent of persona text.
            task.runtime["companion_members"] = tuple([
                (registry[name], await self.plugin.get_persona_prompt(registry[name]), name) for name in companions
            ])
        await self.plugin._prepare(task)

    async def _secrets(self, cfg, provider=None):
        result = configured_secrets(cfg)
        manager = getattr(self.plugin.context, "provider_manager", None)
        lookup = getattr(manager, "get_provider_by_id", None)
        if callable(lookup):
            # Decision replies are projected to local scores only. Never resolve a decision
            # provider here: an all-pinned library must incur no decision lookup.
            ids = {cfg.optimizer_provider_id, cfg.vision_provider_id, getattr(provider, "astrbot_provider_id", "")}
            for provider_id in sorted(ids - {""}):
                try:
                    async with asyncio.timeout(1):
                        host = await lookup(provider_id)
                    result.update(native_secrets(getattr(host, "provider_config", None)))
                except Exception:
                    pass
        return result

    @staticmethod
    def _prompt_result(task, final_prompt, secrets, *, api_type: str, relation: str = ""):
        return {
            "final_prompt": redact_snapshot_text(final_prompt, secrets),
            "layers": [
                {"tag": tag, "text": redact_snapshot_text(text, secrets),
                 **({"kind": "reference_relation"} if tag == "参考图声明" else {})}
                for tag, text in playground_prompt_layers(task, final_prompt, api_type=api_type, relation=relation)
            ],
        }

    @staticmethod
    def _reference_stats(plan, cfg):
        return {
            "count": len(plan.request.references),
            "raw_kb": round(plan.raw_reference_bytes / 1024, 2),
            "estimated_kb": round(sum(len(image.data) for image in plan.request.references) / 1024, 2),
            "compress_enabled": cfg.reference_compress.enable,
        }

    async def preview_prompt(self, body):
        cfg = load_config(self.plugin.raw_config)
        scheduler = self.plugin.scheduler
        if scheduler is None or not scheduler.accepting:
            raise PlaygroundError("绘图服务尚未就绪", 503, "playground_unavailable")
        try:
            async with asyncio.timeout(cfg.generation_timeout):
                task, main, companions = await self._task(body, cfg, dry_run=True)
                provider = scheduler.preview_provider(task, cfg)
                if provider is None and task.runtime["playground_node_id"]:
                    raise PlaygroundError("所选节点不可用或凭据未通过校验", 409, "node_unavailable")
                await self._prepare(task, main, companions, cfg, provider=provider)
                plan = scheduler.preview_attempt(task, provider, cfg)
                secrets = await self._secrets(cfg, provider)
                return {
                    "success": True, "ok": True,
                    **self._prompt_result(task, plan.request.prompt, secrets,
                                          api_type=getattr(provider, "api_type", ""), relation=plan.relation),
                    "reference_stats": self._reference_stats(plan, cfg),
                    "reference_decision": public_decision(plan.decision, secrets),
                    **plan.assignment(secrets, task.runtime),
                }
        except TimeoutError:
            raise PlaygroundError("提示词预览超时", 504, "playground_timeout") from None
        except (persona_store.PersonaReferenceError, persona_store.SummaryError):
            raise PlaygroundError("无法读取所选角色的素材或摘要", 409, "persona_data_unavailable") from None

    async def generate(self, body):
        cfg = load_config(self.plugin.raw_config)
        scheduler = self.plugin.scheduler
        if scheduler is None or not scheduler.accepting:
            raise PlaygroundError("绘图服务尚未就绪", 503, "playground_unavailable")
        task, main, companions = await self._task(body, cfg, dry_run=False)

        async def prepare(current):
            provider = scheduler.preview_provider(current, cfg)
            if provider is None:
                raise PlaygroundError("绘图节点不可用或凭据未通过校验", 409, "node_unavailable")
            current.runtime["playground_secrets"] = await self._secrets(cfg, provider)
            await self._prepare(current, main, companions, cfg, provider=provider)

        async def prepare_and_record_failure(current):
            try:
                await prepare(current)
            except PlaygroundError as exc:
                current.runtime["playground_input_error"] = (exc.message, exc.status, exc.code)
                raise
            except (persona_store.PersonaReferenceError, persona_store.SummaryError):
                current.runtime["playground_input_error"] = ("无法读取所选角色的素材或摘要", 409, "persona_data_unavailable")
                raise

        def capture(prompt, provider, model, secrets, plan):
            secrets.update(task.runtime["playground_secrets"])
            task.runtime["playground_prompt_result"] = self._prompt_result(
                task, prompt, secrets, api_type=provider.api_type, relation=plan.relation,
            )
            task.runtime["playground_reference_stats"] = self._reference_stats(plan, cfg)
            task.runtime["playground_node"] = redact_snapshot_text(provider.id, secrets, identifier=True)
            task.runtime["playground_model"] = redact_snapshot_text(str(model), secrets, identifier=True)

        async def finalize(current):
            try:
                await self.plugin._finalize_task(current)
            finally:
                # Cleanup belongs to the scheduler-owned task even if the browser has disconnected.
                for key in ("prepare", "finalize", "playground_capture", "playground_secrets"):
                    current.runtime.pop(key, None)

        task.runtime.update(prepare=prepare_and_record_failure, finalize=finalize, playground_capture=capture)
        await scheduler.submit_and_wait(task)
        if task.state not in {TaskState.SUCCEEDED, TaskState.PARTIAL_SUCCESS}:
            error = task.runtime.get("playground_input_error")
            if error is not None:
                raise PlaygroundError(*error, task_id=task.id) from None
            if task.state == TaskState.TIMED_OUT:
                raise PlaygroundError("绘图测试超时", 504, "playground_timeout", task_id=task.id)
            raise PlaygroundError("绘图测试未生成可用图片，请查看任务历史", 502, "generation_failed", task_id=task.id)
        try:
            output_name, mime = task.runtime["playground_output"]
            data = await asyncio.to_thread(self.plugin.store.read_task_output, task.id, output_name,
                                           max_bytes=min(cfg.max_upload_bytes, MAX_REFERENCE_BYTES))
        except (ValueError, OSError, OverflowError, KeyError):
            raise PlaygroundError("测试成品暂不可读取，请查看任务历史", 500, "result_unavailable", task_id=task.id) from None
        return {
            "success": True, "ok": True, "task_id": task.id,
            "node_id": task.runtime["playground_node"], "model": task.runtime["playground_model"],
            "elapsed_ms": task.runtime["playground_elapsed_ms"],
            "image": {"mime_type": mime, "data_url": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"},
            "reference_stats": task.runtime["playground_reference_stats"],
            "reference_decision": task.runtime.get("outbound_decision", {}),
            **task.runtime["outbound_assignment"],
            **task.runtime["playground_prompt_result"],
        }
