"""Direct project membership tests. No real context or network."""

import json
import unittest
from copy import deepcopy

from requests import Response

from gitlab_mcp import direct_member
from gitlab_mcp.context import (
    GitLabContext,
    GitLabNotFoundError,
    GitLabPermissionError,
    GitLabTransportError,
)
from tests import _home_guard


def setUpModule():
    _home_guard.activate()


def tearDownModule():
    _home_guard.deactivate()


PROJECT_REF = "/projects/example%2Fproject"
PROJECT_PATH = "/projects/42"
USER_PATH = "/users/7"
MEMBERS_PATH = f"{PROJECT_PATH}/members"
MEMBER_PATH = f"{MEMBERS_PATH}/7"


class FakeGitLab(GitLabContext):
    url = "https://gitlab.example.invalid"

    def __init__(self):
        self.project = {
            "id": 42, "path_with_namespace": "example/project",
            "permissions": {"project_access": {"access_level": 40}, "group_access": None},
        }
        self.member_pages = {1: (200, [], {"X-Total": "0", "X-Next-Page": ""})}
        self.user = {"id": 7, "username": "example-user", "state": "active"}
        self.member = None
        self._GitLabContext__token = ""
        self.calls = []

    def get(self, path):
        self.calls.append(("GET", path))
        value = {PROJECT_REF: self.project, PROJECT_PATH: self.project,
                 USER_PATH: self.user, MEMBER_PATH: self.member}[path]
        if value is None:
            raise GitLabNotFoundError("not found", status=404, url=path)
        if isinstance(value, Exception):
            raise value
        return deepcopy(value)

    def _request(self, method, path, *, params=None):
        if method != "GET" or path != MEMBERS_PATH:
            raise AssertionError((method, path))
        page = params["page"]
        self.calls.append((method, path, page))
        status, data, headers = self.member_pages[page]
        response = Response()
        response.status_code = status
        response._content = json.dumps(data).encode()
        response.headers.update(headers)
        return response

    @property
    def writes(self):
        return [call for call in self.calls if call[0] != "GET"]

    def post(self, path, body):
        if path != MEMBERS_PATH:
            raise AssertionError(path)
        return self._write("POST", path, body)

    def put(self, path, body):
        if path != MEMBER_PATH:
            raise AssertionError(path)
        return self._write("PUT", path, body)

    def _write(self, method, path, body):
        self.calls.append((method, path, dict(body)))
        response = getattr(self, "write_response", {})
        if isinstance(response, Exception):
            raise response
        self.member = getattr(self, "after_write", member(
            access_level=body["access_level"], expires_at=body.get("expires_at")))
        return response


def member(**fields):
    return {"id": 7, "username": "example-user", "state": "active",
            "access_level": 20, "expires_at": None, **fields}


class DirectMemberTests(unittest.TestCase):
    def test_preview_confirms_project_and_exact_user_before_listing_to_confirm_absence(self):
        ctx = FakeGitLab()
        preview = direct_member.preview_set_member(ctx, "example/project", 7, "guest")

        self.assertTrue(preview["ok"])
        self.assertEqual(preview["endpoint"], f"POST {MEMBERS_PATH}")
        self.assertIn("expected", preview)
        self.assertEqual(ctx.calls, [("GET", PROJECT_REF), ("GET", USER_PATH),
                                     ("GET", MEMBER_PATH), ("GET", MEMBERS_PATH, 1)])

    def test_missing_project_or_mismatched_user_cannot_authorize_add(self):
        for field, value, error in [
            ("project", None, GitLabNotFoundError),
            ("project", {"id": 42, "path_with_namespace": "other/path"}, ValueError),
            ("user", {"id": 8, "username": "example-user", "state": "active"}, ValueError),
        ]:
            with self.subTest(field=field, value=value):
                ctx = FakeGitLab()
                setattr(ctx, field, value)
                with self.assertRaises(error):
                    direct_member.preview_set_member(ctx, "example/project", 7, "guest")
                self.assertNotIn(("GET", MEMBER_PATH), ctx.calls)

    def test_direct_member_permission_error_is_not_absence(self):
        ctx = FakeGitLab()
        ctx.member = GitLabPermissionError("forbidden", status=403)
        with self.assertRaises(GitLabPermissionError):
            direct_member.preview_set_member(ctx, 42, 7, "guest")

    def test_add_requires_proven_membership_management_permissions(self):
        for permissions in [None, {}, {"project_access": {"access_level": 30}},
                            {"group_access": {"access_level": "50"}}]:
            with self.subTest(permissions=permissions):
                ctx = FakeGitLab()
                preview = direct_member.preview_set_member(ctx, 42, 7, "guest")
                ctx.project["permissions"] = permissions
                with self.assertRaisesRegex(ValueError, "permissions"):
                    direct_member.do_set_member(ctx, 42, 7, "guest", preview["expected"])
                self.assertEqual(ctx.writes, [])

    def test_update_rechecks_permissions_after_preview(self):
        ctx = FakeGitLab()
        ctx.member = member()
        preview = direct_member.preview_set_member(ctx, 42, 7, "maintainer")
        ctx.project["permissions"] = {"group_access": {"access_level": 30}}
        with self.assertRaisesRegex(ValueError, "permissions"):
            direct_member.do_set_member(ctx, 42, 7, "maintainer", preview["expected"])
        self.assertEqual(ctx.writes, [])

    def test_inherited_maintainer_can_add_after_all_direct_pages_confirm_absence(self):
        ctx = FakeGitLab()
        ctx.project["permissions"] = {"project_access": None,
                                      "group_access": {"access_level": 40}}
        ctx.member_pages = {
            1: (200, [member(id=9)], {"X-Next-Page": "2", "X-Total": "2"}),
            2: (200, [member(id=10)], {"X-Next-Page": ""}),
        }
        preview = direct_member.preview_set_member(ctx, 42, 7, "guest")
        ctx.calls.clear()
        result = direct_member.do_set_member(ctx, 42, 7, "guest", preview["expected"])
        self.assertTrue(result["ok"])
        self.assertEqual(ctx.writes, [("POST", MEMBERS_PATH, {"user_id": 7, "access_level": 10})])
        self.assertIn(("GET", MEMBERS_PATH, 2), ctx.calls[:ctx.calls.index(ctx.writes[0])])

    def test_direct_list_conflict_on_later_page_blocks_add(self):
        ctx = FakeGitLab()
        preview = direct_member.preview_set_member(ctx, 42, 7, "guest")
        ctx.calls.clear()
        ctx.member_pages = {
            1: (200, [member(id=9)], {"Link": '</api/v4/projects/42/members?page=2>; rel="next"'}),
            2: (200, [member()], {}),
        }
        with self.assertRaisesRegex(ValueError, "absence"):
            direct_member.do_set_member(ctx, 42, 7, "guest", preview["expected"])
        self.assertEqual(ctx.writes, [])
        self.assertIn(("GET", MEMBERS_PATH, 2), ctx.calls)

    def test_direct_list_without_pagination_headers_checks_next_page(self):
        ctx = FakeGitLab()
        preview = direct_member.preview_set_member(ctx, 42, 7, "guest")
        ctx.calls.clear()
        ctx.member_pages = {1: (200, [member(id=9)], {}), 2: (200, [member()], {})}
        with self.assertRaisesRegex(ValueError, "absence"):
            direct_member.do_set_member(ctx, 42, 7, "guest", preview["expected"])
        self.assertEqual(ctx.writes, [])
        self.assertIn(("GET", MEMBERS_PATH, 2), ctx.calls)

    def test_direct_list_with_duplicate_member_ids_is_not_complete(self):
        ctx = FakeGitLab()
        preview = direct_member.preview_set_member(ctx, 42, 7, "guest")
        ctx.calls.clear()
        ctx.member_pages = {
            1: (200, [member(id=9)], {"X-Next-Page": "2"}),
            2: (200, [member(id=9)], {"X-Next-Page": ""}),
        }
        with self.assertRaisesRegex(ValueError, "absence"):
            direct_member.do_set_member(ctx, 42, 7, "guest", preview["expected"])
        self.assertEqual(ctx.writes, [])

    def test_indeterminate_direct_list_never_authorizes_add(self):
        for status, data, headers, error in [
            (403, {}, {}, GitLabPermissionError),
            (404, {}, {}, GitLabNotFoundError),
            (204, None, {}, ValueError),
            (200, {}, {}, ValueError),
            (200, [{"id": True}], {}, ValueError),
            (200, [], {"X-Total": "1"}, ValueError),
            (200, [member(id=9)], {"X-Next-Page": "1"}, ValueError),
            (200, [member(id=9)], {"X-Next-Page": "3"}, ValueError),
            (200, [member(id=9)], {"X-Next-Page": "invalid"}, ValueError),
            (200, [member(id=9)], {"Link": "invalid"}, ValueError),
            (200, [member(id=9)], {
                "X-Next-Page": "", "X-Page": "1", "X-Total-Pages": "2",
            }, ValueError),
            (200, [member(id=9)], {"X-Next-Page": "", "X-Page": "2"}, ValueError),
        ]:
            with self.subTest(status=status, headers=headers):
                ctx = FakeGitLab()
                preview = direct_member.preview_set_member(ctx, 42, 7, "guest")
                ctx.member_pages = {1: (status, data, headers)}
                with self.assertRaises(error):
                    direct_member.do_set_member(ctx, 42, 7, "guest", preview["expected"])
                self.assertEqual(ctx.writes, [])

    def test_missing_preview_refuses_membership_changes_without_api_access(self):
        for prior_member, snapshot_args in [(None, ()), (member(), (None,))]:
            with self.subTest(prior_member=prior_member):
                ctx = FakeGitLab()
                ctx.member = prior_member
                with self.assertRaisesRegex(ValueError, "preview"):
                    direct_member.do_set_member(ctx, 42, 7, "developer", *snapshot_args)
                self.assertEqual(ctx.calls, [])

    def test_add_posts_once_then_verifies_direct_member(self):
        ctx = FakeGitLab()
        preview = direct_member.preview_set_member(ctx, "example/project", 7, "guest")
        result = direct_member.do_set_member(ctx, "example/project", 7, "guest", preview["expected"])

        self.assertTrue(result["ok"])
        self.assertTrue(result["changed"])
        self.assertEqual(ctx.writes, [("POST", MEMBERS_PATH, {"user_id": 7, "access_level": 10})])
        self.assertEqual(ctx.calls[-1], ("GET", MEMBER_PATH))

    def test_update_put_preserves_expiry(self):
        ctx = FakeGitLab()
        ctx.member = member(expires_at="2099-06-26")
        preview = direct_member.preview_set_member(ctx, 42, 7, "maintainer")
        self.assertEqual(preview["endpoint"], f"PUT {MEMBER_PATH}")
        result = direct_member.do_set_member(ctx, 42, 7, "maintainer", preview["expected"])

        self.assertEqual(result["access_level"], 40)
        self.assertEqual(result["expires_at"], "2099-06-26")
        self.assertEqual(ctx.writes, [("PUT", MEMBER_PATH, {"access_level": 40, "expires_at": "2099-06-26"})])

    def test_existing_same_role_never_writes(self):
        ctx = FakeGitLab()
        ctx.member = member()
        preview = direct_member.preview_set_member(ctx, 42, 7, "reporter")
        result = direct_member.do_set_member(ctx, 42, 7, "reporter", preview["expected"])
        self.assertFalse(result["changed"])
        self.assertEqual(ctx.writes, [])

    def test_complex_or_malformed_grants_never_write(self):
        for record in [member(member_role_id=99), member(member_role={"id": 99}),
                       member(access_level=50), member(membership_state="awaiting"),
                       member(state="blocked"), member(id=8), member(expires_at="unknown"),
                       member(expires_at="2000-01-01"), member(pending_approval=True),
                       member(source_type="Group"), member(source_id=99),
                       {"id": 7, "access_level": 20}, []]:
            with self.subTest(record=record):
                ctx = FakeGitLab()
                ctx.member = member()
                preview = direct_member.preview_set_member(ctx, 42, 7, "maintainer")
                ctx.member = record
                with self.assertRaises(ValueError):
                    direct_member.do_set_member(ctx, 42, 7, "maintainer", preview["expected"])
                self.assertEqual(ctx.writes, [])

    def test_change_after_preview_refuses_without_write(self):
        for field, replacement in [
            ("member", member()),
            ("project", {"id": 99, "path_with_namespace": "example/project",
                         "permissions": {"project_access": {"access_level": 40}}}),
            ("user", {"id": 7, "username": "renamed-user", "state": "active"}),
            ("url", "https://different.example.invalid"),
        ]:
            with self.subTest(field=field):
                ctx = FakeGitLab()
                preview = direct_member.preview_set_member(ctx, "example/project", 7, "guest")
                setattr(ctx, field, replacement)
                with self.assertRaisesRegex(ValueError, "changed"):
                    direct_member.do_set_member(ctx, "example/project", 7, "guest", preview["expected"])
                self.assertEqual(ctx.writes, [])

    def test_pending_approval_is_failure_even_if_a_direct_grant_matches(self):
        ctx = FakeGitLab()
        preview = direct_member.preview_set_member(ctx, 42, 7, "developer")
        ctx.write_response = {"queued_users": {"example-user": "Request queued"}, "status": "success"}
        with self.assertRaisesRegex(ValueError, "approval"):
            direct_member.do_set_member(ctx, 42, 7, "developer", preview["expected"])
        self.assertEqual(len(ctx.writes), 1)

    def test_readback_does_not_accept_missing_or_wrong_role_or_changed_expiration(self):
        for record in [None, GitLabPermissionError("forbidden", status=403),
                       member(id=8, access_level=40), member(access_level=30),
                       member(access_level=40, expires_at="2099-08-10")]:
            with self.subTest(record=record):
                ctx = FakeGitLab()
                preview = direct_member.preview_set_member(ctx, 42, 7, "maintainer")
                ctx.after_write = record
                with self.assertRaisesRegex(ValueError, "verify"):
                    direct_member.do_set_member(ctx, 42, 7, "maintainer", preview["expected"])
                self.assertEqual(len(ctx.writes), 1)
                self.assertEqual(ctx.calls[-1], ("GET", MEMBER_PATH))

    def test_transport_failure_has_no_write_retry(self):
        ctx = FakeGitLab()
        preview = direct_member.preview_set_member(ctx, 42, 7, "developer")
        ctx.write_response = GitLabTransportError("timeout")
        with self.assertRaises(GitLabTransportError):
            direct_member.do_set_member(ctx, 42, 7, "developer", preview["expected"])
        self.assertEqual(len(ctx.writes), 1)

    def test_bad_arguments_never_contact_api(self):
        for args in [(42, True, "guest"), (42, 0, "guest"), (42, "7", "guest"),
                     (42, 7, "owner"), ("example/..", 7, "guest"), (0, 7, "guest")]:
            with self.subTest(args=args):
                ctx = FakeGitLab()
                preview = direct_member.preview_set_member(ctx, 42, 7, "guest")
                ctx.calls.clear()
                with self.assertRaises(ValueError):
                    direct_member.do_set_member(ctx, *args, expected=preview["expected"])
                self.assertEqual(ctx.calls, [])
