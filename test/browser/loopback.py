"""Isolated browser fixture: no AstrBot boot, credentials, or production data."""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import io
import json
import logging
import socket
import sys
from contextlib import asynccontextmanager, redirect_stdout
from unittest.mock import Mock, AsyncMock
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from hypercorn.asyncio import serve
from hypercorn.config import Config as ServerConfig
from PIL import Image
from fastapi import FastAPI, Request
from fastapi.responses import Response
from markupsafe import escape

from dashboard_contract import load_dashboard_contract

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
WEBUI = ROOT / "pages" / "webui"

# Derive the isolated development checkout from the explicitly supplied SDK.
# Reserve stdout for the ephemeral listener port, not import-time framework logs.
sys.path.insert(0, str(Path(sys.argv[1]).resolve().parents[2]))
with redirect_stdout(sys.stderr):
    from astrbot.api.web import PluginRequest, bind_request_context
    from astrbot.api.provider import DecisionBooleanAnswer, DecisionProvider, LLMResponse, Provider, ProviderType
    from astrbot.core.provider.decision import DecisionService
    from astrbot.core.star.context import Context

spec = importlib.util.spec_from_file_location(
    "imago_fusion", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
)
package = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = package
spec.loader.exec_module(package)

from imago_fusion.core.config import load_config
from imago_fusion.core.models import DrawTask, GenerationRequest, ImageInput, ImageResult, TaskState
from imago_fusion.services.scheduler import TaskScheduler
from imago_fusion.core.credential_binding import CredentialBindings
from imago_fusion.core.models import QuotaConfig
from imago_fusion.integrations.playground import PlaygroundError
from imago_fusion.integrations.web_api import PageAPI
from imago_fusion.services.persona_store import PersonaStore
from imago_fusion.services.quota_store import QuotaStore

PREFIX = "/api/v1/plugins/extensions/imago_fusion/"
REAL_PREPARE = {"v160", "v161", "v171", "v180"}
REAL_PLAYGROUND = REAL_PREPARE | {"v155"}


def changed_paths(baseline, current, prefix=()):
    """Return config paths only, so no config values OR credentials reach the runner."""
    if isinstance(baseline, dict) and isinstance(current, dict):
        shared = baseline.keys() & current.keys()
        for key in baseline.keys() ^ current.keys():
            yield (*prefix, key)
        for key in shared:
            yield from changed_paths(baseline[key], current[key], (*prefix, key))
    elif isinstance(baseline, list) and isinstance(current, list) and len(baseline) == len(current):
        for index, (old, new) in enumerate(zip(baseline, current)):
            yield from changed_paths(old, new, (*prefix, str(index)))
    elif type(baseline) is not type(current) or baseline != current:
        yield prefix


class FixtureConfig(dict):
    def __init__(self, path, values, *, fail_once=False):
        super().__init__(values)
        self.path = path
        self.writes = 0
        self.fail_once = fail_once
        self._write()

    def _write(self):
        self.path.write_text(json.dumps(self), encoding="utf-8")

    def save_config(self):
        self._write()
        self.writes += 1
        if self.fail_once:
            self.fail_once = False
            raise OSError("fixture failure after first disk write")


class FakeProbeUpstream:
    def __init__(self, scenario):
        self.scenario = scenario
        self.resolves = 0
        self.requests = 0
        self.valid_requests = 0

    async def resolve(self, url, *, block_private):
        # This substitution never performs DNS; production policy remains in node_probe.
        self.resolves += 1
        return url, None

    def session(self, **_options):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        pass

    def get(self, url, *, headers, allow_redirects, **options):
        self.requests += 1
        valid = (
            url == "https://fixture.invalid/v1/models" and not allow_redirects and not options
            and headers.get("Authorization") == "Bearer synthetic-fixture-only"
        )
        self.valid_requests += int(valid)
        return self._respond(valid)

    @staticmethod
    async def _body(_size):
        yield json.dumps({"data": [{"id": name} for name in (
            "aurora-v1", "aurora-v2", "nebula-v1", "aurora-v2",
        )]}).encode()

    @asynccontextmanager
    async def _respond(self, valid):
        status = 200 if valid and self.scenario != "probe-rejected" else 401
        yield SimpleNamespace(status=status, content_length=None, content=SimpleNamespace(iter_chunked=self._body))


class ProviderFixture:
    def meta(self):
        return SimpleNamespace(id="fixture-provider", model="fixture-model", type="chat_completion")


class ProviderFixtureSecondary:
    def meta(self):
        return SimpleNamespace(id="fixture-aux", model="fixture-alt", type="chat_completion")


def make_image(color=(34, 76, 112)):
    result = io.BytesIO()
    Image.new("RGB", (480, 240), color=color).save(result, format="PNG")
    return result.getvalue()


def setup_decision(context):
    # Use the real DecisionService (including its provider type check); no network.
    async def ask(questions, state):
        choices = {f"ref_{c['index']}": c for c in state["candidates"]}
        assert set(questions) == set(choices)
        return {key: DecisionBooleanAnswer(probability=0.95 if state["prompt"] in c["tags"] else 0.0)
                for key, c in choices.items()}

    provider = Mock(spec=DecisionProvider)
    provider.meta.return_value = SimpleNamespace(id="fixture-decision", type="openai_decision",
                                                 model="fixture-model", provider_type=ProviderType.DECISION)
    provider.provider_config = {}
    provider.ask = ask
    providers = {"fixture-decision": provider,
                 "fixture-aux": SimpleNamespace(provider_config={"modalities": ["image"]})}
    context.provider_manager = SimpleNamespace(
        decision_provider_insts=[provider],
        get_provider_by_id=AsyncMock(side_effect=providers.get),
    )
    context.decision = DecisionService(context.provider_manager)
    context.llm_generate = AsyncMock(return_value=SimpleNamespace(
        completion_text=json.dumps({"tags": ["婚纱"], "note": "白色礼服"}, ensure_ascii=False),
    ))


class StudioProvider(Provider):
    """Only v180 uses this local Provider through the host's real Context.llm_generate."""

    def __init__(self):
        super().__init__({"id": "fixture-aux", "modalities": ["text", "image"]}, {})
        self.set_model("fixture-alt")
        self.text_probes = self.vision_probes = 0

    def meta(self):
        return SimpleNamespace(id="fixture-aux", model=self.get_model(), type="chat_completion",
                               provider_type=ProviderType.CHAT_COMPLETION)

    def get_current_key(self):
        return ""

    def set_key(self, key):
        raise AssertionError("offline provider")

    async def get_models(self):
        return [self.get_model()]

    @staticmethod
    def read_blocks(url):
        # Decode the actual randomized challenge, not an answer from the prompt or fixture.
        colors = {(255, 0, 0): "红", (0, 255, 0): "绿", (0, 0, 255): "蓝",
                  (255, 255, 0): "黄", (0, 0, 0): "黑", (255, 255, 255): "白"}
        assert url.startswith("data:image/png;base64,")
        with Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1], validate=True))) as image:
            assert image.format == "PNG" and image.size == (96, 96) and image.mode == "RGB"
            return "".join(colors[image.getpixel((x, y))] for y in (24, 72) for x in (24, 72))

    async def text_chat(self, *, system_prompt="", image_urls=None, **kwargs):
        if "IMAGO probe" in system_prompt:
            if image_urls:
                [url] = image_urls
                answer = self.read_blocks(url)
                self.vision_probes += 1
            else:
                answer = "OK"
                self.text_probes += 1
        elif image_urls:
            [url] = image_urls
            assert url.startswith("data:image/jpeg;base64,")
            with Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1], validate=True))) as image:
                assert image.format == "JPEG" and image.size == (280, 140)
                image.verify()
            answer = '{"tags":["海湾","余晖"],"note":"岸边薄暮"}'
        elif '"parameters"' in system_prompt:
            answer = '{"scene":"wide sunset","parameters":{"aspect_ratio":"16:9","thinking":"medium"}}'
        else:
            raise AssertionError("unexpected offline request")
        return LLMResponse(role="assistant", completion_text=answer)


def setup_studio(context):
    provider = StudioProvider()
    registry = {provider.meta().id: provider}
    context.provider_manager = SimpleNamespace(
        decision_provider_insts=[], provider_insts=[provider], inst_map=registry,
        get_provider_by_id=AsyncMock(side_effect=registry.get),
    )
    context.get_all_providers = Context.get_all_providers.__get__(context)
    context.llm_generate = Context.llm_generate.__get__(context)
    return provider


class FixturePlugin:
    def __init__(self, root, scenario):
        self.store = PersonaStore(root)
        self.quota_store = QuotaStore(root, today_provider=lambda: "2026-01-01")
        self.bindings = CredentialBindings(root)
        self.scenario = scenario
        self.upstream = FakeProbeUpstream(scenario)
        self.generation_requests = 0
        self.context = SimpleNamespace(get_all_providers=self.get_all_providers)
        providers = [
            {"id": "fixture-node", "api_type": "astrbot_native", "astrbot_provider_id": "fixture-provider"}
        ] if scenario != "empty" else []
        if scenario in REAL_PLAYGROUND or scenario in {"writes", "probe", "probe-rejected", "toggle", "toggle-fail"}:
            host = "https://fixture.invalid/v1"
            keys = ["synthetic-fixture-only"]
            providers.append({"id": "fixture-http", "api_type": "openai_image", "base_url": host, "api_keys": keys})
            assert self.bindings.remember("fixture-http", host, keys)[0]
            # Not an existing config node: only the real binding validator sees this rename conflict.
            assert self.bindings.remember("fixture-reserved", host, keys)[0]
            self.store.set_primary_provider_id("fixture-http")
        if scenario == "confirmations":
            providers[0]["api_keys"] = ["synthetic-dormant-fixture-only"]
            self.quota_store.adjust("fixture-user", "set", 7, QuotaConfig())
        if scenario == "media":
            image = make_image()
            task_id, name = "a1" * 8, "fixture.png"
            (self.store.task_output_dir(task_id) / name).write_bytes(image)
            other = make_image((120, 62, 72))
            (self.store.task_output_dir(task_id) / 'other.png').write_bytes(other)
            self.store.update_task_manifest(
                task_id, state="succeeded", kind="draw",
                outputs=[{"file": name, "size": len(image)}, {"file": "other.png", "size": len(other)}],
                image_delivery={"attempted": True, "success": True},
            )
        if scenario == "v155":
            self.store.update_task_manifest(
                "a1" * 8, state="failed", kind="playground", playground_mode="t2i",
                error_code="fixture_failed", error_message="fixture failure reason",
                final_prompt="fixture legacy prompt", reference_count=2,
            )
        if scenario in {"persona-race", "v155", "v160", "v161", "v171"}:
            for persona_id in self._fixture_names():
                directory = self.store.persona_dir(persona_id)
                directory.mkdir(parents=True)
                (directory / "shared.png").write_bytes(make_image())
                self.store.set_summary(persona_id, "", f"{persona_id}-summary", manual=True)
            if scenario == "persona-race":
                (self.store.persona_dir("persona-a") / "a-only.png").write_bytes(make_image())
        config = {"providers": providers}
        if scenario in {"v160", "v161", "v171"}:
            setup_decision(self.context)
            providers[1]["reference_image_limit"] = 1
            config["optimizer_config"] = {"vision_provider_id": "fixture-aux"}
            self.store.add_reference("persona-a", make_image((50, 73, 135)), "image/png")
            if scenario == "v171":
                config["persona_config"] = {}  # Compare the saved leaf against a missing max_companions.
                providers[1]["reference_image_limit"] = 6
                config["optimizer_config"]["optimizer_provider_id"] = "fixture-aux"
                for name in self._fixture_names():
                    for row in self.store.list_references(name):
                        self.store.update_reference(name, row["name"], {"pinned": True})

                def collage(**request):
                    names = self._fixture_names()
                    assert not request["image_urls"] and all(name in request["prompt"] for name in names)
                    cast = [{"name": name, "action": "holds the umbrella" if i == 1 else "",
                             "outfit": "blue dress" if i == 1 else ""} for i, name in enumerate(names)]
                    return SimpleNamespace(completion_text=json.dumps({"scene": "By the sea", "characters": cast}))

                self.context.llm_generate.side_effect = collage
            if scenario == "v161":
                providers[1]["reference_image_limit"] = 4
                config["reference_decision_config"] = {"enable": True, "provider_id": "fixture-decision"}
                self.store.update_reference("persona-a", "shared.png", {"pinned": True})
                outfit = next(row for row in self.store.list_references("persona-a") if not row["pinned"])
                self.store.update_reference("persona-a", outfit["name"], {"tags": ["婚纱"]})
                config["task_config"] = {"inject_reference_note": True}
                config["optimizer_config"]["optimizer_provider_id"] = "fixture-aux"

                def respond(**request):
                    if "external_uses" in request.get("system_prompt", ""):
                        assert not request["image_urls"]
                        answer = {"scene": "Sunset walk", "external_uses": [
                            "Use the dress only; ignore the <wearer> and the three-view layout.",
                            "Take only the light and atmosphere, not the setting.",
                        ]}
                    else:
                        answer = {"tags": ["婚纱", "海边"], "note": "海边落日"}
                    return SimpleNamespace(completion_text=json.dumps(answer, ensure_ascii=False))

                self.context.llm_generate.side_effect = respond
        if scenario == "v180":
            self.studio = setup_studio(self.context)
            config.update(
                optimizer_config={"optimizer_provider_id": "fixture-aux", "vision_provider_id": "fixture-aux"},
                prompt_config={}, reference_compress_config={}, finished_library_config={},
            )
        if scenario in {"toggle", "toggle-fail"}:
            providers[0].update(enabled=True, stream=False)
            providers[1].update(enabled=True, enable_proxy=False, model="saved-http-model")
        if scenario == "settings":
            # Observe each leaf on success; settings-fail still exercises rollback of a missing group.
            config["optimizer_config"] = {}
        if scenario in {"settings", "settings-fail"}:
            config["task_config"] = {"debug_mode": False, "max_concurrent_tasks": 3}
            config["reference_compress_config"] = {"enable": True, "max_edge": 1536}
            config["baidu_config"] = {"api_key": "synthetic-baidu-key", "secret_key": "synthetic-baidu-secret"}
        self.raw_config = FixtureConfig(
            root / "config.json", config, fail_once=scenario in {"toggle-fail", "settings-fail"},
        )
        self.initial_config = json.loads(self.raw_config.path.read_bytes())
        self.initial_bindings = self._binding_bytes()
        if scenario in REAL_PLAYGROUND:
            self.scheduler = TaskScheduler(lambda: load_config(self.raw_config), self, self.finish, lambda *args: None,
                                           bindings=self.bindings)

    async def _character_registry(self):
        return {name: name for name in await self.list_persona_ids()}

    def _companion_capacity(self, cfg):
        from imago_fusion.main import ImagoFusion
        return ImagoFusion._companion_capacity(self, cfg)

    async def _prepare(self, task):
        if self.scenario in REAL_PREPARE:
            from imago_fusion.main import ImagoFusion
            instance = object.__new__(ImagoFusion)
            instance.__dict__.update(self.__dict__)
            return await instance._prepare(task)
        task.runtime["original_user_prompt"] = task.request.prompt
        if task.persona_id:
            picture = make_image((55, 33, 88))
            task.runtime["persona_references"] = [ImageInput(picture, "image/png", "shared.png")]

    def post(self, _url, **_kwargs):
        self.generation_requests += 1
        if self.scenario == "v180":
            payload = _kwargs["json"]
            assert _url == "https://fixture.invalid/v1/images/generations"
            assert payload["size"] == "1024x1536" and payload["complexity"] == "high"
        return self._image_response()

    @asynccontextmanager
    async def _image_response(self):
        async def response(content_type=None):
            return {"data": [{"b64_json": base64.b64encode(make_image()).decode("ascii")}]}
        yield SimpleNamespace(status=200, json=response)

    async def finish(self, task, results):
        if not results:
            return False
        image, name = make_image(), "fixture-output.png"
        (self.store.task_output_dir(task.id) / name).write_bytes(image)
        task.runtime["playground_output"] = (name, "image/png")
        return SimpleNamespace(success=True, generation_success=True, usable_output_count=1)

    async def _finalize_task(self, task):
        task.runtime["playground_elapsed_ms"] = 10
        self.store.task_diagnostics(task, {
            "kind": task.kind, "state": task.state.value, "playground_mode": task.runtime["playground_mode"],
            "playground_delivery": {"attempted": True, "success": task.state == TaskState.SUCCEEDED},
            "outputs": [{"file": "fixture-output.png", "size": len(make_image())}],
        })

    def _binding_bytes(self):
        # Equality stays local; no binding metadata is sent to Chromium.
        path = self.bindings.path
        return path.read_bytes() if path.is_file() else None

    def observations(self):
        raw = self.raw_config
        disk = json.loads(raw.path.read_bytes())
        return {
            "changedConfigPaths": sorted("/".join(path) for path in changed_paths(self.initial_config, disk)),
            "diskMatchesMemory": disk == raw,
            "bindingsChanged": self.initial_bindings != self._binding_bytes(),
            "writes": raw.writes,
            "probeResolves": self.upstream.resolves,
            "probeRequests": self.upstream.requests,
            "validProbeRequests": self.upstream.valid_requests,
            "generationRequests": self.generation_requests,
            **({"textProbes": self.studio.text_probes, "visionProbes": self.studio.vision_probes}
               if self.scenario == "v180" else {}),
        }

    def get_all_providers(self):
        if self.scenario == "error":
            # Fail inside the real snapshot, not at an HTTP interception layer.
            raise RuntimeError("fixture provider discovery unavailable")
        return [ProviderFixture(), ProviderFixtureSecondary()]

    def _fixture_names(self):
        return ["persona-" + name for name in ("abcdef" if self.scenario == "v171" else "ab")]

    async def list_persona_ids(self):
        if self.scenario in {"persona-race", "v155", "v160", "v161", "v171"}:
            return self._fixture_names()
        return ["fixture-astrbot"] if self.scenario == "media" else []

    async def get_persona_prompt(self, persona_id):
        return ""

    async def rebuild_summary(self, storage_id, *, reference_names):
        # Substitute only the model call. Cover selected-reference validation in
        # PageAPI and persist the deterministic outcome through the real store.
        if len(reference_names) != 1:
            raise ValueError("fixture expects one selected reference")
        item = self.store.set_summary(storage_id, "", "fixture-automatic-summary", manual=False)
        return item["summary"]


class FixturePlayground:
    """Deterministic end of the browser contract; real pipeline is tested separately."""

    def __init__(self, plugin):
        self.plugin = plugin

    async def preview_prompt(self, body):
        if not body.get("prompt") or body.get("mode") not in {"t2i", "i2i", "persona"}:
            raise PlaygroundError("请输入画面描述", 400, "invalid_prompt")
        return {
            "success": True, "ok": True, "final_prompt": f'fixture-outbound: {body["prompt"]}',
            "layers": [{"tag": "用户描述", "text": body["prompt"]}],
            "reference_stats": {"count": len(body.get("reference_images", [])), "raw_kb": 0,
                                "estimated_kb": 0, "compress_enabled": True},
        }

    async def generate(self, body):
        preview = await self.preview_prompt(body)
        self.plugin.generation_requests += 1
        task_id = "b2" * 8
        image, name = make_image(), "playground.png"
        (self.plugin.store.task_output_dir(task_id) / name).write_bytes(image)
        self.plugin.store.update_task_manifest(
            task_id, state="succeeded", kind="playground", node_id="fixture-node", model="fixture-model",
            final_prompt=preview["final_prompt"], elapsed_ms=5,
            outputs=[{"file": name, "size": len(image)}],
            playground_delivery={"attempted": True, "success": True},
        )
        return {**preview, "task_id": task_id, "node_id": "fixture-node", "model": "fixture-model",
                "elapsed_ms": 5, "image": {"mime_type": "image/png", "data_url":
                    "data:image/png;base64," + base64.b64encode(image).decode("ascii")}}


def create_app(plugin, sdk, dashboard):
    api = PageAPI(plugin, probe_session_factory=plugin.upstream.session, probe_resolver=plugin.upstream.resolve)
    if plugin.scenario not in REAL_PLAYGROUND:
        for operation in ("preview_prompt", "generate"):
            setattr(api._playground, operation, getattr(FixturePlayground(plugin), operation))
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    host = SimpleNamespace(registered_web_apis=[])
    host.register_web_api = Context.register_web_api.__get__(host)
    api.register(host)
    [(route, handler, methods, _)] = host.registered_web_apis
    assert route == "/imago_fusion/<path:subpath>"

    @app.api_route(PREFIX + "{subpath:path}", methods=methods)
    async def extension(subpath: str, request: Request):
        with bind_request_context(PluginRequest(request, path_params={"subpath": subpath}, plugin_name="imago_fusion")):
            return await handler(subpath=subpath)

    @app.get("/fixture-observations")
    async def observations():
        return plugin.observations()

    @app.get("/")
    async def parent_page():
        title = escape(json.loads((WEBUI / "_page.json").read_text(encoding="utf-8"))["title"])
        return Response(
            '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<style>html,body{margin:0;height:100%}iframe{display:block;border:0;width:100%;height:100%}</style>'
            f'<iframe title="{title}" referrerpolicy="{escape(dashboard.referrer_policy)}" '
            f'sandbox="{escape(dashboard.sandbox)}"></iframe><script src="/host.js"></script>',
            media_type="text/html",
        )

    @app.get("/host.js")
    async def parent_bridge():
        host = (HERE / "host.js").read_text(encoding="utf-8")
        script = host.replace("// @fixture:dashboard-contract", dashboard.script, 1)
        return Response(script, media_type="text/javascript")

    @app.get("/api/plugin/page/bridge-sdk.js")
    async def child_bridge():
        return Response(sdk, media_type="text/javascript")

    @app.get("/pages/index.html")
    async def child_page():
        html = (WEBUI / "index.html").read_text(encoding="utf-8")
        sdk_url = "/api/plugin/page/bridge-sdk.js"
        if sdk_url not in html:
            html = html.replace("</body>", f'<script src="{sdk_url}"></script></body>', 1)
        return Response(html, media_type="text/html")

    @app.get("/pages/{name}")
    async def child_asset(name):
        content_type = {"app.js": "text/javascript", "style.css": "text/css"}.get(name)
        if content_type is None:
            return Response(status_code=404)
        return Response((WEBUI / name).read_bytes(), media_type=content_type)

    return app


def run():
    sdk_path, scenario, dashboard_path = sys.argv[1:4]
    sdk = Path(sdk_path).read_bytes()
    dashboard = load_dashboard_contract(Path(dashboard_path))
    with TemporaryDirectory(prefix="imago-browser-data-") as temporary, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        app = create_app(FixturePlugin(Path(temporary), scenario), sdk, dashboard)
        config = ServerConfig()
        # Inherit the already bound ephemeral listener, avoiding a port-selection race.
        config.bind = [f"fd://{listener.fileno()}"]
        config.accesslog = None
        config.errorlog = None
        logging.disable(logging.CRITICAL)
        print(listener.getsockname()[1], flush=True)
        asyncio.run(serve(app, config))


if __name__ == "__main__":
    run()
