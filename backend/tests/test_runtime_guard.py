"""A container runtime's settings: what only a superuser may set, and what nobody may (ASVS 5.0 V8.2.1, V8.3.1).

The permission to create and change runtimes (``llm.runtimes``) is not the
administrator right. These tests read the settings as vLLM 0.31 reads its
command line, and use a person who holds the ``admin`` role without being a
superuser for the API.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.llm_dao import ModelDAO, ProviderDAO
from faden_backend.db.dao.rbac_dao import RbacDAO
from faden_backend.db.models.llm import (
    LLMRuntime,
    ModelSource,
    ModelStatus,
    ProviderTarget,
    ProviderType,
    RuntimeStatus,
)
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services.llm import runtime_guard as guard
from faden_backend.services.llm.gateway_sync import GatewaySyncService
from faden_backend.services.llm.service import LLMService
from faden_backend.settings import settings
from faden_backend.web.api.llm.dependencies import get_llm_service

API = "/api/llm/runtimes"
OTHER_IMAGE = "registry.example/vllm:custom"


# ── reading the command line as vLLM does ────────────────────────────


@pytest.mark.parametrize(
    "argv",
    [
        ["--trust-remote"],  # shortened
        ["--trust-remote-code", "false"],  # a switch takes no value: vLLM reads it as on
        ["--trust_remote_code"],  # underscores read as dashes
        ["--worker-c", "pkg.Worker"],  # shortened worker_cls
        ["--worker", "pkg.Worker"],  # the start of more than one guarded flag
        ["--hf-overrides.auto_map.AutoModel", "pkg.Model"],  # a dotted key
        ["--compilation-config", '{"pass_config": {"custom_cls": "pkg.Pass"}}'],  # JSON
        ["--download-dir", "/etc"],  # a path outside the model store
        ["-x", "1"],  # an unknown short option
        ["--"],
        ["@/tmp/more-args"],
        ["--middleware", "pkg.app"],  # the API server's own flags
        ["--tool-ser", "demo"],
        ["--uds", "/var/run/s.sock"],
        ["--trust-request-chat-template"],
        ["--lora-modules", "a=/etc/lora"],  # a path behind a name
        ["--lora-modules", "a=org/x", "/etc/lora"],  # a second value
        ["/etc"],  # a word that is no flag's value: read as the model
        ["--log-config-file", "/models/hub/r/logging.json"],  # a logging config runs what it names
        ["--logging-config.pylogging_config_file", "/models/hub/r/logging.json"],
        ["--log", "x"],  # the start of more than one guarded flag
        ["--log-level", "DEBUG"],  # prompts in the log
        ["--log-l", "debug"],
        ["-cc.cache_dir=/models/hub/r/cache"],  # an unpickled compile cache
        ["--enable-log-requests"],
        ["--enable-trace-replay"],
        ["--spec-model", "/etc/draft"],
        ["--master-addr", "10.0.0.9"],
        ["-dpa", "10.0.0.9"],
        ["--enable-log-outputs"],
        ["--uvicorn-log-level", "trace"],
        ["--no-disable-log-requests"],
        # Off the list of tuning settings, and shortened forms of tuning flags.
        ["--max-logprobs", "100"],
        ["--revision", "refs/pr/1"],
        ["-dpp", "29550"],
        ["--max-model", "4096"],
        ["--attention-backend", "pkg.module.Backend"],
    ],
)
def test_a_flag_only_a_superuser_may_set_is_found_in_every_spelling(argv: list[str]) -> None:
    assert guard.guarded({"extra_args": argv}).get("settings"), argv


def test_ordinary_flags_and_short_aliases_pass() -> None:
    argv = [
        "--max-model-len", "4096", "-tp", "2", "-O3", "--quantization", "awq", "-q", "fp8",
        "--reasoning-parser", "qwen3", "--no-trust-remote-code", "--download-dir", "/models/hub",
        "--seed", "-1", "--enable-prefix-caching", "--no-trust-request-chat-template",
    ]
    assert guard.guarded({"extra_args": argv}) == {}
    assert guard.guarded({"engine_args": {"max-model-len": 4096, "trust-remote-code": False, "seed": -1}}) == {}
    assert guard.refused({"engine_args": {"seed": -1}}, {"swap_space": "-1"}) == []


@pytest.mark.parametrize("value", ["false", "False", 0, None, "off"])
def test_the_switch_is_on_for_any_value_but_false(value: Any) -> None:
    # Written as ``--trust-remote-code <value>``: the flag is there, so it is on.
    assert guard.guarded({"engine_args": {"trust-remote-code": value}})["settings"]
    assert guard.guarded({"engine_args": {"no-trust-remote-code": True}}) == {}
    assert guard.guarded({"engine_args": {"enable-log-requests": value}})["settings"]
    assert guard.guarded({"engine_args": {"log-level": "INFO", "enable-log-requests": False}}) == {}


def test_engine_args_are_read_the_same_way() -> None:
    part = guard.guarded({"engine_args": {"trust-remote": True, "worker_cls": "pkg.Worker", "max-num-seqs": 8}})
    assert [item["words"] for item in part["settings"]] == [["trust-remote"], ["worker_cls"]]


# ── what nobody may set ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "config",
    [
        {"extra_args": ["--config", "/srv/flags.yaml"]},
        {"extra_args": ["--config=/srv/flags.yaml"]},
        {"extra_args": ["--conf", "/srv/flags.yaml"]},
        {"engine_args": {"config": "/srv/flags.yaml"}},
        {"extra_args": ["--prefix-caching-hash", "xxhash"]},
    ],
)
def test_a_flags_file_and_a_weak_cache_hash_are_refused_for_everyone(config: dict[str, Any]) -> None:
    assert guard.refused(config)
    with pytest.raises(ValueError, match="Refused engine setting"):
        guard.approve(config, None, previous=None, superuser=True, by="su")
    machine = guard.for_machine(config)
    assert not machine.get("extra_args") and not machine.get("engine_args")


@pytest.mark.parametrize(
    ("provider_config", "generic_config"),
    [
        ({"engine_args": {"enable-prefix-caching": "--trust-remote-code"}}, None),
        ({"engine_args": {"served-model-name": "--config"}, "extra_args": ["/srv/flags.yaml"]}, None),
        ({"engine_args": {"served-model-name": "@/srv/args"}}, None),
        ({"tool_call_parser": "--config"}, None),
        ({}, {"dtype": "--config"}),
        ({}, {"model": " --trust-remote-code"}),
        (None, {"swap_space": ["1", "--config"]}),
    ],
)
def test_a_value_the_command_line_would_read_as_a_flag_is_refused_for_everyone(
    provider_config: dict[str, Any] | None, generic_config: dict[str, Any] | None,
) -> None:
    assert guard.refused(provider_config, generic_config)
    with pytest.raises(ValueError, match="would be read as a flag"):
        guard.approve(provider_config, generic_config, previous=None, superuser=True, by="su")
    with pytest.raises(guard.RuntimeStartRefused, match="nobody may use"):
        guard.check_start(provider_config, generic_config)


def test_the_machine_gets_neither_the_stamp_nor_what_nobody_may_set() -> None:
    config = {
        guard.APPROVAL: {"digest": "x", "by": "su", "at": "now"},
        "engine_args": {"prefix-caching-hash-algo": "xxhash_cbor", "max-num-seqs": 8, "dtype": "--config"},
        "extra_args": ["--config", "/srv/f.yaml", "--seed", "1", "--prefix-caching-hash-algo=xxhash"],
    }
    assert guard.for_machine(config) == {"engine_args": {"max-num-seqs": 8}, "extra_args": ["--seed", "1"]}


# ── images, commands and models ──────────────────────────────────────


def test_only_the_configured_images_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    for image in (settings.default_vllm_image, settings.default_vllm_legacy_image, "ollama/ollama:latest"):
        assert guard.guarded({"image": image}) == {}
    assert guard.guarded({"image": OTHER_IMAGE}) == {"image": OTHER_IMAGE}
    monkeypatch.setattr(settings, "vllm_image_presets", json.dumps([{"label": "ours", "image": OTHER_IMAGE}]))
    assert guard.guarded({"image": OTHER_IMAGE}) == {}


def test_a_command_and_a_model_path_outside_the_store_are_for_a_superuser() -> None:
    assert "command" in guard.guarded({"command": ["sh", "-c", "id"]})
    assert "command" in guard.guarded({"command": "vllm serve x"})
    assert guard.guarded({}, {"model": "/etc/secret"}) == {"model": ["/etc/secret"]}
    assert guard.guarded({"model": "Qwen/Qwen3-8B"}, {"model": "/models/hub/qwen"}) == {}


# ── the stamp of a superuser's save ──────────────────────────────────


def test_a_superuser_save_stamps_it_and_the_start_accepts_it() -> None:
    saved = guard.approve({"image": OTHER_IMAGE}, None, previous=None, superuser=True, by="su-id")
    assert saved[guard.APPROVAL]["by"] == "su-id"
    guard.check_start(saved)


def test_anyone_else_is_refused_and_told_what() -> None:
    with pytest.raises(guard.RuntimeSettingsRefused, match="configured runtime images"):
        guard.approve({"image": OTHER_IMAGE}, None, previous=None, superuser=False, by="op")


def test_anyone_else_may_change_the_rest_and_the_stamp_stays() -> None:
    saved = guard.approve(
        {"image": OTHER_IMAGE, "extra_args": ["--trust-remote-code"]}, None, previous=None, superuser=True, by="su",
    )
    # The console sends the settings back with the stamp; the server keeps the one it wrote.
    again = guard.approve(
        {"extra_args": ["--trust-remote-code", "--seed", "1"], "image": OTHER_IMAGE, guard.APPROVAL: {"digest": "?"}},
        None, previous=saved, superuser=False, by="op",
    )
    assert again[guard.APPROVAL] == saved[guard.APPROVAL]
    guard.check_start(again)


def test_anyone_else_adding_to_it_is_refused_for_the_addition() -> None:
    saved = guard.approve({"image": OTHER_IMAGE}, None, previous=None, superuser=True, by="su")
    with pytest.raises(guard.RuntimeSettingsRefused) as refused:
        guard.approve(
            {"image": OTHER_IMAGE, "extra_args": ["--worker-cls", "pkg.W"]}, None,
            previous=saved, superuser=False, by="op",
        )
    assert refused.value.reasons == ["extra_args: worker_cls imports and runs a named Python class as the engine's worker"]


def test_a_stamp_the_request_brings_counts_for_nothing() -> None:
    part = guard.guarded({"image": OTHER_IMAGE})
    forged = {"image": OTHER_IMAGE, guard.APPROVAL: {"digest": guard.digest(part), "by": "su", "at": "now"}}
    with pytest.raises(guard.RuntimeSettingsRefused):
        guard.approve(forged, None, previous={}, superuser=False, by="op")


def test_settings_saved_before_the_rule_do_not_start_until_a_superuser_saves_them() -> None:
    legacy = {"image": OTHER_IMAGE}
    with pytest.raises(guard.RuntimeStartRefused, match="must save the runtime again"):
        guard.check_start(legacy)
    with pytest.raises(guard.RuntimeStartRefused):
        guard.approve(dict(legacy), None, previous=legacy, superuser=False, by="op")
    guard.check_start(guard.approve(dict(legacy), None, previous=legacy, superuser=True, by="su"))


def test_the_stamp_covers_what_is_set_in_any_order() -> None:
    one = guard.guarded({"engine_args": {"worker-cls": "a.B", "trust-remote-code": True}, "image": OTHER_IMAGE})
    two = guard.guarded({"image": OTHER_IMAGE, "engine_args": {"trust-remote-code": True, "worker-cls": "a.B"}})
    assert guard.digest(one) == guard.digest(two)
    assert guard.digest(one) != guard.digest(guard.guarded({"image": OTHER_IMAGE}))


# ── through the API, with the admin role and without the administrator right ──


class _FakeDocker:
    """Docker as far as a runtime's start needs it."""

    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.started: list[str] = []

    async def create_container(self, **kwargs: Any) -> dict[str, Any]:
        self.created.append(kwargs)
        return {"Id": "c-new", "NetworkSettings": {"Ports": {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18000"}]}}}

    async def inspect_container(self, ref: str) -> dict[str, Any]:
        return {"HostConfig": {"PortBindings": {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18000"}]}}}

    async def start(self, ref: str) -> None:
        self.started.append(ref)

    async def restart(self, ref: str) -> None:
        self.started.append(ref)

    async def stop(self, ref: str) -> None:
        return None

    async def delete(self, ref: str, force: bool = False) -> None:
        return None


@pytest.fixture
def docker(fastapi_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> _FakeDocker:
    from faden_backend.services.llm.adapters import vllm as vllm_adapter

    monkeypatch.setattr(vllm_adapter, "detect_gpus", lambda: SimpleNamespace(
        primary_vendor=vllm_adapter.GpuVendor.UNKNOWN, primary_compute_api=None, has_gpu=False,
    ))
    fake = _FakeDocker()
    service = LLMService(fake, gateway_sync=GatewaySyncService(None))  # type: ignore[arg-type]
    fastapi_app.dependency_overrides[get_llm_service] = lambda: service
    return fake


async def _person(dbsession: AsyncSession, *, superuser: bool) -> User:
    user = User(
        id=uuid.uuid4(), email=f"p-{uuid.uuid4().hex}@test.local", hashed_password="x",
        is_active=True, is_verified=True, is_superuser=superuser,
    )
    dbsession.add(user)
    await dbsession.flush()
    if not superuser:
        rbac = RbacDAO(dbsession)
        await rbac.seed_defaults()
        await rbac.assign_role(user.id, (await rbac.get_role_by_name("admin")).id)
    return user


def _as(fastapi_app: FastAPI, user: User) -> None:
    fastapi_app.dependency_overrides[current_active_user] = lambda: user


async def _provider_and_model(dbsession: AsyncSession) -> tuple[uuid.UUID, uuid.UUID]:
    provider = await ProviderDAO(session=dbsession).create(
        name=f"vllm-{uuid.uuid4().hex[:6]}", type_=ProviderType.VLLM, target=ProviderTarget.LOCAL_DOCKER,
        endpoint_url="http://vllm:8000/v1", capabilities={}, extra_params={},
    )
    model = await ModelDAO(session=dbsession).create(
        display_name="m", source=ModelSource.HUGGINGFACE, hf_repo_id="org/model", hf_revision="main",
        license_ack_required=False, tags=[], status=ModelStatus.AVAILABLE,
    )
    return provider.id, model.id


async def _runtime(dbsession: AsyncSession, provider_config: dict[str, Any]) -> LLMRuntime:
    provider_id, model_id = await _provider_and_model(dbsession)
    runtime = LLMRuntime(
        id=uuid.uuid4(), name=f"rt-{uuid.uuid4().hex[:6]}", provider_id=provider_id, model_id=model_id,
        status=RuntimeStatus.STOPPED, desired_state="stopped", execution_target="local", openai_compat=True,
        container_ref="c-old", provider_config=provider_config, generic_config={},
    )
    dbsession.add(runtime)
    await dbsession.flush()
    return runtime


@pytest.mark.parametrize(
    "provider_config",
    [
        {"image": OTHER_IMAGE},
        {"command": ["sh", "-c", "id"]},
        {"extra_args": ["--trust-remote"]},
        {"engine_args": {"worker-cls": "pkg.Worker"}},
        {"extra_args": ["-x", "1"]},
        {"extra_args": ["--middleware", "pkg.app"]},
    ],
)
async def test_the_admin_role_without_the_right_may_not_create_it(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession, docker: _FakeDocker,
    provider_config: dict[str, Any],
) -> None:
    _as(fastapi_app, await _person(dbsession, superuser=False))
    provider_id, model_id = await _provider_and_model(dbsession)
    response = await client.post(f"{API}/", json={
        "name": "rt", "provider_id": str(provider_id), "model_id": str(model_id), "provider_config": provider_config,
    })
    assert response.status_code == 403, response.text
    assert "superuser" in response.json()["detail"]
    assert docker.created == []


async def test_nobody_may_save_a_flags_file(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession, docker: _FakeDocker,
) -> None:
    _as(fastapi_app, await _person(dbsession, superuser=True))
    provider_id, model_id = await _provider_and_model(dbsession)
    response = await client.post(f"{API}/", json={
        "name": "rt", "provider_id": str(provider_id), "model_id": str(model_id),
        "provider_config": {"extra_args": ["--config", "/srv/flags.yaml"]},
    })
    assert response.status_code == 400, response.text
    assert "--config" in response.json()["detail"]
    for body in (
        {"provider_config": {"engine_args": {"served-model-name": "--config"}, "extra_args": ["/srv/f.yaml"]}},
        {"generic_config": {"dtype": "--config"}},
    ):
        response = await client.post(f"{API}/", json={
            "name": "rt", "provider_id": str(provider_id), "model_id": str(model_id), **body,
        })
        assert response.status_code == 400, response.text
        assert "would be read as a flag" in response.json()["detail"]
    assert docker.created == []


async def test_a_runtime_saved_before_the_rule_starts_only_after_a_superuser_saves_it(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession, docker: _FakeDocker,
) -> None:
    runtime = await _runtime(dbsession, {"image": OTHER_IMAGE})
    operator = await _person(dbsession, superuser=False)
    superuser = await _person(dbsession, superuser=True)

    _as(fastapi_app, operator)
    for action in ("start", "restart"):
        response = await client.post(f"{API}/{runtime.id}/{action}")
        assert response.status_code == 409, response.text
        assert "must save the runtime again" in response.json()["detail"]
    response = await client.patch(f"{API}/{runtime.id}", json={"provider_config": {"image": OTHER_IMAGE}})
    assert response.status_code == 409, response.text
    assert docker.started == [] and docker.created == []

    _as(fastapi_app, superuser)
    response = await client.patch(f"{API}/{runtime.id}", json={"provider_config": {"image": OTHER_IMAGE}})
    assert response.status_code == 200, response.text
    stamp = response.json()["provider_config"][guard.APPROVAL]
    assert stamp["by"] == str(superuser.id)
    assert docker.created[-1]["image"] == OTHER_IMAGE

    # Anyone with the permission may now start it, and change what is not guarded.
    _as(fastapi_app, operator)
    response = await client.post(f"{API}/{runtime.id}/start")
    assert response.status_code == 200, response.text
    response = await client.patch(f"{API}/{runtime.id}", json={
        "provider_config": {"image": OTHER_IMAGE, "extra_args": ["--seed", "1"], guard.APPROVAL: {"digest": "x"}},
    })
    assert response.status_code == 200, response.text
    assert response.json()["provider_config"][guard.APPROVAL] == stamp
    # Adding to it is refused, and the container is not rebuilt.
    built = len(docker.created)
    response = await client.patch(f"{API}/{runtime.id}", json={
        "provider_config": {"image": OTHER_IMAGE, "extra_args": ["--trust-remote-code"]},
    })
    assert response.status_code == 403, response.text
    assert len(docker.created) == built


async def test_a_flags_file_saved_before_the_rule_never_reaches_the_container(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession, docker: _FakeDocker,
) -> None:
    # The existing container was made with it: starting it would run it again.
    runtime = await _runtime(dbsession, {"extra_args": ["--config", "/srv/flags.yaml", "--seed", "1"]})
    _as(fastapi_app, await _person(dbsession, superuser=True))
    response = await client.post(f"{API}/{runtime.id}/start")
    assert response.status_code == 409, response.text
    assert "Remove them and save" in response.json()["detail"]
    response = await client.patch(f"{API}/{runtime.id}", json={
        "provider_config": {"extra_args": ["--config", "/srv/flags.yaml", "--seed", "1"]},
    })
    assert response.status_code == 400, response.text
    response = await client.patch(f"{API}/{runtime.id}", json={
        "provider_config": {"extra_args": ["--seed", "1"], guard.APPROVAL: {"digest": "x"}},
    })
    assert response.status_code == 200, response.text
    assert guard.APPROVAL not in response.json()["provider_config"]
    built = docker.created[-1]
    assert "--config" not in built["cmd"] and built["cmd"][-2:] == ["--seed", "1"]
    assert guard.APPROVAL not in json.dumps(built)
    response = await client.post(f"{API}/{runtime.id}/start")
    assert response.status_code == 200, response.text
