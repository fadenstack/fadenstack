"""Fixtures for the F3 driver conformance suite.

Registers ``SeamTestDriver`` and ``SeamTestBareDriver`` only for the duration of a test via
``monkeypatch.setitem(registry._drivers, ...)``.
"""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI

from faden_backend.db.models.users import User, current_active_user
from faden_backend.services.inference.registry import registry
from tests.seam_test_driver.driver import SeamTestBareDriver, SeamTestDriver


@pytest.fixture()
def register_seam_test_drivers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Register the test-only drivers on the process registry for the current test."""
    monkeypatch.setitem(registry._drivers, SeamTestDriver.key, SeamTestDriver)  # noqa: SLF001
    monkeypatch.setitem(registry._drivers, SeamTestBareDriver.key, SeamTestBareDriver)  # noqa: SLF001


@pytest.fixture()
def seam_authed_app(fastapi_app: FastAPI) -> FastAPI:
    user = MagicMock(spec=User)
    user.id = uuid.uuid4()
    user.is_active = True
    user.is_superuser = True
    user.is_verified = True
    fastapi_app.dependency_overrides[current_active_user] = lambda: user
    return fastapi_app
