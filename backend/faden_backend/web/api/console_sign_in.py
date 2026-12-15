"""Whether a console sign-in still holds: for a connection that stays open (a log tail, a live trace).

A route checks its caller once, through ``require_permission``. A connection that stays open checks again
on a timer with the sign-in's token, by the same rules: a current, unrevoked sign-in of an active person who
holds the permission (ASVS 5.0 V7.4.1, a revoked sign-in ends the connection; V8.2.1, the permission is
checked on the server).
"""

from __future__ import annotations

import uuid
from typing import Any

import jwt
from fastapi_users.db import SQLAlchemyUserDatabase
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from faden_backend.db.dao.rbac_dao import RbacDAO
from faden_backend.db.models.users import User, is_current_sign_in, is_sign_in_revoked, sign_in_ended_for_all
from faden_backend.settings import settings

#: Errors that say the database could not be asked, not that the caller was refused. Any other error in a
#: recheck ends the connection (ASVS 5.0 V16.5.3: a check that could not run is no yes).
UNCHECKED_ERRORS: tuple[type[BaseException], ...] = (
    OSError, TimeoutError, OperationalError, InterfaceError, PoolTimeoutError,
)
#: Rechecks in a row that could not reach the database before an open connection ends.
MAX_UNCHECKED = 2


class SignInRefusedError(Exception):
    """A sign-in that no longer holds; *status* is 401 (not signed in) or 403 (not allowed)."""

    def __init__(self, status: int, reason: str) -> None:
        self.status = status
        self.reason = reason
        super().__init__(reason)


async def verify_sign_in(session_factory: Any, token: str | None, permission: tuple[str, str]) -> User:
    """The person behind the console sign-in *token*, if it holds and they hold *permission*.

    The token is the ``fapiauth`` cookie's JWT, read with the same secret and the same rules as the HTTP
    routes: an active person, and *permission* unless a superuser (see ``require_permission``).
    """
    if not token:
        raise SignInRefusedError(401, "Not authenticated")
    try:
        payload = jwt.decode(
            token,
            settings.users_secret,
            algorithms=["HS256"],
            audience=["fastapi-users:auth"],
        )
        user_id = payload.get("sub")
        if not user_id:
            raise ValueError("Missing sub claim")
        if not is_current_sign_in(payload):
            raise ValueError("A sign-in from before sign-ins expired")
        user_uuid = uuid.UUID(str(user_id))
    except (jwt.PyJWTError, ValueError):
        raise SignInRefusedError(401, "Invalid token") from None

    async with session_factory() as session:
        user = await SQLAlchemyUserDatabase(session, User).get(user_uuid)
        if user is None or not user.is_active:
            raise SignInRefusedError(403, "User not found or inactive")
        # The same rules as the HTTP routes: not ended with the account's others, not logged out.
        # API tokens carry no console audience and fail the decode above; the ``typ`` test is a second guard.
        if payload.get("typ") != "api" and (
            sign_in_ended_for_all(payload, user.sessions_valid_after)
            or await is_sign_in_revoked(session, str(payload["jti"]))
        ):
            raise SignInRefusedError(401, "Invalid token")
        if not user.is_superuser and not await RbacDAO(session).has_permission(user.id, *permission):
            raise SignInRefusedError(403, f"Permission denied: {permission[0]}:{permission[1]}")
        return user
