"""How long a request waits for a database connection while all are in use (ASVS 5.0 V15.2.2)."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from faden_gateway.settings import Settings, settings
from faden_gateway.web import lifespan


def test_a_request_waits_ten_seconds_for_a_connection_by_default() -> None:
    assert Settings.model_fields["db_pool_timeout"].default == 10.0


@pytest.mark.parametrize("value", [0, -1])
def test_the_wait_cannot_be_switched_off(value: float) -> None:
    with pytest.raises(ValidationError):
        Settings(db_pool_timeout=value)


@pytest.mark.anyio
async def test_the_gateway_engine_waits_as_long_as_set(monkeypatch: pytest.MonkeyPatch) -> None:
    # The engine as the gateway starts it, for Postgres. Nothing connects until a request asks for one.
    monkeypatch.setattr(settings, "db_url_override", "postgresql+asyncpg://faden@127.0.0.1:5432/faden_gateway")
    monkeypatch.setattr(settings, "db_pool_timeout", 7.5)
    app = FastAPI()
    lifespan._setup_db(app)  # noqa: SLF001
    engine = app.state.db_engine
    try:
        assert engine.pool.timeout() == 7.5
    finally:
        await engine.dispose()
