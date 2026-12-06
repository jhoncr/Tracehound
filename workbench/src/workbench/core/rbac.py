from __future__ import annotations

from collections.abc import Iterable

from workbench.core.errors import ForbiddenError, NotFoundError, ValidationError
from workbench.core.models import (
    GroupGrantRole,
    MCPAuthMode,
    MCPServerRecord,
    RoomGroupGrantRecord,
    RoomRecord,
    RoomRole,
    SkillRecord,
)

ROLE_PRECEDENCE: dict[RoomRole, int] = {
    "viewer": 1,
    "editor": 2,
    "owner": 3,
}

_GROUP_GRANT_ALLOWED_ROLES: frozenset[str] = frozenset({"editor", "viewer"})


def max_role(a: RoomRole | None, b: RoomRole | None) -> RoomRole | None:
    """Return the higher-precedence role under viewer < editor < owner."""
    if a is None:
        return b
    if b is None:
        return a
    return a if ROLE_PRECEDENCE[a] >= ROLE_PRECEDENCE[b] else b


def resolve_effective_room_role(
    room: RoomRecord,
    *,
    user_subject: str,
    user_groups: Iterable[str] = (),
    member_role: RoomRole | None = None,
    group_grants: Iterable[RoomGroupGrantRecord] = (),
) -> RoomRole | None:
    """Resolve effective room role according to §4.6.

    role = max(
        room.owner_subject -> owner,
        room_members.role,
        max_{g in user_groups}(room_group_grants[g]) [capped at editor],
        visibility == 'org_wide' -> viewer,
    )
    """
    if room.deleted_at is not None:
        return None

    role: RoomRole | None = None

    if room.owner_subject == user_subject:
        role = max_role(role, "owner")

    if member_role is not None:
        role = max_role(role, member_role)

    group_set = set(user_groups)
    for grant in group_grants:
        if grant.okta_group in group_set:
            # Defense in depth: group grants can NEVER confer 'owner' (§4.6 #1).
            capped: RoomRole = "editor" if grant.role == "editor" else "viewer"
            role = max_role(role, capped)

    if room.visibility == "org_wide":
        role = max_role(role, "viewer")

    return role


def has_min_role(effective_role: RoomRole | None, required: RoomRole) -> bool:
    """Return True if effective_role meets or exceeds required role."""
    if effective_role is None:
        return False
    return ROLE_PRECEDENCE[effective_role] >= ROLE_PRECEDENCE[required]


def require_room_access(
    effective_role: RoomRole | None,
    required: RoomRole = "viewer",
    *,
    resource_label: str = "Resource",
) -> RoomRole:
    """Enforce room RBAC with §4.6 #5 anti-enumeration semantics.

    - Callers lacking even 'viewer' access receive 404 NotFoundError (never 403).
    - Callers with 'viewer'/'editor' lacking the required higher role receive 403 ForbiddenError.
    """
    if effective_role is None:
        raise NotFoundError(f"{resource_label} not found.")
    if not has_min_role(effective_role, required):
        raise ForbiddenError(
            f"This action requires '{required}' room access.",
            code="INSUFFICIENT_ROOM_ROLE",
            details={"required_role": required, "effective_role": effective_role},
        )
    return effective_role


def validate_group_grant_role(role: str) -> GroupGrantRole:
    """Ensure room_group_grants.role is strictly 'editor' or 'viewer' (never 'owner')."""
    if role not in _GROUP_GRANT_ALLOWED_ROLES:
        raise ValidationError(
            "Group grants may only confer 'editor' or 'viewer' roles; 'owner' is forbidden.",
            code="INVALID_GROUP_GRANT_ROLE",
            details={"role": role},
        )
    return role  # type: ignore[return-value]


def ensure_not_last_owner(
    owner_subjects: set[str],
    target_subject: str,
    *,
    new_role: RoomRole | None = None,
) -> None:
    """Reject removing or demoting the last explicit owner of a room (§4.6 #2)."""
    if new_role == "owner":
        return
    if target_subject in owner_subjects and len(owner_subjects) <= 1:
        raise ForbiddenError(
            "Cannot remove or demote the last owner of a room.",
            code="LAST_OWNER_PROTECTED",
        )


def can_manage_chat(
    effective_role: RoomRole | None,
    *,
    chat_created_by: str,
    user_subject: str,
) -> bool:
    """Owners may rename/delete any room chat; editors may manage only their own chats."""
    if effective_role == "owner":
        return True
    if effective_role == "editor":
        return chat_created_by == user_subject
    return False


def require_chat_manage_access(
    effective_role: RoomRole | None,
    *,
    chat_created_by: str,
    user_subject: str,
) -> None:
    require_room_access(effective_role, "viewer", resource_label="Chat")
    if not can_manage_chat(
        effective_role,
        chat_created_by=chat_created_by,
        user_subject=user_subject,
    ):
        raise ForbiddenError(
            "Only the chat creator or a room owner may modify or delete this chat.",
            code="CHAT_MANAGE_FORBIDDEN",
        )


def can_read_skill(
    skill: SkillRecord,
    *,
    user_subject: str,
    user_groups: Iterable[str] = (),
    skill_groups: Iterable[str] = (),
) -> bool:
    """Check whether caller can view/use a skill."""
    if skill.owner_subject == user_subject:
        return True
    if skill.visibility == "org_wide":
        return True
    if skill.visibility == "group":
        return bool(set(user_groups) & set(skill_groups))
    return False


def can_edit_skill(
    skill: SkillRecord,
    *,
    user_subject: str,
    is_admin: bool = False,
) -> bool:
    """Check whether caller can update/delete a skill."""
    if skill.owner_subject == user_subject:
        return True
    if skill.is_org_curated and is_admin:
        return True
    return False


def require_skill_read_access(
    skill: SkillRecord | None,
    *,
    user_subject: str,
    user_groups: Iterable[str] = (),
    skill_groups: Iterable[str] = (),
) -> SkillRecord:
    if skill is None or not can_read_skill(
        skill,
        user_subject=user_subject,
        user_groups=user_groups,
        skill_groups=skill_groups,
    ):
        raise NotFoundError("Skill not found.")
    return skill


def require_skill_edit_access(
    skill: SkillRecord | None,
    *,
    user_subject: str,
    user_groups: Iterable[str] = (),
    skill_groups: Iterable[str] = (),
    is_admin: bool = False,
) -> SkillRecord:
    resolved = require_skill_read_access(
        skill,
        user_subject=user_subject,
        user_groups=user_groups,
        skill_groups=skill_groups,
    )
    if not can_edit_skill(resolved, user_subject=user_subject, is_admin=is_admin):
        raise ForbiddenError("Only the skill owner may modify this skill.")
    return resolved


def can_read_mcp_server(server: MCPServerRecord, *, user_subject: str) -> bool:
    """Check whether caller can view/connect to an MCP server."""
    if server.is_org_catalog or server.visibility == "org_wide":
        return True
    return bool(server.owner_subject == user_subject)


def can_edit_mcp_server(
    server: MCPServerRecord,
    *,
    user_subject: str,
    is_admin: bool = False,
) -> bool:
    """Org-catalog MCP servers require admin; custom MCPs require owner or admin."""
    if server.is_org_catalog:
        return is_admin
    return server.owner_subject == user_subject or is_admin


def require_mcp_read_access(
    server: MCPServerRecord | None,
    *,
    user_subject: str,
) -> MCPServerRecord:
    if server is None or not can_read_mcp_server(server, user_subject=user_subject):
        raise NotFoundError("MCP server not found.")
    return server


def require_mcp_edit_access(
    server: MCPServerRecord | None,
    *,
    user_subject: str,
    is_admin: bool = False,
) -> MCPServerRecord:
    resolved = require_mcp_read_access(server, user_subject=user_subject)
    if not can_edit_mcp_server(resolved, user_subject=user_subject, is_admin=is_admin):
        raise ForbiddenError("You do not have permission to modify this MCP server.")
    return resolved


def can_attach_mcp_to_room(
    effective_role: RoomRole | None,
    server: MCPServerRecord,
) -> bool:
    """Editors+ may attach org-catalog MCPs; only owners may attach custom MCPs (§4.6)."""
    if server.is_org_catalog:
        return has_min_role(effective_role, "editor")
    return has_min_role(effective_role, "owner")


def validate_mcp_auth_mode(
    auth_mode: MCPAuthMode,
    *,
    is_org_catalog: bool,
    allow_unauthenticated_custom: bool = False,
) -> None:
    """Enforce §4.6 #3: okta_passthrough is strictly restricted to org-catalog MCPs."""
    if auth_mode == "okta_passthrough" and not is_org_catalog:
        raise ForbiddenError(
            "auth_mode='okta_passthrough' is restricted to org-catalog MCP servers.",
            code="OKTA_PASSTHROUGH_ORG_ONLY",
        )
    if auth_mode == "none" and not is_org_catalog and not allow_unauthenticated_custom:
        raise ForbiddenError(
            "Unauthenticated custom MCP servers are disabled by policy.",
            code="UNAUTHENTICATED_MCP_FORBIDDEN",
        )
