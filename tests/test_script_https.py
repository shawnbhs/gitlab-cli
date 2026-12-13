"""Offline checks for authenticated transport in standalone scripts."""

import io
import unittest
import urllib.request
from email.message import Message
from unittest.mock import patch

from scripts import capture_shapes, verify_mirror
from tests import _home_guard


def setUpModule():
    _home_guard.activate()


def tearDownModule():
    _home_guard.deactivate()



UNSAFE_BASES = (
    "http://gitlab.example.invalid",
    "https:///no-host",
    "https://user@gitlab.example.invalid",
    "https://gitlab.example.invalid:invalid",
    "https://gitlab.example.invalid?query=1",
    "https://gitlab.example.invalid#fragment",
)


class ScriptHTTPS(unittest.TestCase):
    def test_mirror_refuses_unsafe_base_before_building_request(self):
        with patch.object(verify_mirror.urllib.request, "Request") as request, patch.object(
            verify_mirror.urllib.request.OpenerDirector, "open", side_effect=AssertionError
        ):
            for base in UNSAFE_BASES:
                with self.subTest(base=base), self.assertRaisesRegex(
                    verify_mirror.OperationalError, "HTTPS"
                ):
                    verify_mirror.api_request(base, "/api/v4/user", "fixture")
            request.assert_not_called()

    def test_mirror_requires_absolute_api_path(self):
        with patch.object(urllib.request.OpenerDirector, "open", side_effect=AssertionError) as send:
            with self.assertRaisesRegex(verify_mirror.OperationalError, "path"):
                verify_mirror.api_request("https://gitlab.example.invalid", "api/v4/user", "fixture")
            send.assert_not_called()

    def test_capture_refuses_unsafe_base_before_creating_session(self):
        with patch.object(capture_shapes.requests, "Session") as session:
            for base in UNSAFE_BASES:
                with self.subTest(base=base), self.assertRaisesRegex(ValueError, "HTTPS"):
                    capture_shapes.Capture("inst1", base, {}, capture_shapes.Sanitizer([]))
            session.assert_not_called()


    def test_mirror_redirect_is_not_followed(self):
        calls = []

        def response_for(request):
            calls.append(request.full_url)
            headers = Message()
            headers["Location"] = "/api/v4/new-route"
            response = urllib.response.addinfourl(io.BytesIO(b'{}'), headers,
                                                   request.full_url, 302 if len(calls) == 1 else 200)
            response.msg = "fixture response"
            return response

        base = "https://gitlab.example.invalid"
        with patch.object(urllib.request.HTTPSHandler, "https_open", side_effect=response_for):
            result = verify_mirror.probe_rename(base, "fixture", "group/project")
        self.assertEqual(calls, [base + "/api/v4/projects/group%2Fproject"])
        self.assertEqual(result, {"status": 302, "verdict": "unknown", "current_path": None})

    def test_capture_marks_redirect_unavailable_without_parsing_it(self):
        cap = capture_shapes.Capture("inst1", "https://gitlab.example.invalid", {},
                                     capture_shapes.Sanitizer([]))
        self.addCleanup(cap.session.close)
        with patch.object(cap.session, "get") as get:
            get.return_value.status_code = 302
            get.return_value.json.return_value = {"id": 1}
            self.assertIsNone(cap.get("user", "/user"))
            get.assert_called_once_with("https://gitlab.example.invalid/api/v4/user",
                                        params=None, timeout=capture_shapes.TIMEOUT,
                                        allow_redirects=False)
            get.return_value.json.assert_not_called()
        self.assertEqual(cap.raw, {})
        self.assertEqual(cap.meta[0]["error"], "http 302")

    def test_mirror_accepts_https_with_port_and_base_path(self):
        def response_for(request):
            self.assertEqual(request.full_url, base + "/api/v4/user?page=2")
            response = urllib.response.addinfourl(io.BytesIO(b'{"id": 1}'), Message(),
                                                   request.full_url, 200)
            response.msg = "fixture response"
            return response

        base = "https://gitlab.example.invalid:8443/gitlab"
        with patch.object(urllib.request.HTTPSHandler, "https_open", side_effect=response_for):
            result = verify_mirror.api_request(base, "/api/v4/user", "fixture", {"page": 2})
        self.assertEqual(result, (200, {"id": 1}, {}))

    def test_capture_accepts_https_with_port_and_base_path(self):
        cap = capture_shapes.Capture("inst1", "https://gitlab.example.invalid:8443/gitlab/", {},
                                     capture_shapes.Sanitizer([]))
        self.addCleanup(cap.session.close)
        with patch.object(cap.session, "get") as get:
            get.return_value.status_code = 200
            get.return_value.json.return_value = {"id": 1}
            self.assertEqual(cap.get("user", "/user"), {"id": 1})
            self.assertEqual(get.call_args.args[0], "https://gitlab.example.invalid:8443/gitlab/api/v4/user")
        self.assertEqual(cap.raw, {"user": {"id": 1}})
