"""Stored instance URLs must be safe to show without losing the repair path."""

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import _bootstrap  # noqa: F401
from tests import _home_guard

import error_catalog
import instances


def setUpModule():
    _home_guard.activate()
    unittest.addModuleCleanup(_home_guard.deactivate)


class InstanceURLDisplayTests(unittest.TestCase):
    SAFE_URL = "https://git.example.net:8443/gitlab"
    STORED_URLS = (
        "https://example-user:example-pass@git.example.net",
        "https://example-user@git.example.net",
        "https://git.example.net:bad-port",
        "https://git.example.net/?example-query",
        "http://git.example.net",
    )

    def store_url(self, url):
        path = Path(instances.INSTANCES_FILE)
        path.write_text(json.dumps({
            "instances": [{"name": "DisplayLab", "url": url}],
            "active": "DisplayLab",
        }), encoding="utf-8")
        return path

    def run_screen(self, screen, answers=()):
        answers = iter(answers)
        output = io.StringIO()

        def answer(prompt=""):
            print(prompt)
            return next(answers)

        with patch("builtins.input", answer), redirect_stdout(output):
            screen()
        return output.getvalue()

    def test_picker_hides_rejected_stored_urls(self):
        for url in self.STORED_URLS:
            with self.subTest(url=url):
                self.store_url(url)
                screen = self.run_screen(instances.pick_instance, ["q"])
                self.assertIn("DisplayLab", screen)
                self.assertIn("URL hidden", screen)
                self.assertNotIn(url.split("://", 1)[1], screen)

    def test_editor_hides_rejected_urls_in_list_details_and_change_prompt(self):
        for url in self.STORED_URLS:
            with self.subTest(url=url):
                self.store_url(url)
                screen = self.run_screen(instances.pick_instance, ["e", "1", "3", "", "b", "q"])
                self.assertIn("Edit / delete:", screen)
                self.assertIn("URL     : URL hidden", screen)
                self.assertIn("New URL [URL hidden", screen)
                self.assertNotIn(url.split("://", 1)[1], screen)

    def test_rejected_stored_url_can_be_replaced_in_editor(self):
        path = self.store_url(self.STORED_URLS[0])
        self.run_screen(instances.pick_instance, ["e", "1", "3", self.SAFE_URL, "b", "q"])
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["instances"][0]["url"],
                         self.SAFE_URL)

    def test_safe_url_remains_visible_in_picker_editor_and_list_command(self):
        self.store_url(self.SAFE_URL)
        screen = self.run_screen(instances.pick_instance, ["e", "1", "3", "", "b", "q"])
        self.assertIn("git.example.net:8443/gitlab", screen)
        self.assertIn(f"New URL [{self.SAFE_URL}]", screen)
        self.assertIn(self.SAFE_URL, self.run_screen(instances.print_instances))

    def test_list_command_omits_rejected_url_and_explains_how_to_fix_it(self):
        self.store_url(self.STORED_URLS[0])
        screen = self.run_screen(instances.print_instances)
        self.assertIn("Change URL", screen)
        self.assertNotIn(self.STORED_URLS[0].split("://", 1)[1], screen)


class LFSAccessGuidanceTests(unittest.TestCase):
    def test_lfs_auth_guidance_recommends_separate_access_not_pat_scope(self):
        info = error_catalog.explain("batch response: Authorization error")
        self.assertEqual(info.code, "lfs_auth")
        self.assertIn("separately", info.fix)
        self.assertIn("git lfs pull", info.fix)
        self.assertNotIn("read_repository", info.fix)
