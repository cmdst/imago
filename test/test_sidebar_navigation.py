"""Check the plugin's sidebar declarations without importing the host."""
from __future__ import annotations

import json
from pathlib import Path
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]


class SidebarNavigationContractTests(unittest.TestCase):
    def setUp(self):
        self.metadata = yaml.safe_load((ROOT / "metadata.yaml").read_text(encoding="utf-8"))

    def test_sidebar_declares_brand_title_for_existing_webui_route(self):
        self.assertEqual(self.metadata["name"], "imago_fusion")
        self.assertEqual(self.metadata["display_name"], "IMAGO·FUSION")
        pages = self.metadata["pages"]
        self.assertEqual([page["name"] for page in pages], ["webui"])
        self.assertEqual(pages[0]["title"], "IMAGO·FUSION")

    def test_webui_declarations_point_to_packaged_view(self):
        page = next(page for page in self.metadata["pages"] if page["name"] == "webui")
        view_dir = ROOT / "pages" / page["name"]
        view = json.loads((view_dir / "_page.json").read_text(encoding="utf-8"))
        self.assertTrue((view_dir / "index.html").is_file())
        self.assertEqual(view["title"], "IMAGO·FUSION 管理台")
        self.assertTrue(page["description"].strip())
        self.assertEqual(page["description"], view["description"])
