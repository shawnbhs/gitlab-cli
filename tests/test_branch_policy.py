"""Offline tests for exact branch protection."""

import json
import unittest
from copy import deepcopy
from os import environ
from unittest.mock import patch

from requests import Response

from gitlab_mcp.context import GitLabContext
from tests import _home_guard


def setUpModule():
    _home_guard.activate()


def tearDownModule():
    _home_guard.deactivate()


PROJECT = "example/widget"
PROJECT_PATH = "/projects/example%2Fwidget"
BRANCH = "release/current"
BRANCH_PATH = "/projects/7/repository/branches/release%2Fcurrent"
RULES_PATH = "/projects/7/protected_branches"
RULE_PATH = f"{RULES_PATH}/release%2Fcurrent"


def rule(name=BRANCH, *, push=40, merge=40, force=False):
    return {
        "id": 1, "name": name, "inherited": False,
        "code_owner_approval_required": False, "allow_force_push": force,
        "push_access_levels": [{"id": 11, "access_level": push}],
        "merge_access_levels": [{"id": 12, "access_level": merge}],
        "unprotect_access_levels": [{"id": 13, "access_level": 40}],
    }


class OfflineGitLab(GitLabContext):
    """Exercise real context parsing and POST dispatch without a network session."""

    def __init__(self):
        cfg = {"name": "offline", "url": "https://example.invalid"}
        with patch("gitlab_mcp.context.gl_instances.get_active_instance", return_value=cfg):
            super().__init__()
        self.project_id_value = 7
        self.branch_status = 200
        self.branch_protected = False
        self.rules = []
        self.pages = {}
        self.writes = []
        self.persist_writes = True
        self.patch_status = 200
        self.patch_side_effect = {}

    def _request(self, method, path, *, params=None, json=None):
        if method == "GET" and path == PROJECT_PATH:
            return response({"id": self.project_id_value, "path_with_namespace": PROJECT})
        if method == "GET" and path == BRANCH_PATH:
            return response({"name": BRANCH, "protected": self.branch_protected}, self.branch_status)
        if method == "GET" and path == RULES_PATH:
            if self.pages:
                return self.pages[params["page"]]
            return response(self.rules, headers={"X-Next-Page": "", "X-Total": str(len(self.rules))})
        self.writes.append((method, path, deepcopy(json)))
        if method == "POST" and path == RULES_PATH:
            created = rule(push=json["push_access_level"], merge=json["merge_access_level"],
                           force=json["allow_force_push"])
            if self.persist_writes:
                self.rules = [created]
                self.branch_protected = True
            return response(created, 201)
        if method == "PATCH" and path == RULE_PATH:
            if self.patch_status != 200:
                return response({"message": "method not supported"}, self.patch_status)
            changed = deepcopy(self.rules[0])
            for field in ("push", "merge"):
                grant = json.get(f"allowed_to_{field}")
                if grant is not None:
                    changed[f"{field}_access_levels"] = grant
            changed["allow_force_push"] = json["allow_force_push"]
            changed.update(self.patch_side_effect)
            if self.persist_writes:
                self.rules = [changed]
            return response(changed)
        raise AssertionError(f"unexpected request: {method} {path}")


def response(body, status=200, headers=None):
    result = Response()
    result.status_code = status
    result._content = json.dumps(body).encode()
    result.headers.update(headers or {})
    return result


class BranchPolicyTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(environ, {"GITLAB_MCP_READ_ONLY": "off"})
        env.start()
        self.addCleanup(env.stop)
        self.ctx = OfflineGitLab()

    def preview(self, branch=BRANCH, push="developer", merge="maintainer"):
        from gitlab_mcp.branch_policy import preview_protect_branch

        return preview_protect_branch(self.ctx, PROJECT, branch, push, merge)

    def execute(self, expected=None, push="developer", merge="maintainer"):
        from gitlab_mcp.branch_policy import do_protect_branch

        return do_protect_branch(self.ctx, PROJECT, BRANCH, push, merge, expected=expected)

    def test_creates_only_an_absent_exact_rule_and_then_is_idempotent(self):
        first = self.preview()
        self.assertTrue(first["ok"], first)
        self.assertEqual(self.ctx.writes, [])
        result = self.execute(first["expected"])
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.ctx.writes, [("POST", RULES_PATH, {
            "name": BRANCH, "push_access_level": 30, "merge_access_level": 40,
            "allow_force_push": False,
        })])
        second = self.preview()
        self.assertTrue(second["ok"], second)
        unchanged = self.execute(second["expected"])
        self.assertTrue(unchanged["ok"], unchanged)
        self.assertEqual(len(self.ctx.writes), 1)

    def test_existing_rule_is_patched_in_place_with_existing_row_ids(self):
        self.ctx.rules = [rule(push=40, merge=30, force=True)]
        self.ctx.branch_protected = True
        approved = self.preview()
        self.assertTrue(approved["ok"], approved)
        result = self.execute(approved["expected"])
        self.assertTrue(result["changed"], result)
        self.assertEqual(self.ctx.writes, [("PATCH", RULE_PATH, {
            "allowed_to_push": [{"id": 11, "access_level": 30}],
            "allowed_to_merge": [{"id": 12, "access_level": 40}],
            "allow_force_push": False,
        })])

    def test_unsupported_patch_stops_without_fallback(self):
        self.ctx.rules = [rule()]
        self.ctx.branch_protected = True
        approved = self.preview()
        self.assertTrue(approved["ok"], approved)
        self.ctx.patch_status = 405
        from gitlab_mcp.context import GitLabHTTPError

        with self.assertRaises(GitLabHTTPError) as failure:
            self.execute(approved["expected"])
        self.assertEqual(failure.exception.status, 405)
        self.assertEqual([method for method, _, _ in self.ctx.writes], ["PATCH"])

    def test_readonly_denies_patch_without_a_write(self):
        self.ctx.rules = [rule()]
        self.ctx.branch_protected = True
        approved = self.preview()
        self.assertTrue(approved["ok"], approved)
        from gitlab_mcp.context import GitLabReadOnlyError

        with patch.dict(environ, {"GITLAB_MCP_READ_ONLY": "true"}):
            with self.assertRaises(GitLabReadOnlyError):
                self.execute(approved["expected"])
        self.assertEqual(self.ctx.writes, [])

    def test_ignored_patch_is_not_reported_as_success(self):
        self.ctx.rules = [rule()]
        self.ctx.branch_protected = True
        approved = self.preview()
        self.ctx.persist_writes = False
        from gitlab_mcp.context import GitLabError

        with self.assertRaisesRegex(GitLabError, "readback failed"):
            self.execute(approved["expected"])
        self.assertEqual([method for method, _, _ in self.ctx.writes], ["PATCH"])

    def test_refused_policy_never_mutates(self):
        from gitlab_mcp.context import GitLabError

        cases = {
            "inherited": {"inherited": True},
            "unknown inheritance": {"inherited": None},
            "unknown setting": {"other_access": True},
            "multiple grants": {"push_access_levels": [
                {"id": 11, "access_level": 40}, {"id": 14, "access_level": 30},
            ]},
            "unknown role": {"merge_access_levels": [{"id": 12, "access_level": 60}]},
            "missing row ID": {"push_access_levels": [{"access_level": 40}]},
            "group grant": {"merge_access_levels": [{"id": 12, "access_level": 40, "group_id": 5}]},
            "user grant": {"unprotect_access_levels": [
                {"id": 13, "access_level": 40, "user_id": 5},
            ]},
            "deploy key grant": {"push_access_levels": [
                {"id": 11, "access_level": 40, "deploy_key_id": 5},
            ]},
        }
        for label, overrides in cases.items():
            with self.subTest(label=label):
                self.ctx.rules = [{**rule(), **overrides}]
                self.ctx.branch_protected = True
                preview = self.preview()
                self.assertFalse(preview["ok"], preview)
                with self.assertRaises(GitLabError):
                    self.execute(preview["expected"])
                self.assertEqual(self.ctx.writes, [])

    def test_refuses_missing_branch_and_permission_failure(self):
        from gitlab_mcp.context import GitLabNotFoundError, GitLabPermissionError

        for status, error in ((404, GitLabNotFoundError), (403, GitLabPermissionError)):
            with self.subTest(status=status):
                self.ctx.branch_status = status
                with self.assertRaises(error):
                    self.preview()
                self.assertEqual(self.ctx.writes, [])

    def test_refuses_non_exact_inputs_before_writing(self):
        for branch in ("release/*", "release/[xy]", "release/?", "refs/heads/main", " release"):
            with self.subTest(branch=branch):
                self.assertFalse(self.preview(branch=branch)["ok"])
        self.assertFalse(self.preview(push="owner")["ok"])
        self.assertEqual(self.ctx.writes, [])

    def test_refuses_overlapping_wildcard_on_later_page_even_if_exact_rule_exists(self):
        self.ctx.branch_protected = True
        self.ctx.pages = {
            1: response([rule()], headers={"X-Next-Page": "2"}),
            2: response([rule("release/*")], headers={"X-Next-Page": ""}),
        }
        preview = self.preview()
        self.assertFalse(preview["ok"], preview)
        self.assertIn("overlaps", " ".join(preview["reasons"]))
        self.assertEqual(self.ctx.writes, [])

    def test_nonoverlapping_wildcard_does_not_block_create(self):
        self.ctx.rules = [rule("other/*")]
        self.assertTrue(self.preview()["ok"])
        self.assertEqual(self.ctx.writes, [])

    def test_refuses_duplicate_exact_rules_across_pages(self):
        self.ctx.branch_protected = True
        self.ctx.pages = {
            1: response([rule()], headers={"X-Next-Page": "2"}),
            2: response([rule()], headers={"X-Next-Page": ""}),
        }
        self.assertFalse(self.preview()["ok"])
        self.assertEqual(self.ctx.writes, [])

    def test_refuses_protected_branch_with_no_matching_visible_rule(self):
        self.ctx.branch_protected = True
        self.assertFalse(self.preview()["ok"])
        self.assertEqual(self.ctx.writes, [])

    def test_refuses_incomplete_listing_after_confirmation(self):
        from gitlab_mcp.context import GitLabError

        approved = self.preview()
        self.assertTrue(approved["ok"], approved)
        for label, page in {
            "null payload": response(None, headers={"X-Next-Page": ""}),
            "missing pagination": response([]),
            "item count mismatch": response([rule("another")], headers={
                "X-Next-Page": "", "X-Total": "3",
            }),
            "invalid next page": response([rule("other")], headers={"X-Next-Page": "abc"}),
            "contradictory link": response([], headers={
                "X-Next-Page": "", "Link": '<https://example.invalid/?page=2>; rel="next"',
            }),
            "denied later page": response({"message": "denied"}, status=403),
        }.items():
            with self.subTest(label=label):
                self.ctx.pages = {
                    1: response([rule("other")], headers={"X-Next-Page": "2"}), 2: page,
                }
                with self.assertRaises(GitLabError):
                    self.execute(approved["expected"])
                self.assertEqual(self.ctx.writes, [])

    def test_refuses_empty_page_contradicting_total_pages(self):
        self.ctx.pages = {1: response([], headers={"X-Next-Page": "", "X-Total-Pages": "2"})}
        self.assertFalse(self.preview()["ok"])
        self.assertEqual(self.ctx.writes, [])

    def test_refuses_partial_content_before_write(self):
        self.ctx.pages = {1: response([], status=206, headers={"X-Next-Page": ""})}
        self.assertFalse(self.preview()["ok"])
        self.assertEqual(self.ctx.writes, [])

    def test_reports_readback_failure_if_unrelated_settings_changed(self):
        from gitlab_mcp.context import GitLabError

        self.ctx.rules = [rule()]
        self.ctx.branch_protected = True
        approved = self.preview()
        self.ctx.patch_side_effect = {"code_owner_approval_required": True}
        with self.assertRaisesRegex(GitLabError, "unrelated protection settings changed"):
            self.execute(approved["expected"])
        self.assertEqual([method for method, _, _ in self.ctx.writes], ["PATCH"])

    def test_refuses_when_existing_grant_id_changed_since_preview(self):
        from gitlab_mcp.context import GitLabError

        self.ctx.rules = [rule()]
        self.ctx.branch_protected = True
        approved = self.preview()
        self.ctx.rules[0]["push_access_levels"][0]["id"] = 99
        with self.assertRaisesRegex(GitLabError, "changed since preview"):
            self.execute(approved["expected"])
        self.assertEqual(self.ctx.writes, [])

    def test_refuses_when_requested_roles_changed_since_preview(self):
        from gitlab_mcp.context import GitLabError

        approved = self.preview()
        with self.assertRaisesRegex(GitLabError, "changed since preview"):
            self.execute(approved["expected"], push="maintainer")
        self.assertEqual(self.ctx.writes, [])

    def test_refuses_when_project_path_resolves_to_different_id(self):
        from gitlab_mcp.context import GitLabError

        approved = self.preview()
        self.ctx.project_id_value = 8
        with self.assertRaisesRegex(GitLabError, "changed since preview"):
            self.execute(approved["expected"])
        self.assertEqual(self.ctx.writes, [])

    def test_ignored_create_is_not_reported_as_success(self):
        from gitlab_mcp.context import GitLabError

        approved = self.preview()
        self.ctx.persist_writes = False
        with self.assertRaisesRegex(GitLabError, "readback failed"):
            self.execute(approved["expected"])
        self.assertEqual([method for method, _, _ in self.ctx.writes], ["POST"])
