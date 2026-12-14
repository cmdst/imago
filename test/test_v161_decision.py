"""Mixed outfit/scene decisions through real AstrBot services with offline providers."""
from __future__ import annotations

import base64
import io
import json
from unittest.mock import Mock

import pytest
from PIL import Image

from test_v160_decision import (
    candidate, empty, host, image, reply, run,  # noqa: F401 - real host fixture
)


def scene(index, **changes):
    return {"index": index, "kind": "scene", "tags": [], "note": "", "description": "雨天的码头",
            "image": None, **changes}


@pytest.mark.parametrize("provider", ["native", "chat/m"])
@pytest.mark.parametrize("scene_score, expected", [(0.99, [4, 8, 1]), (0.65, [8, 1, 4]), (0.5, [8, 1])])
def test_one_batch_independent_slots_and_sanitized_scene_summary(host, provider, scene_score, expected):
    lazy = Mock(side_effect=AssertionError("text selection may not open images"))
    rows = [candidate(1, image=lazy), scene(2, image=lazy), candidate(8, image=lazy),
            scene(4, name="private-name", path="private-file", description=(
                "雨天码头\n API_KEY=synthetic-secret https://example.invalid/private-url /tmp/private-dir/a "
                "relative/file.png C:\\private-dir\\secret.png data:image/png;base64,AA== " + "灯塔" * 200
            )), candidate(9, image=lazy)]
    scores = {1: 0.85, 8: 0.9, 9: 0.8, 4: scene_score, 2: scene_score - 0.01}
    if provider == "native":
        host.native.ask.return_value = {f"ref_{i}": host.sdk.DecisionBooleanAnswer(s) for i, s in scores.items()}
    else:
        host.chat.text_chat.return_value = reply(*({"index": i, "score": s} for i, s in scores.items()))
    result = run(host, rows, provider, limit=2)
    assert [r["index"] for r in result["selected"]] == expected
    assert all(set(r) == {"index", "reason", "tags"} for r in result["selected"])
    lazy.assert_not_called()
    if provider == "native":
        host.native.ask.assert_awaited_once()
        questions, state = host.native.ask.await_args.args
        assert list(questions) == [f"ref_{r['index']}" for r in rows]
        instructions = [q.instructions for q in questions.values()]
        host.chat.text_chat.assert_not_awaited()
    else:
        host.chat.text_chat.assert_awaited_once()
        request = host.chat.text_chat.await_args.kwargs
        assert request["image_urls"] == []
        state = json.loads(request["prompt"])
        instructions = [request["system_prompt"]]
        host.native.ask.assert_not_awaited()
    for instruction in instructions:
        assert all(word in instruction for word in ("服装", "场景", "kind", "scene", "description", "不要凑数"))
    assert set(state) == {"prompt", "candidates"}
    assert [r["index"] for r in state["candidates"]] == [1, 2, 8, 4, 9]
    assert set(state["candidates"][0]) == {"index", "tags", "note"}
    summary = state["candidates"][3]
    assert set(summary) == {"index", "tags", "note", "kind", "description"} and summary["kind"] == "scene"
    assert summary["description"].startswith("雨天码头") and len(summary["description"]) <= 160
    assert "\n" not in summary["description"]
    assert all(text not in str(state) for text in ("synthetic-secret", "private", "file.png", "base64", "AA=="))


def test_vision_maps_only_actual_thumbnails_including_image_scenes(host):
    red, blue = Mock(return_value=image("red")), Mock(return_value=image("blue"))
    rows = [scene(10, description=""), candidate(8, image=red), scene(6), scene(3, image=blue, description="")]
    host.chat.text_chat.return_value = reply({"index": 8, "score": 0.9}, {"index": 6, "score": 1},
                                             {"index": 3, "score": 0.95})
    result = run(host, rows, "chat/m", "vision", limit=1)
    assert result == {**empty("selected", "vision"), "selected": [
        {"index": 6, "tags": [], "reason": "候选描述与本轮需求相符"},
        {"index": 8, "tags": ["雨天"], "reason": "画面与本轮需求相符"},
    ]}
    red.assert_called_once_with()
    blue.assert_called_once_with()
    host.chat.text_chat.assert_awaited_once()
    request = host.chat.text_chat.await_args.kwargs
    state = json.loads(request["prompt"])
    assert [r["index"] for r in state["candidates"]] == [8, 6, 3]
    assert state["thumbnail_indexes"] == [8, 3] and "thumbnail_indexes" in request["system_prompt"]
    assert len(request["image_urls"]) == 2 and "private-filename" not in str(request)
    for url, channel in zip(request["image_urls"], (0, 2)):
        with Image.open(io.BytesIO(base64.b64decode(url.split(",")[1], validate=True))) as thumb:
            assert thumb.format == "JPEG" and thumb.getpixel((0, 0))[channel] > 220


def test_text_scenes_do_not_use_vision_budget_and_retry_has_no_stale_mapping(host, monkeypatch):
    monkeypatch.setattr("imago_fusion.integrations.reference_decision._MAX_VISION_IMAGES", 1)
    rows = [scene(1), scene(2, image=lambda: image(), description="")]
    host.chat.text_chat.side_effect = [ValueError("synthetic"), reply({"index": 1, "score": 0.7})]
    result = run(host, rows, "chat/m", "vision")
    assert result["fallback"] and result["mode"] == "tags" and result["selected"][0]["index"] == 1
    first, second = host.chat.text_chat.await_args_list
    assert len(first.kwargs["image_urls"]) == 1 and second.kwargs["image_urls"] == []
    assert json.loads(first.kwargs["prompt"])["thumbnail_indexes"] == [2]
    assert json.loads(second.kwargs["prompt"]) == {"prompt": "雨天", "candidates": [
        {"index": 1, "kind": "scene", "tags": [], "note": "", "description": "雨天的码头"},
    ]}


def test_all_text_vision_batch_never_attempts_images_or_pads(host):
    host.chat.text_chat.return_value = reply({"index": 4, "score": 0.5})
    assert run(host, [scene(4)], "chat/m", "vision") == empty("no_match", "tags", True)
    host.chat.text_chat.assert_awaited_once()
    assert host.chat.text_chat.await_args.kwargs["image_urls"] == []
    assert run(host, [scene(4, description="   ")]) == empty("no_match")
    host.native.ask.assert_not_awaited()


def test_malformed_mixed_batch_does_not_reach_host(host):
    for rows in ([candidate(1), scene(1)], [scene(2, kind="unknown")], [scene(3, description={})],
                 [candidate(0), *(scene(i) for i in range(1, 401))]):
        assert run(host, rows, "chat/m", "vision") == empty("unavailable", "vision")
    host.manager.get_provider_by_id.assert_not_awaited()
    host.context.llm_generate.assert_not_awaited()
