"""What administrators should know now (``GET /api/admin/notices``).

The notices come from core's own sources (restrictions on the tenant nothing enforces,
``services/tenant_restrictions.py``; the first purge of old request records still ahead,
``services/usage/notices.py``; requests to cloud models unmasked since PII was switched off,
``services/pii_off_notice.py``; deployments with settings no administrator approved,
``services/deployment_settings_notice.py``; a provider Fadenstack runs recorded as marking its own text, which
counts for nothing, ``services/text_marking_notice.py``; accounts with the ``admin`` role but not the
administrator right, ``services/admin_role_notice.py``; a nightly backup that failed, is not encrypted or has
not run, as the ``faden`` command recorded it, ``services/backup_notice.py``) and the sources registered in
``services/extensions.py`` (``admin_notices``). Each is a code, a severity and its values: the console words
it in the reader's language. A source that fails is logged and left out, so one broken source never hides the
others.

``DELETE /api/admin/notices/restrictions/{name}`` lifts a restriction nothing enforces, the action of its
notice.
``POST /api/admin/notices/admin-role-without-right/reviewed`` marks the accounts of the
``admin_role_without_right`` notice as reviewed, one audit event each.
"""

from __future__ import annotations

import json
import logging
from functools import partial
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi import Path as FastAPIPath
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from faden_backend.db.dao.audit_dao import AuditDAO
from faden_backend.db.dependencies import get_db_session
from faden_backend.db.models.containers import AuditResult
from faden_backend.db.models.users import User
from faden_backend.services import (
    admin_role_notice,
    backup_notice,
    deployment_settings_notice,
    pii_off_notice,
    runtime_exposure_notice,
    runtime_settings_notice,
    tenant_restrictions,
    text_marking_notice,
)
from faden_backend.services.extensions import AdminNoticeSource, registry
from faden_backend.services.usage import notices as usage_notices
from faden_backend.web.api.admin.dependencies import require_superuser

log = logging.getLogger(__name__)

router = APIRouter()


class AdminNoticeOut(BaseModel):
    """One notice: the console's text for ``code``, filled with ``params``."""

    code: str
    severity: Literal["info", "warning", "error"]
    params: dict[str, str | int]


@router.get("", response_model=list[AdminNoticeOut], name="admin_notices")
async def admin_notices(
    _admin: Annotated[User, Depends(require_superuser)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    request: Request,
) -> list[AdminNoticeOut]:
    """Every registered source's notices, errors first."""
    found: list[AdminNoticeOut] = []
    gateway = getattr(request.app.state, "llm_graph_trace_session_factory", None)
    purge = partial(usage_notices.purge_pending, gateway_sessions=gateway)
    pii_off = partial(pii_off_notice.notices, gateway_sessions=gateway)
    exposed = partial(runtime_exposure_notice.notices, docker=getattr(request.app.state, "docker", None))
    sources: list[AdminNoticeSource] = [
        tenant_restrictions.notices,
        purge,
        pii_off,
        text_marking_notice.notices,
        admin_role_notice.notices,
        backup_notice.notices,
        deployment_settings_notice.notices,
        runtime_settings_notice.notices,
        exposed,
        *registry.admin_notices,
    ]
    for source in sources:
        try:
            notices = await source(session)
        except Exception:
            log.exception("An admin notice source failed: %s", getattr(source, "__qualname__", source))
            continue
        found.extend(AdminNoticeOut(code=n.code, severity=n.severity, params=dict(n.params)) for n in notices)
    order = {"error": 0, "warning": 1, "info": 2}
    return sorted(found, key=lambda notice: order[notice.severity])


@router.delete(
    "/restrictions/{name}", status_code=status.HTTP_204_NO_CONTENT, name="lift_tenant_restriction",
)
async def lift_tenant_restriction(
    name: Annotated[str, FastAPIPath(max_length=64)],
    admin: Annotated[User, Depends(require_superuser)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> None:
    """Lift a restriction on the tenant that nothing installed enforces; refused while one does."""
    if name not in await tenant_restrictions.marked(session):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="The tenant has no such restriction",
        )
    if name in registry.tenant_restrictions:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This restriction is enforced; change it where it is kept.",
        )
    await tenant_restrictions.set_restricted(session, name, on=False)
    await AuditDAO(session).log(
        action="tenant.restriction.lift", target_type="tenant", target_id=tenant_restrictions.TENANT,
        result=AuditResult.ALLOW, actor_id=admin.id, severity="high",
        metadata_json=json.dumps({"restriction": name}),
    )


class AdminRoleReview(BaseModel):
    """The accounts the administrator saw on the notice: its ``names`` value, as shown."""

    names: str = Field(min_length=1, max_length=8000)


@router.post(
    "/admin-role-without-right/reviewed", status_code=status.HTTP_204_NO_CONTENT,
    name="review_admin_role_without_right",
)
async def review_admin_role_without_right(
    payload: AdminRoleReview,
    admin: Annotated[User, Depends(require_superuser)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> None:
    """Mark accounts that hold the ``admin`` role without the right as reviewed: one audit event each.

    Only superusers (ASVS 5.0 V8.2.1, V8.3.1). Only accounts still on the notice and named in the request
    count, so an account that gained the role after the notice was read stays on it.
    """
    seen = set(payload.names.split(admin_role_notice.SEPARATOR))
    accounts = [user for user in await admin_role_notice.unreviewed(session) if user.email in seen]
    if not accounts:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such account needs a review")
    audit = AuditDAO(session)
    for user in accounts:
        await audit.log(
            action=admin_role_notice.REVIEWED_ACTION, target_type="user", target_id=str(user.id),
            result=AuditResult.ALLOW, actor_id=admin.id, severity="normal",
            metadata_json=json.dumps({"email": user.email}),
        )
