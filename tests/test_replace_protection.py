"""CLI/MCP branch replacement against a stateful offline GitLab CE transport."""
import asyncio
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from os import environ
from unittest.mock import patch
from urllib.parse import quote

from tests import _home_guard

from gitlab_mcp import actions, cli, server
from gitlab_mcp.context import GitLabError, GitLabTransportError
from tests.test_branch_policy import (
    BRANCH, PROJECT, PROJECT_PATH, RULE_PATH, RULES_PATH,
    OfflineGitLab, response, rule,
)

ARGS = {"project": PROJECT, "branch": BRANCH, "push": "developer", "merge": "developer"}
CLI_ARGS = ["protect-branch", PROJECT, BRANCH, "--push", "developer", "--merge", "developer",
            "--replace", "--json"]
COMMITS = "/projects/7/repository/commits"
MRS = "/projects/7/merge_requests"
OLD = {"name": BRANCH, "push_access_level": 40, "merge_access_level": 40,
       "allow_force_push": False}
NEW = {**OLD, "push_access_level": 30, "merge_access_level": 30}
DELETE = ("DELETE", RULE_PATH, None)
CREATE = ("POST", RULES_PATH, NEW)
RESTORE = ("POST", RULES_PATH, OLD)


def ce_rule(**kwargs):
    return {k: v for k, v in rule(**kwargs).items()
            if k not in {"inherited", "unprotect_access_levels", "code_owner_approval_required"}}


setUpModule = _home_guard.activate
tearDownModule = _home_guard.deactivate


class ReplacementGitLab(OfflineGitLab):
    def __init__(self, branch=BRANCH):
        super().__init__()
        self.branch = branch
        self.rule_path = f"{RULES_PATH}/{quote(branch, safe='')}"
        self.branch_path = f"/projects/7/repository/branches/{quote(branch, safe='')}"
        self.rules = [ce_rule(name=branch)]
        self.branch_protected = True
        self.version = {"version": "17.5.5", "enterprise": False}
        self.version_status = 200
        self.default_branch = branch
        self.commits = [{"id": "a" * 40}]
        self.merge_requests = []
        self.detail_override = None
        self.detail_status = 200
        self.unprotect = None
        self.post_statuses = []
        self.discard_new_rule = False
        self.saved_rule_omissions = ()
        self.saved_rule_overrides = {}
        self.lose_delete_response = False
        self.reads = []

    def _request(self, method, path, *, params=None, json=None):
        if method == "GET":
            self.reads.append((path, params))
            if path == "/version":
                return response(self.version, self.version_status)
            if path == PROJECT_PATH:
                return response({"id": 7, "path_with_namespace": PROJECT,
                                 "default_branch": self.default_branch})
            if path == COMMITS:
                return response(self.commits)
            if path == MRS:
                return response(self.merge_requests)
            if path == self.branch_path:
                return response({"name": self.branch, "protected": self.branch_protected})
            if path == self.rule_path:
                return (response(self.detail_override or self.rules[0], self.detail_status)
                        if self.rules else response({"message": "not found"}, 404))
        if method == "DELETE" and path == self.rule_path:
            self.writes.append((method, path, json))
            self.rules, self.branch_protected = [], False
            if self.lose_delete_response:
                raise GitLabTransportError("DELETE response lost", status=None, url=path)
            return response(None, 204)
        if method == "POST" and path == RULES_PATH:
            self.writes.append((method, path, json))
            status = self.post_statuses.pop(0) if self.post_statuses else 201
            if status != 201 or self.rules:
                return response({"message": "cannot protect"}, status if status != 201 else 409)
            created = ce_rule(name=json["name"], push=json["push_access_level"],
                              merge=json["merge_access_level"], force=json["allow_force_push"])
            if self.unprotect is not None:
                created["unprotect_access_levels"] = [{"id": 13, "access_level": self.unprotect}]
            created["id"] = 100 + len(self.writes)
            for field in self.saved_rule_omissions:
                created.pop(field, None)
            created.update(self.saved_rule_overrides)
            if not (self.discard_new_rule and json == NEW):
                self.rules, self.branch_protected = [created], True
            return response(created, 201)
        return super()._request(method, path, params=params, json=json)


class ReplaceProtectionTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(environ, {"GITLAB_MCP_READ_ONLY": "0", "GITLAB_MCP_CONFIRM_MODE": "agent"})
        env.start()
        self.addCleanup(env.stop)
        self.ctx = ReplacementGitLab()
        server.reset_state()
        self.addCleanup(server.reset_state)

    def preview(self):
        return actions.preview_protect_branch(self.ctx, **ARGS, replace=True)

    def execute(self, approved):
        return actions.do_protect_branch(self.ctx, **ARGS, replace=True, expected=approved["expected"])

    def run_cli(self, answer="n", *extra):
        with (patch.object(cli, "make_context", return_value=self.ctx),
              patch.object(cli, "_ask", return_value=answer) as ask,
              redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err):
            code = cli.main([*CLI_ARGS[:2], self.ctx.branch, *CLI_ARGS[3:], *extra])
        return code, out.getvalue(), err.getvalue(), ask

    def call_mcp(self, **kwargs):
        with patch.object(server, "_ctx", return_value=self.ctx):
            content = asyncio.run(server.mcp.call_tool("gitlab_protect_branch", ARGS | kwargs))
        if isinstance(content, tuple):
            content = content[0]
        return json.loads(content[0].text)

    def test_cli_replaces_existing_protection_with_exact_requests(self):
        code, out, err, _ = self.run_cli("y")
        self.assertEqual(code, 0, err)
        self.assertIn("Replace:", out)
        self.assertEqual(self.ctx.writes, [DELETE, CREATE])
        self.assertIn((COMMITS, {"ref_name": BRANCH, "per_page": 2}), self.ctx.reads)
        self.assertIn((MRS, {"scope": "all", "state": "all", "per_page": 1}), self.ctx.reads)
        self.assertEqual(self.ctx.reads[-1], (RULE_PATH, None))
        self.assertEqual(self.ctx.rules[0]["push_access_levels"][0]["access_level"], 30)

    def test_ce_19_5_6_replaces_main_with_scalar_roles(self):
        self.ctx = ReplacementGitLab(branch="main")
        self.ctx.version = {"version": "19.5.6", "enterprise": False}
        code, out, err, _ = self.run_cli("y")
        self.assertEqual(code, 0, err)
        self.assertIn("Replace:", out)
        self.assertEqual(self.ctx.writes, [
            ("DELETE", "/projects/7/protected_branches/main", None),
            ("POST", "/projects/7/protected_branches", {
                "name": "main", "push_access_level": 30, "merge_access_level": 30,
                "allow_force_push": False,
            }),
        ])
        self.assertEqual(self.ctx.reads[-1], ("/projects/7/protected_branches/main", None))
        self.assertNotIn("unprotect_access_levels", self.ctx.rules[0])

    def test_cli_creates_develop_with_ce_readback(self):
        self.ctx = ReplacementGitLab(branch="develop")
        self.ctx.default_branch = "main"
        self.ctx.version = {"version": "19.5.6", "enterprise": False}
        self.ctx.rules, self.ctx.branch_protected = [], False
        with (patch.object(cli, "make_context", return_value=self.ctx),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err):
            code = cli.main(["protect-branch", PROJECT, "develop", "--push", "developer",
                             "--merge", "developer", "--yes"])
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(self.ctx.writes, [("POST", RULES_PATH, {**NEW, "name": "develop"})])

    def test_mcp_create_readback_defaults_omitted_force_push_to_off(self):
        self.ctx.rules, self.ctx.branch_protected = [], False
        self.ctx.saved_rule_omissions = ("allow_force_push",)
        preview = self.call_mcp()
        self.assertEqual(preview["status"], "needs_confirmation", preview)
        done = self.call_mcp(confirm_token=preview["confirm_token"])
        self.assertEqual(done["status"], "done", done)
        self.assertIs(done["result"]["rule"]["allow_force_push"], False)
        self.assertIs(done["result"]["rule"]["code_owner_approval_required"], False)
        self.assertEqual(self.ctx.writes, [CREATE])

    def test_replace_readback_defaults_omitted_force_push_to_off(self):
        self.ctx.saved_rule_omissions = ("allow_force_push",)
        result = self.execute(self.preview())
        self.assertTrue(result["ok"], result)
        self.assertIs(result["rule"]["allow_force_push"], False)
        self.assertEqual(self.ctx.writes, [DELETE, CREATE])

    def test_ce_readback_rejects_wrong_or_missing_levels_and_enabled_force_push(self):
        for replace in (False, True):
            for omissions, overrides, reason in (
                (("push_access_levels",), {}, "push_access_levels"),
                (("merge_access_levels",), {}, "merge_access_levels"),
                ((), {"push_access_levels": [{"id": 11, "access_level": 40}]}, "did not match"),
                ((), {"merge_access_levels": [{"id": 12, "access_level": 40}]}, "did not match"),
                ((), {"allow_force_push": True}, "force push" if replace else "did not match"),
                ((), {"allow_force_push": None}, "unknown branch protection fields"),
            ):
                with self.subTest(replace=replace, omissions=omissions, overrides=overrides):
                    self.ctx = ReplacementGitLab()
                    self.ctx.saved_rule_omissions = omissions
                    self.ctx.saved_rule_overrides = overrides
                    if replace:
                        result = self.execute(self.preview())
                        self.assertFalse(result["ok"], result)
                        self.assertIn(reason, result["error"])
                    else:
                        self.ctx.rules, self.ctx.branch_protected = [], False
                        preview = actions.preview_protect_branch(self.ctx, **ARGS)
                        with self.assertRaisesRegex(GitLabError, f"readback failed: .*{reason}"):
                            actions.do_protect_branch(self.ctx, **ARGS, expected=preview["expected"])
                        self.assertEqual(self.ctx.writes, [CREATE])

    def test_explicit_default_unprotect_level_preserved_by_ce_default(self):
        grant = [{"id": 13, "access_level": 40}]
        self.ctx.rules[0]["unprotect_access_levels"] = grant
        self.ctx.unprotect = 40
        result = self.execute(self.preview())
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.ctx.writes, [DELETE, CREATE])
        self.assertEqual(self.ctx.rules[0]["unprotect_access_levels"], grant)

    def test_declined_and_read_only_previews_spell_out_plan_without_writes(self):
        code, out, err, ask = self.run_cli("n")
        self.assertEqual(code, 0, err)
        ask.assert_called_once()
        for term in ("DELETE", "POST", "readback", "rollback"):
            self.assertIn(term, out)
        with patch.dict(environ, {"GITLAB_MCP_READ_ONLY": "1"}):
            code, out, err, ask = self.run_cli("y", "--yes")
        self.assertEqual(code, 0, err)
        self.assertIn("Replace:", out)
        ask.assert_not_called()
        self.assertEqual(self.ctx.writes, [])

    def test_mcp_schema_confirmation_and_same_replacement(self):
        tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
        self.assertIn("gitlab_protect_branch", tools)
        props = tools["gitlab_protect_branch"].inputSchema["properties"]
        self.assertIs(props["replace"]["default"], False)
        self.assertNotIn("expected", props)
        preview = self.call_mcp(replace=True)
        self.assertEqual(preview["status"], "needs_confirmation", preview)
        self.assertNotIn("expected", preview["preview"])
        self.assertEqual(self.ctx.writes, [])
        done = self.call_mcp(replace=True, confirm_token=preview["confirm_token"])
        self.assertEqual(done["status"], "done", done)
        self.assertTrue(done["result"]["ok"], done)
        self.assertEqual(self.ctx.writes, [DELETE, CREATE])

    def test_mcp_read_only_returns_plan_without_confirmation_token(self):
        with patch.dict(environ, {"GITLAB_MCP_READ_ONLY": "1"}):
            preview = self.call_mcp(replace=True)
        self.assertEqual(preview["status"], "preview", preview)
        self.assertIn("Replace:", preview["preview"]["summary"])
        self.assertNotIn("confirm_token", preview)
        self.assertEqual(self.ctx.writes, [])

    def test_mcp_confirmation_cannot_change_replace_flag_or_ignore_rule_drift(self):
        preview = self.call_mcp(replace=True)
        wrong = self.call_mcp(replace=False, confirm_token=preview["confirm_token"])
        self.assertEqual(wrong["status"], "rejected", wrong)
        preview = self.call_mcp(replace=True)
        self.ctx.rules[0]["id"] += 1
        stale = self.call_mcp(replace=True, confirm_token=preview["confirm_token"])
        self.assertEqual(stale["status"], "error", stale)
        self.assertEqual(self.ctx.writes, [])

    def test_refuses_when_a_required_fact_is_missing_or_unsafe(self):
        for attrs, reason in (
            ({"version_status": 403}, "version"),
            ({"version": {"version": "17.5.5"}}, "CE"),
            ({"version": {"version": "17.5.5-ee", "enterprise": True}}, "CE"),
            ({"version": {"version": "19.5.6", "enterprise": True}}, "CE"),
            ({"version": {"version": "19.5.6", "enterprise": "false"}}, "CE"),
            ({"version": {"version": "19.5.6-ee", "enterprise": False}}, "version"),
            ({"version": {"version": "unknown", "enterprise": False}}, "version"),
            ({"default_branch": "main"}, "default branch"),
            ({"commits": []}, "exactly one commit"),
            ({"commits": [{"id": "a" * 40}, {"id": "b" * 40}]}, "exactly one commit"),
            ({"merge_requests": [{"iid": 1, "state": "closed"}]}, "merge requests"),
            ({"detail_status": 404}, "project-level"),
            ({"detail_override": {**ce_rule(), "id": None}}, "unknown branch protection fields"),
            ({"rules": [{**ce_rule(), "inherited": True}]}, "inherited"),
            ({"rules": [ce_rule(force=True)]}, "force push"),
            ({"rules": [{**ce_rule(), "code_owner_approval_required": True}]}, "code owner"),
            ({"rules": [{**ce_rule(), "unprotect_access_levels": [{"id": 13, "access_level": 30}]}]},
             "unprotect"),
            ({"rules": [ce_rule(), rule("release/*")]}, "overlaps"),
        ):
            with self.subTest(attrs=attrs):
                self.ctx = ReplacementGitLab()
                vars(self.ctx).update(attrs)
                result = self.preview()
                self.assertFalse(result["ok"], result)
                self.assertIn(reason, " ".join(result["reasons"]))
                self.assertEqual(self.ctx.writes, [])

    def test_ordinary_preview_refuses_omitted_fields_without_verified_ce(self):
        for metadata in ({"enterprise": True}, {"enterprise": "false"}, {}):
            with self.subTest(metadata=metadata):
                self.ctx.version = metadata
                result = actions.preview_protect_branch(self.ctx, **ARGS)
                self.assertFalse(result["ok"], result)
                self.assertEqual(self.ctx.writes, [])

    def test_failed_create_restores_original_levels_and_reports_failure(self):
        self.ctx.post_statuses = [500, 201]
        result = self.execute(self.preview())
        self.assertEqual(self.ctx.writes, [DELETE, CREATE, RESTORE])
        self.assertFalse(result["ok"], result)
        self.assertTrue(result["restored"], result)
        self.assertEqual(result["original"], OLD)
        self.assertEqual(result["requested"], NEW)
        self.assertEqual(self.ctx.reads[-1], (RULE_PATH, None))

    def test_readback_failure_restores_original(self):
        self.ctx.discard_new_rule = True
        result = self.execute(self.preview())
        self.assertEqual(self.ctx.writes, [DELETE, CREATE, RESTORE])
        self.assertFalse(result["ok"], result)
        self.assertTrue(result["restored"], result)

    def test_readback_error_with_rule_present_never_deletes_again(self):
        approved = self.preview()
        original_get = self.ctx.get

        def get(path, *args):
            if path == RULE_PATH and self.ctx.writes == [DELETE, CREATE]:
                raise GitLabTransportError("readback failed", status=None, url=path)
            return original_get(path, *args)

        with patch.object(self.ctx, "get", side_effect=get):
            result = self.execute(approved)
        self.assertEqual(self.ctx.writes, [DELETE, CREATE, RESTORE])
        self.assertFalse(result["restored"], result)
        self.assertEqual(result["observed"], NEW)
        self.assertIn("CRITICAL", result["error"])

    def test_ambiguous_delete_attempts_restore_without_creating_new_rule(self):
        self.ctx.lose_delete_response = True
        result = self.execute(self.preview())
        self.assertEqual(self.ctx.writes, [DELETE, RESTORE])
        self.assertFalse(result["ok"], result)
        self.assertTrue(result["restored"], result)

    def test_failed_restore_returns_loud_cli_error_and_nonzero_exit(self):
        self.ctx.post_statuses = [500, 500]
        code, out, err, _ = self.run_cli("y")
        self.assertEqual(self.ctx.writes, [DELETE, CREATE, RESTORE])
        self.assertEqual(code, 1, out)
        self.assertIn("CRITICAL", err)
        self.assertIn("unprotected", err)
        self.assertIn('"restored": false', out)

    def test_failed_restore_surfaces_mcp_error_with_both_states(self):
        self.ctx.post_statuses = [500, 500]
        preview = self.call_mcp(replace=True)
        failed = self.call_mcp(replace=True, confirm_token=preview["confirm_token"])
        self.assertEqual(failed["status"], "error", failed)
        self.assertFalse(failed["result"]["ok"], failed)
        self.assertIn("CRITICAL", failed["error"])
        self.assertEqual(failed["result"]["original"], OLD)
        self.assertEqual(failed["result"]["requested"], NEW)
