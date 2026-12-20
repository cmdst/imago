"""Small, public projections of in-flight work. Never export DrawTask.runtime wholesale."""

from __future__ import annotations

import time
from copy import deepcopy

from .prompt_snapshot import configured_secrets, redact_snapshot_text

_SKIP = {
    "budget": "剩余时间不足，未继续文字重试",
    "no_identity_text": "没有可核验的角色摘要",
    "no_explicit_references": "没有可转述的实发参考图",
    "no_image_bytes": "参考图不可读",
    "no_vision_provider": "未配置参考图识图模型",
    "vision_exhausted": "本任务已用完识图次数",
    "vision_failed": "识图失败或未取得有效说明",
    "prompt_unrebuildable": "缺少可重建的场景描述",
    "exhausted": "文字重试次数已用完",
    "text_failed": "文字重试失败",
    "succeeded": "已用文字说明生成",
}


def explain_fallback(task, reason):
    note = _SKIP.get(reason, reason)
    task.runtime["fallback_reason"] = note
    rows = task.runtime.get("timeline")
    if rows:
        rows[-1]["feedback"] = "；".join(filter(None, (rows[-1]["feedback"], note)))


def begin(task, attempt, plan, config, trigger, feedback):
    rows = task.runtime.setdefault("timeline", [])
    if not trigger:
        trigger = "fallback" if rows else "initial"
        if task.runtime.get("optimizer_in_use"):
            feedback = "副脑不可用，沿用场景描述" if task.runtime.get("optimizer_fallback") else "副脑已优化场景"
    secrets = configured_secrets(config) | task.runtime.get("playground_secrets", set())
    row = {
        "round": len(rows) + 1,
        "trigger": trigger,
        "status": "running",
        "node": redact_snapshot_text(attempt.id, secrets, identifier=True)[:128],
        "model": redact_snapshot_text(attempt.model, secrets, identifier=True)[:256],
        "reference_count": plan.total,
        "parameter_decision": dict(plan.parameter_decision or {}),
        "prompt": "",
        "feedback": redact_snapshot_text(feedback, secrets)[:2000],
        "reviews": [],
        "error_code": "",
        "error": "",
        "elapsed_seconds": 0,
    }
    rows.append(row)
    task.runtime["round_started"] = time.monotonic()
    return row


def end(task, row, status, code="", message=""):
    row.update(
        status=status,
        error_code=code,
        error=message,
        elapsed_seconds=round(max(0, time.monotonic() - task.runtime["round_started"]), 3),
    )


def live_task(task, *, detail=False):
    rt = task.runtime
    now = time.monotonic()
    elapsed = max(0, now - task.created_at)
    refs, _ = rt.get("outbound_references", ((), 0))
    item = {
        "task_id": task.id,
        "kind": task.kind,
        "state": task.state.value,
        "stage": task.stage.value,
        "created_at": rt["queued_at"],
        "updated_at": int(time.time()),
        "live": True,
        "finished_hit": bool(rt.get("finished_hit")),
        "elapsed_seconds": round(elapsed, 3),
        "reference_count": len(refs),
        "input_count": len(task.request.references),
        "output_count": 0,
        "output_name": "",
        "output_bytes": 0,
        "errors": [],
        "error_code": "",
        "review_warning": False,
    }
    if detail:
        rows = deepcopy(rt.get("timeline", []))
        if rows and rows[-1]["status"] == "running":
            rows[-1]["elapsed_seconds"] = round(max(0, now - rt["round_started"]), 3)
        item.update(
            timeline=rows,
            fallback_reason=rt.get("fallback_reason", ""),
            outbound_prompt=rt.get("outbound_prompt", ""),
            reference_thumbnails=[],
            reference_decision=rt.get("outbound_decision", {}),
            **rt.get("outbound_assignment", {}),
        )
    return item
