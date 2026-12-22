"""Who may call the MCP service: the backend and the gateway, by the service token.

Two dependencies, one per kind of route, so that each can grow on its own:

- ``get_auth_context`` for the admin routes (``/admin``): the backend's admin
  proxy, which lets only platform administrators through. A person's assertion
  may later sit beside the token here; until then the token is the only way in.
  A signed-in person's own token is not accepted: the routes check no role, and
  a stdio server starts a program.
- ``verify_service_token`` for the internal routes (``/internal``): the gateway
  and the backend.

Both fail closed: with no service token configured, every call is refused
(ASVS 5.0 V13.2.1, V13.3.1). The token is compared in constant time.
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from faden_mcp.settings import settings


@dataclass(frozen=True)
class AuthContext:
    """The caller of an admin route: for now always the backend, default tenant."""

    user_id: str
    tenant_id: str


_bearer_scheme = HTTPBearer(auto_error=False)


def _check(token: str | None) -> None:
    """Refuse unless *token* is the configured service token.

    503 when none is configured, 401 when none is given, 403 for another.
    """
    expected = settings.service_token
    if not expected:
        raise HTTPException(
            status_code=503, detail="The service token is not configured.",
        )
    if not token:
        raise HTTPException(status_code=401, detail="Missing service token.")
    if not hmac.compare_digest(token.encode(), expected.encode()):
        raise HTTPException(status_code=403, detail="Invalid service token.")


async def get_auth_context(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> AuthContext:
    """FastAPI dependency for the admin routes: the backend, by the service token."""
    _check(credentials.credentials if credentials else None)
    return AuthContext(user_id="service", tenant_id="default")


async def verify_service_token(request: Request) -> None:
    """FastAPI dependency for the internal routes: the service token, as bearer."""
    header = request.headers.get("authorization", "")
    _check(header[7:] if header.lower().startswith("bearer ") else None)
