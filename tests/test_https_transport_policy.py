"""HTTPS policy at the instance and transport boundaries; no sockets or DNS."""

import os
import unittest
from contextlib import ExitStack
from unittest import mock

import requests

import api
import instances
from gitlab_mcp import context
from tests import _home_guard


_HOST = "gitlab.example.invalid"
_HTTPS_URL = f"https://{_HOST}/api/v4/projects"
_HTTP_URL = f"http://{_HOST}/api/v4/projects"
_FAKE_TOKEN = "fixture-only"


class HttpsTransportPolicyTests(unittest.TestCase):
    def setUp(self):
        home = _home_guard.activate()
        self.addCleanup(_home_guard.deactivate)
        patches = ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(mock.patch.dict(os.environ, {
            "HOME": home,
            "NETRC": os.devnull,
            "GITLAB_TOKEN_EXAMPLE": _FAKE_TOKEN,
        }, clear=True))
        for target in ("socket.socket.connect", "socket.socket.connect_ex",
                       "socket.getaddrinfo"):
            blocked = patches.enter_context(mock.patch(
                target, side_effect=AssertionError("real network is disabled")))
            self.addCleanup(blocked.assert_not_called)

        self.sent = []
        self.redirect_location = None
        # Keep real requests URL preparation, TLS settings and redirect handling.
        patches.enter_context(mock.patch.object(requests.adapters.HTTPAdapter, "send",
                                                autospec=True, side_effect=self._reply))
        patches.enter_context(mock.patch.object(api, "_FAILURES", []))

    def _reply(self, _adapter, request, *, verify, **_kwargs):
        self.sent.append((request.url, request.headers.get("PRIVATE-TOKEN"), verify))
        response = requests.Response()
        response.request = request
        response.url = request.url
        response.status_code = 200
        response._content = b'[{"id": 17}]'
        if request.url == _HTTPS_URL and self.redirect_location:
            response.status_code = 302
            response.headers["Location"] = self.redirect_location
            response._content = b""
        return response

    def test_internal_host_defaults_to_https(self):
        self.assertEqual(instances._normalize_url("gitlab.internal"),
                         "https://gitlab.internal")

    def test_plaintext_instance_is_refused_before_token_lookup(self):
        instance = {**_home_guard.FAKE_INSTANCE, "url": f"http://{_HOST}"}
        with mock.patch.object(instances.creds, "resolve_token", side_effect=
                               AssertionError("looked up a token for plaintext")):
            with self.assertRaisesRegex(ValueError, "(?i)https"):
                instances.build_cfg(instance)

    def test_classic_plaintext_request_does_not_reach_transport(self):
        self.assertIsNone(api.request(_HTTP_URL, {"PRIVATE-TOKEN": _FAKE_TOKEN},
                                      quiet=True))
        self.assertEqual(self.sent, [])
        self.assertEqual(api.last_failure().status, 0)
        self.assertIn("https", str(api.last_failure()).lower())

    def test_classic_https_request_exposes_json_with_tls_verification(self):
        response = api.request(_HTTPS_URL, {"PRIVATE-TOKEN": _FAKE_TOKEN}, quiet=True)
        self.assertEqual(response.json(), [{"id": 17}])
        self.assertEqual(self.sent, [(_HTTPS_URL, _FAKE_TOKEN, True)])

    def test_classic_https_to_http_redirect_does_not_reach_transport(self):
        self.redirect_location = _HTTP_URL
        response = api.request(_HTTPS_URL, {"PRIVATE-TOKEN": _FAKE_TOKEN}, quiet=True)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.sent, [(_HTTPS_URL, _FAKE_TOKEN, True)])

    def test_mcp_plaintext_request_does_not_reach_transport(self):
        ctx = context.GitLabContext()
        ctx.url = f"http://{_HOST}"
        with self.assertRaisesRegex(context.GitLabTransportError, "(?i)https"):
            ctx.get("/projects")
        self.assertEqual(self.sent, [])

    def test_mcp_https_request_exposes_json_with_tls_verification(self):
        ctx = context.GitLabContext()
        self.assertEqual(ctx.get("/projects"), [{"id": 17}])
        self.assertEqual(self.sent, [
            ("https://gitlab.example.com/api/v4/projects", _FAKE_TOKEN, True),
        ])

    def test_mcp_https_to_http_redirect_does_not_reach_transport(self):
        self.redirect_location = _HTTP_URL
        ctx = context.GitLabContext()
        ctx.url = f"https://{_HOST}"
        with self.assertRaises(context.GitLabHTTPError) as error:
            ctx.get("/projects")
        self.assertEqual(error.exception.status, 302)
        self.assertEqual(self.sent, [(_HTTPS_URL, _FAKE_TOKEN, True)])
