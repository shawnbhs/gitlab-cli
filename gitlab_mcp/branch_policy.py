"""Preview and verify role-only protection for one exact GitLab branch."""

from __future__ import annotations

import re
from fnmatch import fnmatchcase
from typing import Any
from urllib.parse import quote

from .context import GitLabError

_ROLES = {"developer": 30, "maintainer": 40}
_LEVELS = {0, *_ROLES.values()}
_GRANTS = ("push_access_levels", "merge_access_levels", "unprotect_access_levels")
_RULE_FIELDS = {"id", "name", "inherited", "allow_force_push", "code_owner_approval_required", *_GRANTS}
_GRANT_FIELDS = {"id", "access_level", "access_level_description", "user_id", "group_id",
                 "deploy_key_id"}
_MAX_PAGES = 100


class _PolicyRefused(GitLabError):
    """Current state cannot be safely changed by this role-only action."""


def _positive_id(value: Any) -> bool:
    return type(value) is int and value > 0


def _validate_branch(branch: str) -> None:
    if (not isinstance(branch, str) or not branch or branch == "@"
            or branch.startswith(("-", "refs/heads/")) or branch.endswith(".")
            or ".." in branch or "@{" in branch
            or re.search(r"[\x00-\x20\x7f-\x9f~^:?*\[\]\\]", branch)
            or any(not part or part.startswith(".") or part.endswith(".lock")
                   for part in branch.split("/"))):
        raise _PolicyRefused("branch must be an exact, unqualified Git branch name")


def _project(ctx: Any, project: str | int) -> tuple[int, str]:
    ref = str(project)
    is_id = ref.isascii() and ref.isdecimal()
    if not is_id and not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)+", ref):
        raise _PolicyRefused("project must be a positive ID or namespace/project path")
    if any(part in {".", ".."} for part in ref.split("/")):
        raise _PolicyRefused("project path contains an invalid component")
    # Resolve again through GET, not the context's project-ID cache.
    record = ctx.get(f"/projects/{quote(ref, safe='')}")
    pid = record.get("id") if isinstance(record, dict) else None
    path = record.get("path_with_namespace") if isinstance(record, dict) else None
    if (not _positive_id(pid) or not isinstance(path, str) or not path
            or (pid != int(ref) if is_id else path != ref)):
        raise _PolicyRefused("GitLab did not confirm the requested project identity")
    return pid, path


def _protected_rules(ctx: Any, path: str) -> list[dict]:
    # Public paginate() cannot distinguish empty/non-JSON pages and missing or
    # malformed next-page metadata from EOF. Use the same authenticated GET and parser.
    rules: list[dict] = []
    total = None
    total_pages = None
    for page in range(1, _MAX_PAGES + 1):
        response = ctx._request("GET", path, params={"page": page, "per_page": 100})
        rows = ctx._parse(response, path)
        next_page = response.headers.get("X-Next-Page")
        this_page = response.headers.get("X-Page", str(page))
        declared_total = response.headers.get("X-Total")
        if declared_total is not None:
            if (not re.fullmatch(r"[0-9]{1,12}", declared_total)
                    or (total is not None and int(declared_total) != total)):
                raise _PolicyRefused("protected branch listing has inconsistent totals")
            total = int(declared_total)
        declared_pages = response.headers.get("X-Total-Pages")
        if declared_pages is not None:
            if (not re.fullmatch(r"[0-9]{1,12}", declared_pages)
                    or (total_pages is not None and int(declared_pages) != total_pages)):
                raise _PolicyRefused("protected branch listing has inconsistent page totals")
            total_pages = int(declared_pages)
        if total_pages is not None and (bool(next_page) != (page < total_pages)
                                        or (page > total_pages and not (page == 1 and not rows))):
            raise _PolicyRefused("protected branch listing does not match its page total")
        if (response.status_code != 200 or not isinstance(rows, list)
                or len(rows) > 100 or this_page != str(page)
                or next_page not in {"", str(page + 1)}
                or (not rows and (page > 1 or next_page))
                or (not next_page and re.search(r'rel\s*=\s*"?next\b',
                                                response.headers.get("Link", ""), re.I))):
            raise _PolicyRefused("protected branch listing has incomplete pagination")
        rules.extend(rows)
        if not next_page:
            if total is not None and total != len(rules):
                raise _PolicyRefused("protected branch listing does not match its total")
            return rules
    raise _PolicyRefused("protected branch listing exceeded the safe page limit")


def _exact_rule(rules: list[dict], branch: str) -> dict | None:
    names: set[str] = set()
    matched = None
    for rule in rules:
        name = rule.get("name") if isinstance(rule, dict) else None
        if (not isinstance(name, str) or not name or name in names
                or re.search(r"[\x00-\x20\x7f-\x9f?\[\]\\]", name)):
            raise _PolicyRefused("protected branch listing contains ambiguous rule names")
        names.add(name)
        if "*" in name and fnmatchcase(branch, name):
            raise _PolicyRefused("a wildcard protection rule overlaps the requested branch")
        if name == branch:
            matched = rule
    return matched


def _rule_state(rule: dict) -> dict:
    if rule.get("inherited") is not False:
        raise _PolicyRefused("branch protection is inherited or inheritance is unknown")
    if (rule.keys() - _RULE_FIELDS or not _positive_id(rule.get("id"))
            or type(rule.get("allow_force_push")) is not bool
            or type(rule.get("code_owner_approval_required", False)) is not bool):
        raise _PolicyRefused("GitLab returned unknown branch protection fields")
    state = {
        "id": rule["id"], "allow_force_push": rule["allow_force_push"],
        "code_owner_approval_required": rule.get("code_owner_approval_required"),
    }
    for field in _GRANTS:
        rows = rule.get(field)
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise _PolicyRefused(f"{field} is not a single role grant")
        row = rows[0]
        level = row.get("access_level")
        if (row.keys() - _GRANT_FIELDS or not _positive_id(row.get("id"))
                or type(level) is not int or level not in _LEVELS
                or any(row.get(key) is not None for key in ("user_id", "group_id", "deploy_key_id"))):
            raise _PolicyRefused(f"{field} contains complex or unknown grants")
        state[field] = {"id": row["id"], "access_level": level}
    return state


def _snapshot(ctx: Any, project: str | int, branch: str, push: str, merge: str,
              prior: dict | None = None) -> dict:
    _validate_branch(branch)
    if not all(isinstance(role, str) and role in _ROLES for role in (push, merge)):
        raise _PolicyRefused("push and merge roles must be developer or maintainer")
    pid, path = _project(ctx, project)
    identity = {"instance": ctx.url, "project_id": pid, "project_path": path,
                "branch": branch, "push": push, "merge": merge}
    if prior is not None and any(prior.get(key) != value for key, value in identity.items()):
        raise _PolicyRefused("branch protection target changed since preview; run a new preview")
    record = ctx.get(f"/projects/{pid}/repository/branches/{quote(branch, safe='')}")
    if (not isinstance(record, dict) or record.get("name") != branch
            or type(record.get("protected")) is not bool):
        raise _PolicyRefused("GitLab did not confirm the exact branch and its protection status")
    rules = _protected_rules(ctx, f"/projects/{pid}/protected_branches")
    rule = _exact_rule(rules, branch)
    if record["protected"] != (rule is not None):
        raise _PolicyRefused("branch protection status conflicts with the exact rule listing")
    return {**identity, "rule": None if rule is None else _rule_state(rule)}


def _matches(state: dict) -> bool:
    rule = state["rule"]
    return (rule is not None and not rule["allow_force_push"]
            and rule["push_access_levels"]["access_level"] == _ROLES[state["push"]]
            and rule["merge_access_levels"]["access_level"] == _ROLES[state["merge"]])


def _patch_payload(state: dict) -> dict:
    payload: dict[str, Any] = {"allow_force_push": False}
    for kind in ("push", "merge"):
        row = state["rule"][f"{kind}_access_levels"]
        level = _ROLES[state[kind]]
        if row["access_level"] != level:
            payload[f"allowed_to_{kind}"] = [{"id": row["id"], "access_level": level}]
    return payload


def _update_rule(ctx: Any, path: str, state: dict) -> None:
    # GitLabContext has no public request()/patch(). Reuse its authenticated
    # transport, write guard and redacting parser, exactly as post()/put() do.
    ctx._ensure_writable()
    ctx._parse(ctx._request("PATCH", path, json=_patch_payload(state)), path)


def preview_protect_branch(ctx: Any, project: str | int, branch: str, push: str, merge: str) -> dict:
    """Read exact policy and produce a snapshot for the confirmed write."""
    try:
        state = _snapshot(ctx, project, branch, push, merge)
    except _PolicyRefused as exc:
        return {"action": "protect_branch", "ok": False, "danger": False,
                "summary": "Refused branch protection", "reasons": [str(exc)],
                "warnings": [], "expected": None}
    rule = state["rule"]
    method = "No change" if _matches(state) else "Create" if rule is None else "Update"
    warnings = []
    if method == "Update":
        warnings.append(f"Current push level: {rule['push_access_levels']['access_level']}; "
                        f"merge level: {rule['merge_access_levels']['access_level']}; "
                        f"force push: {'enabled' if rule['allow_force_push'] else 'disabled'}.")
    return {"action": "protect_branch", "ok": True, "danger": method != "No change",
            "summary": f"{method}: {state['project_path']} / {branch}. Push: {push}. Merge: {merge}. "
                       "Force push: disabled.",
            "reasons": [], "warnings": warnings, "expected": state}


def _verified_state(ctx: Any, project: str | int, state: dict) -> dict:
    try:
        result = _snapshot(ctx, project, state["branch"], state["push"], state["merge"], prior=state)
        if not _matches(result):
            raise _PolicyRefused("saved branch protection did not match the request")
        if state["rule"] is not None:
            desired = {**state["rule"], "allow_force_push": False}
            for kind in ("push", "merge"):
                key = f"{kind}_access_levels"
                desired[key] = {**desired[key], "access_level": _ROLES[state[kind]]}
            if result["rule"] != desired:
                raise _PolicyRefused("rule identity or unrelated protection settings changed")
        return result
    except GitLabError as exc:
        raise GitLabError(f"branch protection write returned success; readback failed: {exc}") from None


def do_protect_branch(ctx: Any, project: str | int, branch: str, push: str, merge: str,
                      expected: dict | None = None) -> dict:
    """Recheck approved policy, write at most once, and verify persisted state."""
    if not isinstance(expected, dict):
        raise _PolicyRefused("branch protection requires an approved preview snapshot")
    state = _snapshot(ctx, project, branch, push, merge, prior=expected)
    if state != expected:
        raise _PolicyRefused("branch protection changed since preview; run a new preview")
    if _matches(state):
        return {"action": "protect_branch", "ok": True, "changed": False, **state}
    rules = f"/projects/{state['project_id']}/protected_branches"
    if state["rule"] is None:
        ctx.post(rules, {"name": branch, "push_access_level": _ROLES[push],
                         "merge_access_level": _ROLES[merge], "allow_force_push": False})
    else:
        _update_rule(ctx, f"{rules}/{quote(branch, safe='')}", state)
    return {"action": "protect_branch", "ok": True, "changed": True,
            **_verified_state(ctx, project, state)}
