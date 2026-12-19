"""Schemas for admin user and RBAC management endpoints."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from faden_backend.services.password_policy import MAX_LENGTH, MIN_LENGTH


class PermissionDTO(BaseModel):
    """A single resource/action permission."""

    id: uuid.UUID
    resource: str
    action: str


class RoleDTO(BaseModel):
    """Role with its attached permissions."""

    id: uuid.UUID
    name: str
    description: str | None = None
    is_builtin: bool = False
    created_at: datetime
    permissions: list[PermissionDTO] = Field(default_factory=list)
    user_count: int = 0


class CreateRoleRequest(BaseModel):
    """Create a new custom role."""

    name: str = Field(..., min_length=1, max_length=64)
    description: str | None = None
    permission_ids: list[uuid.UUID] = Field(default_factory=list)


class UpdateRoleRequest(BaseModel):
    """Update a custom role."""

    name: str | None = Field(default=None, min_length=1, max_length=64)
    description: str | None = None
    permission_ids: list[uuid.UUID] | None = None


class SetUserActiveRequest(BaseModel):
    """Suspend an account (``false``) or let it back in (``true``)."""

    active: bool


class UserTeamDTO(BaseModel):
    """A team the person belongs to: membership gives the team's roles (the home team is separate)."""

    id: uuid.UUID
    name: str
    #: Who keeps the membership: ``None``, an administrator; ``provider:<key>``, that sign-in provider.
    source: str | None = None
    #: The team is archived: it keeps its members but takes no new ones.
    archived: bool = False


class AdminUserDTO(BaseModel):
    """User profile including roles and effective permissions."""

    id: uuid.UUID
    email: str
    is_active: bool
    is_superuser: bool
    is_verified: bool
    usage_group_id: uuid.UUID | None = None
    usage_group_name: str | None = None
    #: Lets the user's agents attach any local MCP server (switched by admins).
    developer_mode: bool = False
    developer_mode_until: datetime | None = None
    roles: list[RoleDTO] = Field(default_factory=list)
    permissions: list[PermissionDTO] = Field(default_factory=list)
    #: The teams the person is a member of, by name.
    teams: list[UserTeamDTO] = Field(default_factory=list)


class MeAccessDTO(BaseModel):
    """Current-user access snapshot for UI gating."""

    id: uuid.UUID
    email: str
    is_superuser: bool
    roles: list[RoleDTO] = Field(default_factory=list)
    permissions: list[PermissionDTO] = Field(default_factory=list)
    #: Maintains at least one agent: a right on those agents, not an RBAC permission.
    maintains_agents: bool = False
    #: Sees the details of at least one agent as a member in another role (e.g. auditor), without managing it.
    inspects_agents: bool = False


class SetAdministratorRequest(BaseModel):
    """Grant (``true``) or remove (``false``) the administrator right; recorded with the reason."""

    administrator: bool
    reason: str = Field(min_length=10, max_length=500)
    #: When removing the right: keep the person's built-in ``admin`` role. By default it is taken too.
    keep_admin_role: bool = False


class CreatePasswordResetLinkRequest(BaseModel):
    """A one-time link that sets a new password for the account; recorded with the reason."""

    reason: str = Field(min_length=10, max_length=500)
    #: How long the link works: an hour, or a day for a person reached later.
    valid_hours: Literal[1, 24] = 1


class PasswordResetLinkDTO(BaseModel):
    """The link's token, shown this once (the console makes the address), and when it expires."""

    token: str
    expires_at: datetime


class HandOverRequest(BaseModel):
    """Move a right from one person to another in one step; recorded with both names and the reason."""

    right: Literal["administrator", "auditor"]
    to_user_id: uuid.UUID
    reason: str = Field(min_length=10, max_length=500)
    #: For the administrator right: let the one who gives it up keep the built-in ``admin`` role.
    keep_admin_role: bool = False


class UpdateUserRolesRequest(BaseModel):
    """Replace the set of assigned roles for a user."""

    role_ids: list[uuid.UUID] = Field(default_factory=list)


class ChangePasswordRequest(BaseModel):
    """Self-service password change."""

    current_password: str = Field(..., min_length=1)
    new_password: str = Field(..., min_length=MIN_LENGTH, max_length=MAX_LENGTH)


class GenerateApiTokenRequest(BaseModel):
    """Request to generate an API gateway JWT token."""

    tenant_id: str | None = Field(
        default=None,
        max_length=128,
        description=(
            "Not needed: a token is in its account's tenant. Older clients send `default`; "
            "naming another tenant is refused."
        ),
    )
    expires_in: int | None = Field(
        default=None,
        gt=0,
        description=(
            "Token lifetime in seconds: by default users.api_token_default_lifetime_s, "
            "at most users.api_token_max_lifetime_s. Every API token expires."
        ),
    )
    name: str | None = Field(
        default=None, max_length=200, description="What the token is for, to tell it apart.",
    )


class ApiTokenResponse(BaseModel):
    """Response containing the generated API token. The token is shown this once."""

    token: str
    expires_in: int | None = None
    id: uuid.UUID
    name: str | None = None
    expires_at: datetime | None = None


class ApiTokenDTO(BaseModel):
    """An API token as its owner and administrators see it: never the token itself."""

    id: uuid.UUID
    name: str | None = None
    tenant_id: str
    created_at: datetime
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    #: Its latest use within the kept period: when, from which address, with which client, on which route.
    last_used_at: datetime | None = None
    last_used_address: str | None = None
    last_used_client: str | None = None
    last_used_route: str | None = None
    #: Its uses in the last 30 days.
    recent_uses: int = 0


class AdminApiTokenDTO(ApiTokenDTO):
    """An API token in the overview of everyone's: with its owner."""

    user_id: uuid.UUID
    email: str


class ApiTokenUseDTO(BaseModel):
    """One use of an API token."""

    at: datetime
    address: str | None = None
    client: str | None = None
    route: str | None = None


class UpdateUserUsageGroupRequest(BaseModel):
    """The group a user's usage is attributed to; ``null`` clears it."""

    usage_group_id: uuid.UUID | None = None


class CreateUserRequest(BaseModel):
    """Admin-initiated user creation."""

    email: str
    password: str = Field(..., min_length=MIN_LENGTH, max_length=MAX_LENGTH)
    is_superuser: bool = False
    role_ids: list[uuid.UUID] = Field(default_factory=list)


# ── User preferences ─────────────────────────────────────────────────


class UserPreferencesRead(BaseModel):
    """Current user's preferences blob."""

    preferences: dict = Field(default_factory=dict)


class UserPreferencesUpdate(BaseModel):
    """Partial merge-update for user preferences."""

    preferences: dict = Field(..., description="Keys to merge into existing preferences.")
