"""Offline checks for capability probes and direct member requests."""
import unittest
from unittest.mock import patch

import requests

import caps
import members
from tests import _home_guard


BASE = "https://gitlab.example.invalid"
CANARY = "synthetic-marker-for-test-only"
HEADERS = {"PRIVATE-TOKEN": CANARY}
USER = {"id": 7, "name": "Ali", "username": "ali", "state": "active"}


def setUpModule():
    _home_guard.activate()


def tearDownModule():
    _home_guard.deactivate()


def error_response():
    response = requests.Response()
    response.status_code = 422
    response.reason = CANARY
    response._content = ("prefix " + CANARY + " " + "x" * 300).encode()
    return response


class IndependentHttps(unittest.TestCase):
    def test_member_reads_and_capability_probes_reject_invalid_bases(self):
        for url in ("http://gitlab.example.invalid", "https:/", "https://", "https://gitlab.example.invalid/path?key=value", None):
            with self.subTest(url=url), patch.object(requests, "get", return_value=error_response()) as get:
                if url is not None:
                    result = caps.probe(url, CANARY)
                    self.assertFalse(result["ok"])
                    self.assertIn("HTTPS", result["error"])
                data, error = members._fetch_one({"url": url, "headers": HEADERS}, "user")
                self.assertIsNone(data)
                self.assertIn("HTTPS", error)
                self.assertEqual(0, get.call_count)

    def test_capability_probe_rejects_missing_base(self):
        self.assertIn("HTTPS", caps.probe(None, CANARY)["error"])

    def test_direct_capability_request_blocks_http(self):
        with patch.object(requests, "get", return_value=error_response()) as get:
            response, error = caps._request("http://gitlab.example.invalid/api/v4/user", HEADERS)
        self.assertIsNone(response)
        self.assertIn("HTTPS", error)
        get.assert_not_called()

    def test_member_writes_block_http(self):
        cfg = {"url": "http://gitlab.example.invalid", "headers": HEADERS}
        project = {"id": 3, "path_with_namespace": "group/project"}
        for answers, invoke in (
            ((), lambda: members._set_group_member(cfg, 3, 7, 20, "Ali", "group")),
            (("y",), lambda: members._revoke_group_member(cfg, 3, 7, "Ali", "group")),
            (("1", "New name"), lambda: members.cmd_edit_account(cfg, USER)),
            (("1", "y"), lambda: members.cmd_user_actions(cfg, USER)),
            (("5", "yes", "ali"), lambda: members.cmd_user_actions(cfg, USER)),
            (("1", "1", "2", "y"), lambda: members.cmd_project_permissions(cfg, USER)),
        ):
            with self.subTest(answers=answers), \
                 patch.object(requests.sessions.Session, "request", return_value=error_response()) as send, \
                 patch.object(members, "_get_paginated", side_effect=[[project], []]), \
                 patch("builtins.input", side_effect=answers), patch("builtins.print"), \
                 patch.object(members, "print_error") as show, patch.object(members, "log_error"):
                invoke()
                send.assert_not_called()
                self.assertIn("HTTPS", show.call_args.args[0])

    def test_error_responses_do_not_echo_reason_or_body(self):
        response = error_response()
        cfg = {"url": BASE, "headers": HEADERS}
        with patch.object(requests, "get", return_value=response), \
             patch.object(requests, "post", return_value=response), \
             patch.object(members, "print_error") as show, patch.object(members, "log_error") as log:
            cap = caps.probe(BASE, CANARY)
            _, read_error = members._fetch_one(cfg, "user")
            members._set_group_member(cfg, 3, 7, 20, "Ali", "group")
        for text in (cap["error"], read_error, show.call_args.args[0], log.call_args.args[1]):
            with self.subTest(source_has_status="422" in text):
                self.assertIn("422", text)
                self.assertFalse(CANARY in text)

    def test_malformed_count_headers_produce_safe_warnings(self):
        def respond(url, **kwargs):
            response = requests.Response()
            response.status_code = 200
            response.headers["X-Total"] = CANARY
            response._content = b'{"id": 7}' if url.endswith("/user") else b"{}"
            return response

        with patch.object(requests, "get", side_effect=respond):
            result = caps.probe(BASE, CANARY)
        self.assertTrue(result["ok"])
        self.assertEqual(0, result["top_groups"])
        self.assertFalse(result["caps"]["all_users"])
        self.assertEqual(2, len(result["warnings"]))
        self.assertTrue(all("X-Total" in warning for warning in result["warnings"]))
        self.assertFalse(any(CANARY in warning for warning in result["warnings"]))

    def test_transport_exceptions_preserve_type_guidance_without_raw_details(self):
        cfg = {"url": BASE, "headers": HEADERS}
        exc = requests.exceptions.SSLError(CANARY)
        with patch.object(requests, "get", side_effect=exc), \
             patch.object(requests, "post", side_effect=exc), \
             patch.object(members, "print_error") as show, patch.object(members, "log_error") as log:
            cap = caps.probe(BASE, CANARY)
            _, read_error = members._fetch_one(cfg, "user")
            members._set_group_member(cfg, 3, 7, 20, "Ali", "group")
        self.assertEqual("ssl", cap["error_code"])
        for text in (cap["error"], read_error, show.call_args.args[0], log.call_args.args[1]):
            self.assertFalse(CANARY in text)
            self.assertFalse(CANARY[:6] in text)


if __name__ == "__main__":
    unittest.main()
