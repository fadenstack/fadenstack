"""The PII settings while the gateway starts before the backend has stored them.

The gateway reads the stored settings when it starts. On a new install the backend stores the
default PII policy when it starts, which can be a moment after the gateway. While the PII module
is on and no stored default was read, or the start could not read the stored settings at all, a
request with no PII policy of its own goes to local routes only and is refused when it has none.
The gateway reads the settings again until it knows them (ASVS 5.0 V16.5.3: fail securely).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx
import jwt
import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import (
    LLMModelAlias,
    LLMPoolMembership,
    LLMProviderInstance,
    PrivacyMode,
    ProviderHealthStatus,
    ProviderType,
    TenantLLMPolicy,
)
from faden_gateway.services.gateway import settings_loader
from faden_gateway.services.gateway.llm_adapter import CompletionResult, LLMAdapter
from faden_gateway.services.gateway.observability import GatewayTraceContext
from faden_gateway.services.gateway.pii_client import PIIClient, SanitizeResult
from faden_gateway.services.registry import service_registry
from faden_gateway.settings import settings

TEST_JWT_SECRET = "test-secret-32-bytes-minimum-value"
ALIAS = "qwen3-32b"
POLICY_KEY = "faden_gateway.pii_default_policy"

#: What the backend stores on every install (backend/services/pii_default_policy.py).
SEEDED_DEFAULT: dict[str, Any] = {
    "telemetry": {"enabled": False, "mode": "sanitized", "store_raw": False},
    "egress": {"enabled_for_cloud": True, "enabled_for_local": False, "mode": "redact", "fail_action": "block"},
    "presidio": {"language": "en", "threshold": 0.35, "threshold_mode": "profile", "entities": []},
}


class _BackendDB:
    """The backend's ``system_setting_value`` rows, as the settings loader reads them."""

    def __init__(self) -> None:
        self.rows: dict[str, Any] = {}
        #: Connections refused before the next one succeeds.
        self.refusals = 0
        #: Queries that fail (no table yet) before the next one succeeds.
        self.query_errors = 0
        self.hang = False
        self.close_fails = False
        self.reads = 0
        self.terminated = 0

    async def connect(self, **_: Any) -> _Connection:
        if self.refusals:
            self.refusals -= 1
            raise OSError("connection refused")
        return _Connection(self)


class _Connection:
    def __init__(self, db: _BackendDB) -> None:
        self.db = db

    async def fetch(self, query: str, keys: list[str]) -> list[dict[str, Any]]:
        if self.db.hang:
            await asyncio.sleep(3600)
        if self.db.query_errors:
            self.db.query_errors -= 1
            raise RuntimeError('relation "system_setting_value" does not exist')
        self.db.reads += 1
        return [{"key": k, "value_json": v} for k, v in self.db.rows.items() if k in keys]

    async def close(self) -> None:
        if self.db.close_fails:
            raise ConnectionResetError("closed by the server")

    def terminate(self) -> None:
        self.db.terminated += 1


class _FakePII:
    """Stands in for the PII service: 'Alice' is a person."""

    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []

    async def sanitize(self, *, payload: dict[str, Any], **_: Any) -> SanitizeResult:
        self.seen.append(payload)
        text = json.dumps(payload)
        return SanitizeResult(
            sanitized_payload=json.loads(text.replace("Alice", "<PERSON>")), pii_detected="Alice" in text,
        )


class _Observability:
    def start_request_trace(self, **_: object) -> GatewayTraceContext:
        return GatewayTraceContext(
            trace_id="t", observation=None, endpoint="/v1/chat/completions",
            privacy_mode=PrivacyMode.METADATA_ONLY,
        )

    def record_success(self, *_: object, **__: object) -> None: ...
    def record_failure(self, *_: object, **__: object) -> None: ...
    def finalize_stream(self, *_: object, **__: object) -> None: ...


def _token() -> str:
    return jwt.encode({"sub": "user-1", "tenant_id": "tenant-a"}, TEST_JWT_SECRET, algorithm="HS256")


async def _seed(
    session: AsyncSession, *providers: ProviderType, pii: dict[str, Any] | None = None,
) -> None:
    """One model alias served by *providers* (a cloud one by default), each at ``http://<type>.local``."""
    now = datetime.now(timezone.utc)
    providers = providers or (ProviderType.REMOTE_OPENAI,)
    rows: list[Any] = [LLMModelAlias(alias=ALIAS, description="", enabled=True, created_at=now, updated_at=now)]
    for provider in providers:
        instance_id = uuid.uuid4()
        rows += [
            LLMProviderInstance(
                id=instance_id, type=provider, base_url=f"http://{provider.value}.local", enabled=True,
                weight=1.0, max_concurrency=4, health_status=ProviderHealthStatus.HEALTHY,
                created_at=now, updated_at=now,
            ),
            LLMPoolMembership(model_alias=ALIAS, provider_instance_id=instance_id, enabled=True),
        ]
    rows.append(TenantLLMPolicy(
        tenant_id="tenant-a", privacy_mode=PrivacyMode.METADATA_ONLY,
        allowed_model_aliases=[ALIAS], allowed_provider_types=[p.value for p in providers],
        rpm_limit=100, tpm_limit=1_000_000, pii_config=pii, created_at=now, updated_at=now,
    ))
    session.add_all(rows)
    await session.commit()


def _model_answers(monkeypatch: pytest.MonkeyPatch, sent: list[dict[str, Any]]) -> None:
    async def completion(self: LLMAdapter, **kwargs: Any) -> Any:
        sent.append({**kwargs["payload"], "_to": kwargs["base_url"]})
        return CompletionResult(status_code=200, payload={
            "id": "c", "object": "chat.completion", "model": ALIAS,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })

    monkeypatch.setattr(LLMAdapter, "completion", completion)


async def _chat(client: AsyncClient) -> httpx.Response:
    return await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}"}, json={
        "model": ALIAS, "messages": [{"role": "user", "content": "I am Alice Meyer"}],
    })


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> Any:
    """An empty backend database: the backend has not stored its default yet."""
    db = _BackendDB()
    monkeypatch.setattr(settings_loader.asyncpg, "connect", db.connect)
    monkeypatch.setattr(settings, "backend_db_base", "faden_backend", raising=False)
    monkeypatch.setattr(settings, "pii_default_policy", None, raising=False)
    settings_loader._reset()  # noqa: SLF001
    yield db
    settings_loader._reset()  # noqa: SLF001


@pytest.fixture
def pii_on(monkeypatch: pytest.MonkeyPatch) -> Any:
    fake = _FakePII()
    service_registry.configure("pii", enabled=True, url="http://pii.local")
    # A bound method: PIIClient's instances call it as it is, without binding it again.
    monkeypatch.setattr(PIIClient, "sanitize", fake.sanitize)
    yield fake
    service_registry.configure("pii", enabled=False, url=None)


# ── A cloud route while no default policy is loaded ───────────────


@pytest.mark.anyio
async def test_a_cloud_chat_is_refused_while_the_gateway_has_no_default_policy(
    *, backend: _BackendDB, pii_on: _FakePII,
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await settings_loader.load_system_settings_from_backend_db()
    assert settings.pii_default_policy is None, "the gateway started first"
    await _seed(db_session)
    fastapi_app.state.gateway_observability = _Observability()
    sent: list[dict[str, Any]] = []
    _model_answers(monkeypatch, sent)

    r = await _chat(client)

    assert r.status_code == 503, r.text
    error = r.json()["error"]
    assert error["code"] == "pii_settings_unavailable"
    assert "nothing was sent" in error["message"]
    assert r.headers.get("Retry-After")
    assert sent == [], "nothing reached the cloud model"


@pytest.mark.anyio
async def test_started_before_the_backend_the_gateway_refuses_then_masks_once_the_default_is_stored(
    *, backend: _BackendDB, pii_on: _FakePII,
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The order forced: the gateway starts on an empty backend database, then the backend stores its default."""
    assert await settings_loader.load_system_settings_at_start(wait_s=1) == 0
    follow = asyncio.create_task(settings_loader.follow_pii_settings(first_s=0.01, max_s=0.02))
    await _seed(db_session)
    fastapi_app.state.gateway_observability = _Observability()
    sent: list[dict[str, Any]] = []
    _model_answers(monkeypatch, sent)
    try:
        refused = await _chat(client)
        assert refused.status_code == 503 and refused.json()["error"]["code"] == "pii_settings_unavailable"
        assert sent == [] and pii_on.seen == []

        backend.rows[POLICY_KEY] = {"value": SEEDED_DEFAULT}  # the backend's start stores it
        await asyncio.wait_for(follow, timeout=5)
        assert settings.pii_default_policy == SEEDED_DEFAULT

        masked = await _chat(client)
        assert masked.status_code == 200, masked.text
        assert len(pii_on.seen) == 1, "the payload was scanned"
        assert "Alice" not in json.dumps(sent) and "<PERSON>" in json.dumps(sent)
    finally:
        follow.cancel()


@pytest.mark.anyio
async def test_a_streamed_cloud_chat_is_refused_too(
    *, backend: _BackendDB, pii_on: _FakePII,
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session)
    fastapi_app.state.gateway_observability = _Observability()
    sent: list[dict[str, Any]] = []
    _model_answers(monkeypatch, sent)

    r = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}"}, json={
        "model": ALIAS, "stream": True, "messages": [{"role": "user", "content": "I am Alice Meyer"}],
    })

    assert r.status_code == 503, r.text
    assert r.json()["error"]["code"] == "pii_settings_unavailable"
    assert sent == []


# ── What is not affected ──────────────────────────────────────────


@pytest.mark.anyio
async def test_a_local_route_goes_on_as_before_while_no_default_policy_is_loaded(
    *, backend: _BackendDB, pii_on: _FakePII,
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, ProviderType.VLLM)
    fastapi_app.state.gateway_observability = _Observability()
    sent: list[dict[str, Any]] = []
    _model_answers(monkeypatch, sent)

    r = await _chat(client)

    assert r.status_code == 200, r.text
    assert len(sent) == 1 and pii_on.seen == []


@pytest.mark.anyio
async def test_a_policy_saved_for_the_tenant_applies_while_no_default_is_loaded(
    *, backend: _BackendDB, pii_on: _FakePII,
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, pii=SEEDED_DEFAULT)
    fastapi_app.state.gateway_observability = _Observability()
    sent: list[dict[str, Any]] = []
    _model_answers(monkeypatch, sent)

    r = await _chat(client)

    assert r.status_code == 200, r.text
    assert len(pii_on.seen) == 1 and "Alice" not in json.dumps(sent)


@pytest.mark.anyio
async def test_with_the_pii_module_off_a_cloud_chat_goes_on_as_before(
    *, backend: _BackendDB,
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    service_registry.configure("pii", enabled=False, url=None)
    await _seed(db_session)
    fastapi_app.state.gateway_observability = _Observability()
    sent: list[dict[str, Any]] = []
    _model_answers(monkeypatch, sent)

    r = await _chat(client)

    assert r.status_code == 200, r.text
    assert len(sent) == 1


# ── Reading the settings ──────────────────────────────────────────


@pytest.mark.anyio
async def test_a_failed_read_at_start_is_tried_again(backend: _BackendDB) -> None:
    backend.rows[POLICY_KEY] = {"value": SEEDED_DEFAULT}
    backend.refusals = 2

    applied = await settings_loader.load_system_settings_at_start(wait_s=5, first_s=0.01)

    assert applied == 1
    assert settings.pii_default_policy == SEEDED_DEFAULT
    assert backend.refusals == 0


@pytest.mark.anyio
async def test_the_start_goes_on_after_its_wait_when_the_backend_database_stays_unreadable(
    backend: _BackendDB,
) -> None:
    backend.rows[POLICY_KEY] = {"value": SEEDED_DEFAULT}
    backend.refusals = 10**6

    applied = await asyncio.wait_for(
        settings_loader.load_system_settings_at_start(wait_s=0.05, first_s=0.01), timeout=5,
    )

    assert applied == 0
    assert settings.pii_default_policy is None


@pytest.mark.anyio
async def test_the_default_policy_is_read_again_after_a_failed_read(backend: _BackendDB, pii_on: _FakePII) -> None:
    backend.rows[POLICY_KEY] = {"value": SEEDED_DEFAULT}
    backend.refusals = 1

    await asyncio.wait_for(settings_loader.follow_pii_settings(first_s=0.01, max_s=0.02), timeout=5)

    assert settings.pii_default_policy == SEEDED_DEFAULT
    assert backend.reads == 1, "one read failed, the next found it"


@pytest.mark.anyio
async def test_the_default_policy_is_read_again_until_it_is_stored(backend: _BackendDB, pii_on: _FakePII) -> None:
    follow = asyncio.create_task(settings_loader.follow_pii_settings(first_s=0.01, max_s=0.02))
    try:
        while backend.reads < 3:
            await asyncio.sleep(0.01)
        assert not follow.done(), "nothing stored yet: it keeps reading"
        backend.rows[POLICY_KEY] = {"value": SEEDED_DEFAULT}
        await asyncio.wait_for(follow, timeout=5)
    finally:
        follow.cancel()
    assert settings.pii_default_policy == SEEDED_DEFAULT


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("module_on", "loaded", "pending"),
    [(True, False, True), (True, True, False), (False, False, False)],
    ids=["module-on-none-read", "module-on-read", "module-off"],
)
async def test_only_a_worker_that_does_not_know_its_pii_settings_reads_them_again(
    *, module_on: bool, loaded: bool, pending: bool, backend: _BackendDB, monkeypatch: pytest.MonkeyPatch,
) -> None:
    service_registry.configure("pii", enabled=module_on, url="http://pii.local" if module_on else None)
    if loaded:
        backend.rows[POLICY_KEY] = {"value": SEEDED_DEFAULT}
        await settings_loader.load_system_settings_from_backend_db()
    reads = backend.reads
    try:
        assert settings_loader.pii_settings_pending() is pending
        if not pending:
            await asyncio.wait_for(settings_loader.follow_pii_settings(), timeout=1)
            assert backend.reads == reads, "a worker that knows them reads nothing"
    finally:
        service_registry.configure("pii", enabled=False, url=None)


@pytest.mark.anyio
async def test_a_stored_empty_default_is_an_administrators_no_default(
    *, backend: _BackendDB, pii_on: _FakePII,
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A default stored as ``{}`` was read: the gateway does not wait for another one, and applies none."""
    backend.rows[POLICY_KEY] = {"value": {}}
    await settings_loader.load_system_settings_at_start(wait_s=1)
    assert settings_loader.pii_settings_pending() is False
    await _seed(db_session)
    fastapi_app.state.gateway_observability = _Observability()
    sent: list[dict[str, Any]] = []
    _model_answers(monkeypatch, sent)

    r = await _chat(client)

    assert r.status_code == 200, r.text
    assert len(sent) == 1 and pii_on.seen == []


@pytest.mark.anyio
async def test_a_mixed_pool_goes_to_its_local_route_while_the_settings_are_not_known(
    *, backend: _BackendDB, pii_on: _FakePII,
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, ProviderType.REMOTE_OPENAI, ProviderType.VLLM)
    fastapi_app.state.gateway_observability = _Observability()
    sent: list[dict[str, Any]] = []
    _model_answers(monkeypatch, sent)

    for _ in range(4):
        r = await _chat(client)
        assert r.status_code == 200, r.text

    assert {m["_to"] for m in sent} == {"http://vllm.local"}, "never the cloud route"


@pytest.mark.anyio
async def test_a_start_that_could_not_read_the_settings_holds_cloud_requests_until_it_has(
    *, backend: _BackendDB,
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The PII module is off in the environment and on in the console: the stored switch decides, read late."""
    fake = _FakePII()
    monkeypatch.setattr(PIIClient, "sanitize", fake.sanitize)
    service_registry.configure("pii", enabled=False, url=None)
    backend.refusals = 10**6
    await settings_loader.load_system_settings_at_start(wait_s=0.05, first_s=0.01)
    follow = asyncio.create_task(settings_loader.follow_pii_settings(first_s=0.01, max_s=0.02))
    await _seed(db_session)
    fastapi_app.state.gateway_observability = _Observability()
    sent: list[dict[str, Any]] = []
    _model_answers(monkeypatch, sent)
    try:
        refused = await _chat(client)
        assert refused.status_code == 503 and refused.json()["error"]["code"] == "pii_settings_unavailable"
        assert sent == []

        backend.rows.update({
            "faden_gateway.pii_enabled": {"value": True},
            "faden_gateway.pii_service_url": {"value": "http://pii.local"},
            POLICY_KEY: {"value": SEEDED_DEFAULT},
        })
        backend.refusals = 0
        await asyncio.wait_for(follow, timeout=5)
        assert service_registry.get_url("pii") == "http://pii.local", "the stored switch applies"

        masked = await _chat(client)
        assert masked.status_code == 200, masked.text
        assert len(fake.seen) == 1 and "Alice" not in json.dumps(sent)
    finally:
        follow.cancel()
        service_registry.configure("pii", enabled=False, url=None)


@pytest.mark.anyio
async def test_a_failed_query_at_start_is_tried_again(backend: _BackendDB) -> None:
    """A new install: the backend's tables may not be made yet when the gateway starts."""
    backend.rows[POLICY_KEY] = {"value": SEEDED_DEFAULT}
    backend.query_errors = 2

    assert await settings_loader.load_system_settings_at_start(wait_s=5, first_s=0.01) == 1
    assert settings.pii_default_policy == SEEDED_DEFAULT


@pytest.mark.anyio
async def test_a_read_that_hangs_or_cannot_close_does_not_stop_the_reading(
    backend: _BackendDB, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings_loader, "QUERY_TIMEOUT_S", 0.05)
    backend.hang = True
    assert await asyncio.wait_for(settings_loader._read([POLICY_KEY]), timeout=5) is None  # noqa: SLF001

    backend.hang, backend.close_fails = False, True
    backend.rows[POLICY_KEY] = {"value": SEEDED_DEFAULT}
    rows = await settings_loader._read([POLICY_KEY])  # noqa: SLF001
    assert rows is not None and len(rows) == 1
    assert backend.terminated == 1, "the connection that could not be closed was dropped"


@pytest.mark.anyio
async def test_the_reading_goes_on_after_an_error(
    *, backend: _BackendDB, pii_on: _FakePII, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = settings_loader._read_pii_settings  # noqa: SLF001
    calls = 0

    async def once_broken() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ValueError("unexpected")
        await real()

    monkeypatch.setattr(settings_loader, "_read_pii_settings", once_broken)
    backend.rows[POLICY_KEY] = {"value": SEEDED_DEFAULT}

    await asyncio.wait_for(settings_loader.follow_pii_settings(first_s=0.01, max_s=0.02), timeout=5)

    assert calls == 2 and settings.pii_default_policy == SEEDED_DEFAULT


@pytest.mark.anyio
async def test_a_reading_task_that_stops_with_an_error_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    from loguru import logger  # noqa: PLC0415

    async def broken() -> None:
        raise RuntimeError("stopped")

    monkeypatch.setattr(settings_loader, "follow_pii_settings", broken)
    said: list[str] = []
    sink = logger.add(lambda m: said.append(str(m)), level="ERROR")
    try:
        task = settings_loader.start_following()
        with pytest.raises(RuntimeError):
            await task
        await asyncio.sleep(0)
    finally:
        logger.remove(sink)
    assert any("reading the PII settings stopped" in line and "RuntimeError" in line for line in said)


def test_the_gateway_reads_the_settings_again_once_its_modules_are_known() -> None:
    """The start retries a failed read, and starts reading again after the module switches are set."""
    import inspect  # noqa: PLC0415

    from faden_gateway.web.lifespan import lifespan_setup  # noqa: PLC0415

    source = inspect.getsource(lifespan_setup)
    assert "await settings_loader.load_system_settings_at_start()" in source
    assert source.index("_setup_service_registry(app)") < source.index("settings_loader.start_following()")
    assert "pii_settings_task.cancel()" in source
