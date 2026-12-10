"""Baidu extension wire, ordering, and fallback regressions; no real HTTP or credentials."""
from __future__ import annotations

import asyncio
import base64
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from io import BytesIO
from time import monotonic
from types import SimpleNamespace

import pytest
from PIL import Image

from imago_fusion.core.config import load_config
from imago_fusion.core.enhance import BAIDU_MAX_OUTPUT_BYTES
from imago_fusion.core.enhance_client import BaiduEnhancer, EnhanceState
from imago_fusion.core.upscale_client import BaiduUpscaler, UpscaleState

HOST = "https://aip.baidubce.com"
IMAGE_API = f"{HOST}/rest/2.0/image-process/v1"
TOKEN_API = f"{HOST}/oauth/2.0/token"
DEFINITION = "image_definition_enhance"
UPSCALE = "image_quality_enhance"
EXTENSIONS = ("color_enhance", "contrast_enhance", "dehaze")
FAKE_TOKEN = "synthetic-token"


def png(shade=0, *, size=(32, 32)):
    buffer = BytesIO()
    Image.new("L", size, shade).save(buffer, format="PNG")
    return buffer.getvalue()


def output(data, log_id=1):
    return {"image": base64.b64encode(data).decode("ascii"), "log_id": log_id}


def task(*, age=0):
    return SimpleNamespace(runtime={}, errors=[], created_at=monotonic() - age)


def config(switches, *, keypair=True, proxy=False, max_image_mb=10, timeout=20):
    return load_config({
        "proxy_url": "http://proxy.example.invalid:7890",
        "baidu_config": {
            **({"api_key": "synthetic-ak", "secret_key": "synthetic-sk"} if keypair else {}),
            **dict.fromkeys(switches, True),
            "enable_proxy": proxy,
            "max_image_mb": max_image_mb,
            "timeout_seconds": timeout,
        },
    })


class Session:
    def __init__(self, scripts=None):
        self.calls = []
        self.scripts = defaultdict(deque, {
            url: deque(responses) for url, responses in (scripts or {}).items()
        })

    @asynccontextmanager
    async def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if url == TOKEN_API:
            payload, status = {"access_token": FAKE_TOKEN, "expires_in": 2592000}, 200
        else:
            assert url.startswith(IMAGE_API + "/"), url
            reply = self.scripts[url.removeprefix(IMAGE_API + "/")].popleft()
            if isinstance(reply, BaseException):
                raise reply
            if callable(reply):
                await reply()
            payload, status = reply if isinstance(reply, tuple) else (reply, 200)

        async def json(**_):
            return payload

        yield SimpleNamespace(status=status, json=json)


@pytest.mark.parametrize("operation", EXTENSIONS)
@pytest.mark.asyncio
async def test_each_enabled_alone_uses_only_its_documented_rest_contract(tmp_path, operation):
    img = tmp_path / "in.png"
    raw, new = png(1), png(2)
    img.write_bytes(raw)
    cfg = config([f"enable_{operation}"], proxy=True)
    assert cfg.enhance.any_enabled and cfg.enhance.configured
    assert not cfg.enhance.enabled and not cfg.upscale.enabled
    session = Session({operation: [output(new, log_id=42)]})
    current_task = task()
    result = await BaiduEnhancer(session, lambda: cfg).apply(current_task, img, tmp_path, cfg.enhance, EnhanceState())
    assert result != img and result.read_bytes() == new and img.read_bytes() == raw
    assert [call[0] for call in session.calls] == [TOKEN_API, f"{IMAGE_API}/{operation}"]
    _, auth = session.calls[0]
    assert auth["params"] == {"grant_type": "client_credentials", "client_id": "synthetic-ak", "client_secret": "synthetic-sk"}
    _, request = session.calls[1]
    assert request["params"] == {"access_token": FAKE_TOKEN}
    assert request["data"] == {"image": base64.b64encode(raw).decode("ascii")}
    assert "json" not in request
    assert not auth["allow_redirects"] and not request["allow_redirects"]
    assert auth["proxy"] == request["proxy"] == "http://proxy.example.invalid:7890"
    assert set(current_task.runtime) == {operation}
    assert current_task.runtime[operation]["succeeded"] == 1
    assert current_task.runtime[operation]["log_id"] == 42
    assert current_task.errors == []


@pytest.mark.asyncio
async def test_pipeline_keeps_last_success_on_permission_failure_and_upscales_last(tmp_path):
    img = tmp_path / "in.png"
    img.write_bytes(png(1))
    clear, color, dehaze, upscale = png(2), png(3), png(4), png(5, size=(64, 64))
    cfg = config(["enable_enhance", "enable_upscale", *(f"enable_{item}" for item in EXTENSIONS)])
    # The contrast capability isn't enabled on the app. Other capabilities still work.
    session = Session({
        DEFINITION: [output(clear), output(clear)],
        "color_enhance": [output(color), output(color)],
        "contrast_enhance": [{"error_code": 6, "error_msg": "synthetic-sk synthetic-token pretend-base64"}],
        "dehaze": [output(dehaze), output(dehaze)],
        UPSCALE: [output(upscale), output(upscale)],
    })
    logs = []
    warnings = []
    enhancer = BaiduEnhancer(session, lambda: cfg, debug=lambda _, *row: logs.append(row), warn=lambda *row: warnings.append(row))
    upscaler = BaiduUpscaler(session, lambda: cfg)
    current_task = task()
    enhance_state, upscale_state = EnhanceState(), UpscaleState()

    async def run():
        value = await enhancer.apply(current_task, img, tmp_path, cfg.enhance, enhance_state)
        return await upscaler.apply(current_task, value, tmp_path, cfg.upscale, upscale_state)

    value = await run()
    assert value.read_bytes() == upscale
    assert await run() != value
    assert [url.removeprefix(IMAGE_API + "/") for url, _ in session.calls] == [
        TOKEN_API, DEFINITION, *EXTENSIONS, TOKEN_API, UPSCALE,
        DEFINITION, "color_enhance", "dehaze", UPSCALE,
    ]
    sent = [base64.b64decode(kw["data"]["image"]) for url, kw in session.calls if url != TOKEN_API]
    assert sent == [png(1), clear, color, color, dehaze, png(1), clear, color, dehaze]
    assert current_task.errors == []
    assert current_task.runtime["contrast_enhance"]["failures"] == ["permission:6"]
    assert current_task.runtime["contrast_enhance"]["circuit_open"]
    for name in ("enhance", "color_enhance", "dehaze", "upscale"):
        assert not current_task.runtime[name]["circuit_open"]
        assert current_task.runtime[name]["succeeded"] == 2
    assert len(warnings) == 1 and "图像对比度增强" in warnings[0][0]
    assert not any(piece in repr([logs, warnings]) for piece in ("synthetic-sk", FAKE_TOKEN, "pretend-base64"))


@pytest.mark.parametrize(("mode", "expected"), [
    ("disabled", None), ("no_keys", None), ("size", "too_large"), ("dims", "edge_too_short"), ("task_budget", "budget"),
])
@pytest.mark.asyncio
async def test_off_or_preflight_skip_never_even_fetches_token(tmp_path, mode, expected):
    switches = [] if mode == "disabled" else ["enable_dehaze"]
    cfg = config(switches, keypair=mode != "no_keys", max_image_mb=1)
    img = tmp_path / "in.png"
    raw = png(size=(9, 30)) if mode == "dims" else png()
    img.write_bytes(raw.ljust(cfg.enhance.max_raw_bytes + 1, b"\0") if mode == "size" else raw)
    session, current_task = Session(), task(age=270 if mode == "task_budget" else 0)
    result = await BaiduEnhancer(session, lambda: cfg).apply(current_task, img, tmp_path, cfg.enhance, EnhanceState())
    assert result is img and not session.calls and list(tmp_path.iterdir()) == [img]
    if expected is None:
        assert not current_task.runtime
    else:
        assert current_task.runtime["dehaze"]["skipped"] == [expected]
    assert current_task.errors == []


@pytest.mark.parametrize("bad_data", [b"bad-result", png()[:30], png() + b"x" * 200])
@pytest.mark.asyncio
async def test_unusable_extension_outputs_keep_the_last_success(tmp_path, bad_data):
    img = tmp_path / "in.png"
    img.write_bytes(png(1))
    good = png(2)
    cfg = config(["enable_color_enhance", "enable_dehaze"])
    session = Session({"color_enhance": [output(good)], "dehaze": [output(bad_data)]})
    current_task = task()
    current_task.runtime[BAIDU_MAX_OUTPUT_BYTES] = 150
    result = await BaiduEnhancer(session, lambda: cfg).apply(
        current_task, img, tmp_path, cfg.enhance, EnhanceState(),
    )
    assert result.read_bytes() == good and len(list(tmp_path.iterdir())) == 2
    assert current_task.runtime["dehaze"]["succeeded"] == 0
    if len(bad_data) > 150:
        assert current_task.runtime["dehaze"]["skipped"] == ["output_oversize"]
    else:
        assert current_task.runtime["dehaze"]["failures"] == ["unknown:-"]
    assert current_task.errors == []


@pytest.mark.asyncio
async def test_per_operation_budget_and_task_cancellation(tmp_path, monkeypatch):
    img = tmp_path / "in.png"
    img.write_bytes(png())
    cfg = config(["enable_color_enhance", "enable_dehaze"], timeout=5)

    async def stall():
        await asyncio.Event().wait()

    session = Session({"color_enhance": [stall], "dehaze": [output(png(2))]})
    client = BaiduEnhancer(session, lambda: cfg)
    stage_task = task()
    monkeypatch.setattr(client, "_budget", lambda *_: 0.05)
    value = await client.apply(stage_task, img, tmp_path, cfg.enhance, EnhanceState())
    assert value.read_bytes() == png(2)
    assert stage_task.runtime["color_enhance"]["failures"] == ["timeout"]
    assert stage_task.runtime["dehaze"]["succeeded"] == 1

    async def cancelled():
        raise asyncio.CancelledError

    session = Session({"color_enhance": [cancelled]})
    with pytest.raises(asyncio.CancelledError):
        await BaiduEnhancer(session, lambda: cfg).apply(task(), img, tmp_path, cfg.enhance, EnhanceState())
    assert len(session.calls) == 2


@pytest.mark.asyncio
async def test_upscale_checks_delivery_limit_before_replacing_previous_stage(tmp_path):
    img = tmp_path / "in.png"
    img.write_bytes(png())
    cfg = config(["enable_upscale"])
    session = Session({UPSCALE: [output(png(size=(64, 64)) + b"x" * 200)]})
    current_task = task()
    current_task.runtime[BAIDU_MAX_OUTPUT_BYTES] = 150
    result = await BaiduUpscaler(session, lambda: cfg).apply(
        current_task, img, tmp_path, cfg.upscale, UpscaleState(),
    )
    assert result is img and list(tmp_path.iterdir()) == [img]
    assert current_task.runtime["upscale"]["skipped"] == ["output_oversize"]
    assert current_task.errors == []
