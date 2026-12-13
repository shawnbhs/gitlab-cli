"""Preview and set a user's direct project membership; never touch group grants."""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from .context import GitLabError, GitLabNotFoundError

ROLE_LEVELS = {"guest": 10, "reporter": 20, "developer": 30, "maintainer": 40}
_MEMBER_PAGE_SIZE = 100
_MAX_MEMBER_PAGES = 200


def _positive_id(value: object) -> bool:
    return type(value) is int and value > 0


def _project_identity(ctx: Any, project: str | int) -> tuple[int, str]:
    ref = str(project).strip() if type(project) in (int, str) else ""
    if re.fullmatch(r"[0-9]+", ref) and int(ref) > 0:
        expected_id = int(ref)
    elif re.fullmatch(r"[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)+", ref) and not (
        {".", ".."} & set(ref.split("/"))
    ):
        expected_id = None
    else:
        raise ValueError("project must be a positive ID or a full namespace/project path")

    data = ctx.get(f"/projects/{quote(ref, safe='')}")
    if not isinstance(data, dict) or not _positive_id(data.get("id")):
        raise ValueError("could not confirm project ID")
    project_id, path = data["id"], data.get("path_with_namespace")
    if not isinstance(path, str) or not path or (
        project_id != expected_id if expected_id is not None else path != ref
    ):
        raise ValueError("project lookup did not confirm the exact project")
    permissions = data.get("permissions")
    if not isinstance(permissions, dict) or not any(
        isinstance(access, dict) and type(access.get("access_level")) is int
        and access["access_level"] in (40, 50)
        for access in (permissions.get("project_access"), permissions.get("group_access"))
    ):
        raise ValueError("could not confirm project membership management permissions")
    return project_id, path


def _user_identity(ctx: Any, user_id: int) -> str:
    data = ctx.get(f"/users/{user_id}")
    if (not isinstance(data, dict) or not _positive_id(data.get("id"))
            or data["id"] != user_id or not isinstance(data.get("username"), str)
            or not data["username"]):
        raise ValueError("user lookup did not confirm the exact user")
    if data.get("state") != "active" or data.get("locked"):
        raise ValueError("user must be active and unlocked")
    return data["username"]


def _next_member_page(headers: Any, links: dict, page: int, failure: str) -> bool | None:
    """True for a confirmed next page, False for an explicit end, None if unknown."""
    expected = str(page + 1)
    if headers.get("X-Page", str(page)).strip() != str(page):
        raise ValueError(failure)
    offset = headers.get("X-Next-Page")
    signals = []
    if offset is not None:
        offset = offset.strip()
        if offset not in ("", expected):
            raise ValueError(failure)
        signals.append(bool(offset))

    if headers.get("Link"):
        if not links or not set(links) <= {"next", "prev", "first", "last"}:
            raise ValueError(failure)
        if "next" in links:
            # Check the cursor, never follow the URL or change the original route.
            try:
                query = parse_qs(urlsplit(links["next"]["url"]).query, keep_blank_values=True)
            except ValueError:
                raise ValueError(failure) from None
            if query.get("page") != [expected]:
                raise ValueError(failure)
        signals.append("next" in links)

    pages = headers.get("X-Total-Pages")
    if pages is not None:
        if not re.fullmatch(r"[0-9]{1,20}", pages):
            raise ValueError(failure)
        page_count = int(pages)
        if page > max(1, page_count):
            raise ValueError(failure)
        signals.append(page < page_count)

    if signals and any(signal != signals[0] for signal in signals):
        raise ValueError(failure)
    return signals[0] if signals else None


def _confirm_direct_absence(ctx: Any, project_id: int, user_id: int) -> None:
    """Only a complete, consistent direct roster can corroborate a member 404."""
    path = f"/projects/{project_id}/members"
    failure = "could not confirm direct membership absence"
    seen: set[int] = set()
    total = None
    for page in range(1, _MAX_MEMBER_PAGES + 1):
        # The general paginator treats an empty body or invalid cursor as end of data.
        response = ctx._request("GET", path, params={"page": page, "per_page": _MEMBER_PAGE_SIZE})
        rows = ctx._parse(response, path)
        if response.status_code != 200 or not isinstance(rows, list):
            raise ValueError(failure)
        for row in rows:
            member_id = row.get("id") if isinstance(row, dict) else None
            if not _positive_id(member_id) or member_id == user_id or member_id in seen:
                raise ValueError(failure)
            seen.add(member_id)

        reported = response.headers.get("X-Total")
        if reported is not None:
            if not re.fullmatch(r"[0-9]{1,20}", reported):
                raise ValueError(failure)
            count = int(reported)
            if total is not None and count != total:
                raise ValueError(failure)
            total = count
        more = _next_member_page(response.headers, response.links, page, failure)
        if more is True and (not rows or total == len(seen)):
            raise ValueError(failure)
        if total is not None and len(seen) > total:
            raise ValueError(failure)
        # Without pagination metadata, only an empty page proves exhaustion.
        if more is False or not rows or total == len(seen):
            if total is not None and total != len(seen):
                raise ValueError(failure)
            return
    # ponytail: bound the scan; add a server-side exact lookup only if its contract proves absence.
    raise ValueError(failure)


def _direct_grant(ctx: Any, project_id: int, user_id: int, username: str) -> dict:
    data = ctx.get(f"/projects/{project_id}/members/{user_id}")
    if (not isinstance(data, dict) or not _positive_id(data.get("id")) or data["id"] != user_id
            or data.get("username", username) != username):
        raise ValueError("direct member lookup did not confirm the exact user")

    level = data.get("access_level")
    if (not _positive_id(level) or level not in ROLE_LEVELS.values()
            or any(data.get(key) is not None for key in ("member_role_id", "member_role"))
            or data.get("state", "active") != "active" or data.get("locked")
            or data.get("membership_state", "active") != "active" or _approval_pending(data)
            or data.get("source_type", "Project") != "Project"
            or data.get("source_id", project_id) != project_id):
        raise ValueError("refusing to replace a complex or inactive direct membership")
    if "expires_at" not in data:
        raise ValueError("could not confirm direct membership expiration")
    expires_at = data["expires_at"]
    if expires_at is not None:
        if not isinstance(expires_at, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", expires_at):
            raise ValueError("direct membership expiration must be YYYY-MM-DD or null")
        try:
            expiry_date = date.fromisoformat(expires_at)
        except ValueError:
            raise ValueError("direct membership expiration is not a valid date") from None
        if expiry_date <= datetime.now(timezone.utc).date():
            raise ValueError("refusing to change an expired or expiring-today direct membership")
    created_at = data.get("created_at")
    if created_at is not None and not isinstance(created_at, str):
        raise ValueError("direct membership creation timestamp has an unexpected format")
    return {"access_level": level, "expires_at": expires_at, "created_at": created_at}


def _snapshot(ctx: Any, project: str | int, user_id: int, role: str,
              expected: dict | None = None, *, require_member: bool = False) -> dict:
    if not _positive_id(user_id):
        raise ValueError("user_id must be a positive integer")
    if not isinstance(role, str) or role not in ROLE_LEVELS:
        raise ValueError("role must be guest, reporter, developer or maintainer")
    project_id, project_path = _project_identity(ctx, project)
    username = _user_identity(ctx, user_id)
    snapshot = {"instance": hashlib.sha256(ctx.url.encode()).hexdigest(),
                "project_id": project_id, "project": project_path, "user_id": user_id,
                "username": username, "access_level": ROLE_LEVELS[role]}
    if expected is not None and (
        not isinstance(expected, dict) or any(expected.get(k) != v for k, v in snapshot.items())
    ):
        raise ValueError("project, user, instance or requested role changed; preview again")
    try:
        snapshot["member"] = _direct_grant(ctx, project_id, user_id, username)
    except GitLabNotFoundError as exc:
        if require_member or exc.status != 404:
            raise
        _confirm_direct_absence(ctx, project_id, user_id)
        snapshot["member"] = None
    if expected is not None and snapshot != expected:
        raise ValueError("direct membership changed; preview again")
    return snapshot


def preview_set_member(ctx: Any, project: str | int, user_id: int, role: str) -> dict:
    """Describe the proposed direct grant using only GET."""
    from .actions import _preview

    snapshot = _snapshot(ctx, project, user_id, role)
    member = snapshot["member"]
    path = f"/projects/{snapshot['project_id']}/members"
    target = f"{snapshot['username']} (ID {user_id}) on '{snapshot['project']}'"
    expires_at = member["expires_at"] if member is not None else None
    if member is None:
        endpoint = f"POST {path}"
        summary = f"Add {target} as direct {role}."
    elif member["access_level"] == snapshot["access_level"]:
        endpoint = None
        summary = f"{target} already has direct {role} access; no change."
    else:
        endpoint = f"PUT {path}/{user_id}"
        prior_role = next(name for name, level in ROLE_LEVELS.items()
                          if level == member["access_level"])
        summary = f"Change direct access for {target} from {prior_role} to {role}."
    return _preview("set_member", summary, project=snapshot["project"], user_id=user_id,
                    role=role, expires_at=expires_at, endpoint=endpoint, expected=snapshot)


def _approval_pending(response: Any) -> bool:
    if not isinstance(response, dict):
        return False
    if any(response.get(key) for key in ("queued_users", "pending_approval", "approval_required")):
        return True
    signals = [response.get(key) for key in ("message", "status", "state", "membership_state")]
    if isinstance(response.get("message"), dict):
        signals.extend(response["message"].values())
    return any(isinstance(value, str) and any(
        word in value.casefold() for word in ("queued", "approval", "awaiting", "pending")
    ) for value in signals)


def do_set_member(ctx: Any, project: str | int, user_id: int, role: str,
                  expected: dict | None = None) -> dict:
    """Require and recheck the preview before writing, then verify the direct grant."""
    if expected is None:
        raise ValueError("direct membership preview required; preview again")
    prior = _snapshot(ctx, project, user_id, role, expected)
    project_id, level, member = prior["project_id"], prior["access_level"], prior.pop("member")
    expires_at = member["expires_at"] if member is not None else None
    changed = member is None or member["access_level"] != level
    if changed:
        path = f"/projects/{project_id}/members"
        if member is None:
            response = ctx.post(path, {"user_id": user_id, "access_level": level})
        else:
            body: dict[str, Any] = {"access_level": level}
            if expires_at is not None:
                body["expires_at"] = expires_at
            response = ctx.put(f"{path}/{user_id}", body)
        if _approval_pending(response):
            raise ValueError("GitLab reported pending membership approval; no active grant verified")

        # No conditional-write API: catch mismatches, never replay an ambiguous write.
        failure = "could not verify the requested direct grant after the write; inspect before retrying"
        try:
            observed = _snapshot(ctx, project_id, user_id, role, require_member=True)
        except (GitLabError, ValueError):
            raise ValueError(failure) from None
        actual = observed.pop("member")
        if (observed != prior or actual is None or actual["access_level"] != level
                or actual["expires_at"] != expires_at
                or (member is not None and actual["created_at"] != member["created_at"])):
            raise ValueError(failure)
    return {"action": "set_member", "ok": True, "changed": changed,
            "project": prior["project"], "project_id": project_id, "user_id": user_id,
            "username": prior["username"], "role": role, "access_level": level, "expires_at": expires_at}
