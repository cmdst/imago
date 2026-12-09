"""Isolated browser fixture: no AstrBot boot, credentials, or production data."""
from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import logging
import socket
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from hypercorn.asyncio import serve
from hypercorn.config import Config as ServerConfig
from PIL import Image
from quart import Quart, Response
from markupsafe import escape

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
WEBUI = ROOT / "pages" / "webui"

# The checkout directory need not be named imago_fusion. Load only its package,
# stores and real handler module; do not import main.py or initialize AstrBot.
spec = importlib.util.spec_from_file_location(
    "imago_fusion", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
)
package = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = package
spec.loader.exec_module(package)

from imago_fusion.core.credential_binding import CredentialBindings
from imago_fusion.core.models import QuotaConfig
from imago_fusion.integrations.web_api import PageAPI
from imago_fusion.services.persona_store import PersonaStore
from imago_fusion.services.quota_store import QuotaStore

PREFIX = "/api/v1/plugins/extensions/imago_fusion/"


class FixtureConfig(dict):
    def __init__(self, path, values):
        super().__init__(values)
        self.path = path

    def save_config(self):
        self.path.write_text(json.dumps(self), encoding="utf-8")


class ProviderFixture:
    def meta(self):
        return SimpleNamespace(id="fixture-provider", model="fixture-model", type="chat_completion")


class ProviderFixtureSecondary:
    def meta(self):
        return SimpleNamespace(id="fixture-aux", model="fixture-alt", type="chat_completion")


def make_image():
    result = io.BytesIO()
    Image.new("RGB", (480, 240), color=(34, 76, 112)).save(result, format="PNG")
    return result.getvalue()


class FixturePlugin:
    def __init__(self, root, scenario):
        self.store = PersonaStore(root)
        self.quota_store = QuotaStore(root, today_provider=lambda: "2026-01-01")
        self.bindings = CredentialBindings(root)
        self.scenario = scenario
        self.context = SimpleNamespace(get_all_providers=self.get_all_providers)
        providers = [
            {"id": "fixture-node", "api_type": "astrbot_native", "astrbot_provider_id": "fixture-provider"}
        ] if scenario != "empty" else []
        if scenario == "writes":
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
            self.store.update_task_manifest(
                task_id, state="succeeded", kind="generic",
                outputs=[{"file": name, "size": len(image)}],
                image_delivery={"attempted": True, "success": True},
            )
        self.raw_config = FixtureConfig(root / "config.json", {"providers": providers})

    def get_all_providers(self):
        if self.scenario == "error":
            # Fail inside the real snapshot, not at an HTTP interception layer.
            raise RuntimeError("fixture provider discovery unavailable")
        return [ProviderFixture(), ProviderFixtureSecondary()]

    async def list_persona_ids(self):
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


def create_app(plugin, sdk):
    api = PageAPI(plugin)
    app = Quart(__name__)
    app.logger.disabled = True
    for route, method, handler in (
        ("providers", "GET", api.providers),
        ("providers/save", "POST", api.save_providers),
        ("providers/rename", "POST", api.rename_provider),
        ("quotas", "GET", api.quotas),
        ("quotas/save", "POST", api.save_quotas),
        ("personas", "GET", api.personas),
        ("personas/create", "POST", api.create_local_persona),
        ("personas/delete", "POST", api.delete_local_persona),
        ("detail", "GET", api.detail),
        ("upload", "POST", api.upload),
        ("delete", "POST", api.delete),
        ("preview", "GET", api.preview),
        ("rebuild", "POST", api.rebuild),
        ("summary", "POST", api.set_summary),
        ("tasks", "GET", api.tasks),
        ("task-image", "GET", api.task_image),
    ):
        app.add_url_rule(PREFIX + route, route, handler, methods=[method])

    @app.get("/")
    async def parent_page():
        title = escape(json.loads((WEBUI / "_page.json").read_text(encoding="utf-8"))["title"])
        return Response(
            '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<style>html,body{margin:0;height:100%}iframe{display:block;border:0;width:100%;height:100%}</style>'
            f'<iframe title="{title}" referrerpolicy="no-referrer" sandbox="allow-scripts allow-forms allow-downloads"></iframe>'
            '<script src="/host.js"></script>',
            content_type="text/html; charset=utf-8",
        )

    @app.get("/host.js")
    async def parent_bridge():
        return Response((HERE / "host.js").read_bytes(), content_type="text/javascript; charset=utf-8")

    @app.get("/sdk.js")
    async def child_bridge():
        return Response(sdk, content_type="text/javascript; charset=utf-8")

    @app.get("/pages/index.html")
    async def child_page():
        html = (WEBUI / "index.html").read_text(encoding="utf-8")
        html = html.replace("</head>", '<script src="/sdk.js"></script></head>', 1)
        return Response(html, content_type="text/html; charset=utf-8")

    @app.get("/pages/<name>")
    async def child_asset(name):
        content_type = {"app.js": "text/javascript", "style.css": "text/css"}.get(name)
        if content_type is None:
            return Response(status=404)
        return Response((WEBUI / name).read_bytes(), content_type=f"{content_type}; charset=utf-8")

    return app


def run():
    sdk = Path(sys.argv[1]).read_bytes()
    with TemporaryDirectory(prefix="imago-browser-data-") as temporary, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        app = create_app(FixturePlugin(Path(temporary), sys.argv[2]), sdk)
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
