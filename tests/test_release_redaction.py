"""Offline release checks using synthetic diagnostics and stubbed transport."""

import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import requests

import api
import errors
import gitlab_cli
from gitlab_mcp import context
from tests import _home_guard


def setUpModule():
    _home_guard.activate()


def tearDownModule():
    _home_guard.deactivate()


class TestReleaseRedaction(unittest.TestCase):
    def test_mcp_masks_the_whole_response_before_shortening(self):
        marker = "synthetic-diagnostic-marker"
        response = requests.Response()
        response.status_code = 403
        response._content = ('{"message":"' + 'x' * 590 + marker + '"}').encode()
        cfg = {"url": "https://gitlab.example.test", "token": marker}
        with mock.patch.object(context.gl_instances, "get_active_instance", return_value=cfg), \
                mock.patch.object(requests.Session, "request", return_value=response):
            with self.assertRaises(context.GitLabPermissionError) as caught:
                context.GitLabContext().get("/user")
        self.assertEqual(caught.exception.status, 403)
        self.assertLessEqual(len(caught.exception.message), 600)
        self.assertFalse("synthetic-" in str(caught.exception), "partial marker in error")

    def test_cli_suppresses_unredacted_values_when_redaction_fails(self):
        marker = "synthetic-diagnostic-marker"
        output = io.StringIO()
        with mock.patch.object(errors, "redact", side_effect=RuntimeError), \
                mock.patch.object(errors, "log_error") as log, redirect_stderr(output):
            code = gitlab_cli._report_fatal(RuntimeError(marker), "clone", False)
        self.assertEqual(code, gitlab_cli.EXIT_INTERNAL)
        self.assertTrue(log.called)
        self.assertFalse(marker in output.getvalue() or marker in repr(log.call_args),
                         "unscrubbed detail was emitted")

    def test_cli_debug_redacts_diagnostics_and_request_location(self):
        marker = "glpat-" + "SYNTHETIC_MOCK_MARKER_ONLY"
        exc = api.ApiError(403, f"denied: {marker}",
                           f"https://gitlab.example.test/api/v4/{'x' * 51}/{marker}/projects")
        output = io.StringIO()
        with mock.patch.object(errors, "log_error") as log, redirect_stderr(output):
            try:
                raise exc
            except api.ApiError as failure:
                code = gitlab_cli._report_fatal(failure, f"clone --password {marker}", True)
        self.assertEqual(code, gitlab_cli.EXIT_API_ERROR)
        self.assertIn("Traceback", output.getvalue())
        self.assertIn("gitlab.example.test", output.getvalue())
        self.assertFalse("glpat-" in output.getvalue() or "glpat-" in repr(log.call_args),
                         "debug output or diagnostic record contained a marker fragment")

    def test_cli_unknown_summary_masks_before_shortening(self):
        marker = "glpat-" + "SYNTHETIC_MOCK_MARKER_ONLY"
        summary = gitlab_cli._failure_summary([RuntimeError("x" * 72 + " " + marker)])
        self.assertIn("1 API failure", summary)
        self.assertFalse("glpat-" in summary, "partial marker in compact summary")

    def test_cli_masks_a_literal_configured_marker_in_failure_output(self):
        marker = "synthetic-diagnostic-marker"
        cfg = {"name": "fixture", "url": "https://gitlab.example.test",
               "master_dir": ".", "token": marker}
        output = io.StringIO()
        with mock.patch.object(gitlab_cli.setup_mod, "ensure_setup", return_value=cfg), \
                mock.patch.object(gitlab_cli, "_clone_dest", return_value="."), \
                mock.patch.object(gitlab_cli, "cmd_clone", side_effect=RuntimeError(marker)), \
                mock.patch.object(gitlab_cli.sys, "argv", ["gitlab-cli", "clone", marker]), \
                mock.patch.dict(gitlab_cli.os.environ), \
                mock.patch.object(errors, "log_error") as log, \
                redirect_stdout(io.StringIO()), redirect_stderr(output):
            code = gitlab_cli.main()
        self.assertEqual(code, gitlab_cli.EXIT_INTERNAL)
        self.assertFalse(marker in output.getvalue() or marker in repr(log.call_args),
                         "literal configured marker was emitted")

    def test_cli_group_listing_exposes_only_redacted_failure_detail(self):
        marker = "glpat-" + "SYNTHETIC_MOCK_MARKER_ONLY"
        with mock.patch.object(gitlab_cli.cov, "remote_projects",
                               side_effect=RuntimeError(marker)), \
                mock.patch.object(gitlab_cli.cov, "group_coverage_counts",
                                  return_value={"cloned": 0, "total": 0}):
            result = gitlab_cli.group_coverage({}, {}, {})
        self.assertFalse(result["complete"])
        self.assertIn("RuntimeError", result["error"])
        self.assertFalse(marker in result["error"], "raw listing failure was exposed")

    def test_cli_does_not_echo_the_log_backend_exception(self):
        marker = "synthetic-log-backend-marker"
        output = io.StringIO()
        with mock.patch.object(errors, "log_error", side_effect=OSError(marker)), \
                redirect_stdout(output), redirect_stderr(output):
            gitlab_cli._report_fatal(RuntimeError("failed"), "clone", False)
            gitlab_cli._bulk_failure("clone", "example", RuntimeError("failed"))
        self.assertIn("could not write the error log", output.getvalue())
        self.assertFalse(marker in output.getvalue(), "raw log backend failure was emitted")
