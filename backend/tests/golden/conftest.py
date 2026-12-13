"""Shared golden-file helper and fixtures for G1 (Ray) and G2 (Mac / standalone).

Normalisation rules (applied identically to every recorded value; nothing else is masked):
1. UUIDs (``uuid.UUID`` objects and standard hyphenated UUID substrings in keys or values)
   become ``<id:N>``, numbered from 1 in order of first appearance during canonical sorted-key
   traversal.
2. ISO-8601 timestamps (``YYYY-MM-DDTHH:MM:SS`` with optional fractional seconds and timezone
   designator ``Z`` or ``[+-]HH:MM``) become ``<ts>``.
3. Sealed tokens (any string value under key ``key_sealed``, or any Fernet token starting with
   ``gAAAAA``) become ``<sealed>``.

Recording mode:
- Set ``SEAM_GOLDEN_RECORD=1`` to write a missing golden file and fail the test with
  ``"recorded"``. An existing file is never overwritten.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.node_control_dao import NodeControlDAO
from faden_backend.db.models.node_control import (
    InfraNodeCommand,
    NodeCommandStatus,
    NodeCommandType,
)
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services.nodes.service import NodeControlService
from faden_backend.settings import settings

GOLDEN_DIR = Path(__file__).resolve().parent

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_ISO_TS_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})"
)
_FERNET_RE = re.compile(r"^gAAAAA[A-Za-z0-9_-]{36,}={0,2}$")


def normalise(value: Any) -> Any:
    """Return a JSON-safe copy of *value* with only UUIDs, timestamps and sealed tokens masked."""
    seen: dict[str, str] = {}

    def _uuid_token(raw: str) -> str:
        key = raw.lower()
        tok = seen.get(key)
        if tok is None:
            tok = f"<id:{len(seen) + 1}>"
            seen[key] = tok
        return tok

    def _norm_str(text: str, *, key_name: str | None = None) -> str:
        if key_name == "key_sealed" and text:
            return "<sealed>"
        if _FERNET_RE.match(text):
            return "<sealed>"
        text = _UUID_RE.sub(lambda m: _uuid_token(m.group(0)), text)
        text = _ISO_TS_RE.sub("<ts>", text)
        return text

    def _walk(obj: Any, *, key_name: str | None = None) -> Any:
        if isinstance(obj, uuid.UUID):
            return _uuid_token(str(obj))
        if isinstance(obj, str):
            return _norm_str(obj, key_name=key_name)
        if isinstance(obj, dict):
            # Walk in deterministic sorted key order so <id:N> numbering is stable.
            out: dict[str, Any] = {}
            for k in sorted(obj.keys(), key=str):
                norm_k = _norm_str(str(k)) if isinstance(k, (str, uuid.UUID)) else str(k)
                out[norm_k] = _walk(obj[k], key_name=str(k))
            return out
        if isinstance(obj, list):
            return [_walk(item) for item in obj]
        if isinstance(obj, tuple):
            return [_walk(item) for item in obj]
        return obj

    return _walk(value)


def assert_golden(suite: str, area: str, case: str, actual: Any) -> None:
    """Compare *actual* (normalised) against ``<suite>/<area>__<case>.json``, as rendered text.

    Text, not parsed values: in Python ``0 == False`` and ``1 == 1.0``, in JSON they differ.

    When ``SEAM_GOLDEN_RECORD=1`` and the file does not exist, writes the file and fails the test
    ("recorded"). Never overwrites an existing file.
    """
    normalised = normalise(actual)
    path = GOLDEN_DIR / suite / f"{area}__{case}.json"
    rendered = json.dumps(normalised, indent=2, sort_keys=True) + "\n"
    if not path.exists():
        if os.environ.get("SEAM_GOLDEN_RECORD") == "1":
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(rendered, encoding="utf-8")
            pytest.fail(f"recorded {suite}/{area}__{case}.json")
        pytest.fail(
            f"missing golden file {suite}/{area}__{case}.json "
            "(run with SEAM_GOLDEN_RECORD=1 to record)"
        )
    assert rendered == path.read_text(encoding="utf-8")


class SealingFakeNodeControl:
    """Scriptable node-control double backed by the real ``NodeControlService.issue_command``.

    Stored commands pass through the real sealing path (``services/nodes/service.py``) so
    ``InfraNodeCommand.payload_json`` contains sealed watermark keys, and the test can verify
    ``key_sealed`` / ``payload_secrets.for_machine`` directly against the stored row.
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        result_json: dict[str, Any] | None = None,
        status: str = NodeCommandStatus.SUCCEEDED.value,
        results: dict[str, dict[str, Any] | None] | None = None,
    ) -> None:
        self._session = session
        self._service = NodeControlService(
            dao=NodeControlDAO(session),
            pepper=settings.machine_pepper,
            enrollment_ttl_minutes=settings.node_enrollment_ttl_minutes,
            default_command_timeout_sec=settings.node_command_default_timeout_sec,
        )
        self._result_json = result_json
        self._status = status
        self._results = dict(results or {})
        self.issued: list[InfraNodeCommand] = []

    def _result_for(self, command_type: str) -> dict[str, Any] | None:
        if command_type in self._results:
            return self._results[command_type]
        if command_type == NodeCommandType.ENSURE_RUNTIME_IMAGE.value:
            return {"verified": True}
        return self._result_json

    async def issue_command(self, **kwargs: Any) -> InfraNodeCommand:
        cmd = await self._service.issue_command(**kwargs)
        cmd.status = self._status  # type: ignore[assignment]
        cmd.result_json = (
            self._result_for(kwargs["command_type"])
            if self._status == NodeCommandStatus.SUCCEEDED.value
            else None
        )
        await self._session.flush()
        self.issued.append(cmd)
        return cmd

    async def get_command(self, *, command_id: uuid.UUID) -> InfraNodeCommand | None:
        return await self._service.get_command(command_id=command_id)

    def by_type(self, command_type: str) -> list[InfraNodeCommand]:
        return [c for c in self.issued if c.command_type == command_type]


@pytest.fixture()
def golden_superuser() -> User:
    user = MagicMock(spec=User)
    user.id = uuid.uuid4()
    user.is_active = True
    user.is_superuser = True
    user.is_verified = True
    return user


@pytest.fixture()
def golden_authed_app(fastapi_app: FastAPI, golden_superuser: User) -> FastAPI:
    fastapi_app.dependency_overrides[current_active_user] = lambda: golden_superuser
    return fastapi_app
