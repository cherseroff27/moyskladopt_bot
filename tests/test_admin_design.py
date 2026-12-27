"""Contract checks for shared cabinet markup; no browser, DB or network needed."""
from html.parser import HTMLParser
from pathlib import Path
import unittest

WEB = Path(__file__).resolve().parents[1] / "app" / "web"


class Markup(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.tags = []
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


class AdminDesignTests(unittest.TestCase):
    def setUp(self):
        admin = (WEB / "admin.html").read_text(encoding="utf-8")
        classification = (WEB / "classification.html").read_text(encoding="utf-8")
        self.markup = Markup(admin.replace("<!-- CLASSIFICATION_SECTION -->", classification))
        self.ids = {attrs["id"]: attrs for _, attrs in self.markup.tags if "id" in attrs}

    def test_shared_ids_are_unique_and_labels_resolve(self):
        ids = [attrs["id"] for _, attrs in self.markup.tags if "id" in attrs]
        self.assertEqual(len(ids), len(set(ids)))
        for _, attrs in self.markup.tags:
            for name in ("aria-labelledby", "aria-describedby", "for"):
                for value in attrs.get(name, "").split():
                    self.assertIn(value, self.ids)

    def test_privileged_sections_and_overview_start_hidden(self):
        for name in ("workspace", "overview-admin", "overview-health", "overview-refresh",
                     "supply-nav", "registration-nav", "system-nav", "supply-module",
                     "registration-module", "system-module", "admin-reset"):
            self.assertIn("hidden", self.ids[name], name)

    def test_theme_accessibility_and_local_assets(self):
        self.assertEqual(self.ids["theme-toggle"]["aria-pressed"], "false")
        self.assertIn("aria-label", self.ids["theme-toggle"])
        for tag, attrs in self.markup.tags:
            self.assertFalse(any(key.startswith("on") for key in attrs))
            if tag == "script":
                self.assertTrue(attrs.get("src", "").startswith("/"))
            if tag == "link" and attrs.get("rel") == "stylesheet":
                self.assertTrue(attrs.get("href", "").startswith("/"))
        css = (WEB / "admin.css").read_text(encoding="utf-8")
        self.assertIn('data-theme="dark"', css)
        self.assertIn("prefers-reduced-motion: reduce", css)
        self.assertIn("[hidden]", css)

    def test_batch_selection_contract(self):
        for name in ("class-batch-mode", "batch-hint", "batch-count", "batch-size",
                     "batch-page-all", "batch-clear", "batch-selected-list", "batch-toolbar",
                     "queue", "batch-panel", "batch-baskets", "batch-add", "batch-none", "batch-defer"):
            self.assertIn(name, self.ids)
        for name in ("batch-toolbar", "batch-panel", "batch-hint"):
            self.assertIn("hidden", self.ids[name])
        for name in ("batch-add", "batch-none", "batch-defer"):
            self.assertIn("disabled", self.ids[name])

    def test_sorting_station_session_metrics_and_focus(self):
        for name in ("class-session", "class-combo", "class-best", "class-combo-next",
                     "class-combo-panel", "class-combo-progress", "class-particles", "class-focus"):
            self.assertIn(name, self.ids)
        self.assertEqual(self.ids["class-focus"]["aria-pressed"], "false")
        self.assertEqual(self.ids["class-combo-progress"]["value"], "0")
        self.assertIn("aria-label", self.ids["class-combo-progress"])
        self.assertEqual(self.ids["class-particles"]["aria-hidden"], "true")
        classes = {name for _, attrs in self.markup.tags for name in attrs.get("class", "").split()}
        self.assertTrue({"conveyor-stage", "belt-track", "station-shortcuts", "station-console"} <= classes)
