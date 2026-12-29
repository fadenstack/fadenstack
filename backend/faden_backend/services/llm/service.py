"""High-level LLM orchestration service.

Coordinates providers, models, runtimes, download jobs, and the Docker
service to implement the full LLM management workflow.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aiodocker.exceptions import DockerError
from huggingface_hub import scan_cache_dir

from faden_backend.services.llm.kinds import runtime_calls_tools, runtime_kind
from faden_backend.db.dao.llm_dao import (
    ArtifactDAO,
    DownloadJobDAO,
    ModelDAO,
    ProviderDAO,
    RuntimeDAO,
)
from faden_backend.db.dao.node_control_dao import NodeControlDAO
from faden_backend.db.models.llm import (
    DownloadJob,
    LLMModel,
    LLMProvider,
    LLMRuntime,
    ModelSource,
    ModelStatus,
    ProviderTarget,
    ProviderType,
    RuntimeStatus,
)
from faden_backend.db.models.node_control import InfraNode, NodeCommandType, NodeHealthStatus
from faden_backend.services.docker.client import DockerService
from faden_backend.services.llm.base import ContainerSpec
from faden_backend.services.llm.gateway_sync import GatewaySyncService, _normalize_base_url
from faden_backend.services.llm.hub_repo import REFUSED as HUB_REPO_REFUSED
from faden_backend.services.llm.hub_repo import is_hub_repo_id
from faden_backend.services.llm import remote_health
from faden_backend.services.llm.monitoring import deprovision_for_runtime
from faden_backend.services.llm.registry import get_adapter
from faden_backend.services.llm import port_bind, runtime_guard, runtime_network, store_mount
from faden_backend.services.llm.provider_keys import seal_provider_key
from faden_backend.services.llm.scanner import scan_model_directory
from faden_backend.services.nodes import NodeControlService
from faden_backend.settings import settings

log = logging.getLogger(__name__)


#: File types that hold model weights, in any of the formats a runtime loads.
_WEIGHT_SUFFIXES = (".safetensors", ".bin", ".pt", ".pth", ".gguf", ".ckpt", ".msgpack", ".h5")


def _refuse_engine_values(provider_config: dict[str, Any] | None) -> None:
    """Refuse engine values nobody may choose, superusers included (``runtime_guard.refused``)."""
    reasons = runtime_guard.refused(provider_config)
    if reasons:
        raise ValueError("Refused engine setting: " + "; ".join(reasons))


def _has_weights(snapshot: Path) -> bool:
    """Whether a cached snapshot holds any weights at all."""
    return any(p.name.endswith(_WEIGHT_SUFFIXES) for p in snapshot.rglob("*"))


def _calls_tools(provider: LLMProvider) -> bool | None:
    """What the provider says about offering its model the gateway's tools (None: nothing)."""
    value = provider.capabilities.get("tools") if isinstance(provider.capabilities, dict) else None
    return value if isinstance(value, bool) else None


def _sees_pictures(provider: LLMProvider) -> bool | None:
    """What the provider says about its model seeing pictures (None: nothing)."""
    value = provider.capabilities.get("vision") if isinstance(provider.capabilities, dict) else None
    return value if isinstance(value, bool) else None


def _context_length(provider: LLMProvider) -> int | None:
    """The context length an administrator configured for the provider's model (None: not given)."""
    value = provider.capabilities.get("context_length") if isinstance(provider.capabilities, dict) else None
    return value if type(value) is int and value > 0 else None


def _remote_base_url(provider: LLMProvider) -> str:
    """Where a remote provider's runtimes send prompts."""
    if provider.endpoint_url:
        return provider.endpoint_url
    if provider.litellm_provider:
        # LiteLLM handles routing internally; use a sentinel so
        # the gateway sync still has a non-null base_url.
        return f"litellm://{provider.litellm_provider}"
    raise ValueError("Remote provider has no endpoint_url configured")


class LLMService:
    """Facade that ties together adapters, DAOs, and Docker."""

    def __init__(
        self,
        docker: DockerService,
        *,
        gateway_sync: GatewaySyncService | None = None,
        _caps: dict[str, int | None] | None = None,
    ) -> None:
        self.docker = docker
        self.gateway_sync = gateway_sync or GatewaySyncService(None)
        self._caps: dict[str, int | None] = _caps if _caps is not None else {}

    @staticmethod
    async def _hf_token(session: Any) -> str | None:
        """This server's Hugging Face token, for a container that may fetch model code."""
        from faden_backend.services.llm import hf_token  # noqa: PLC0415

        token, _source = await hf_token.resolve(session)
        return token

    @staticmethod
    def _node_container_name(runtime_name: str) -> str:
        """Deterministic Docker container name for node-deployed runtimes."""
        slug = runtime_name.replace("_", "-").replace("/", "-").replace(" ", "-").lower()
        slug = "".join(ch for ch in slug if ch.isalnum() or ch == "-").strip("-")
        return f"faden-{slug[:48]}" if slug else "faden-runtime"

    @staticmethod
    async def _machine_tls_health(session: Any, endpoint_url: str) -> Any:
        """``/health`` of a model behind a machine's model-TLS proxy, presenting the gateway's certificate."""
        import httpx  # noqa: PLC0415

        from faden_backend.services.llm.base import HealthStatus  # noqa: PLC0415
        from faden_backend.services.machine_tls import store  # noqa: PLC0415

        try:
            ctx = await store.client_context(session, settings.settings_master_key)
        except Exception as exc:  # noqa: BLE001 - reported as the probe's result
            return HealthStatus(healthy=False, detail=f"machine TLS identity unavailable: {exc}")
        if ctx is None:
            return HealthStatus(healthy=False, detail="machine TLS identity not made yet")
        try:
            # vLLM serves /health at the root, not under /v1 (the published URL ends in /v1).
            base = endpoint_url.rstrip("/").removesuffix("/v1")
            async with httpx.AsyncClient(verify=ctx, timeout=5.0) as client:
                resp = await client.get(f"{base}/health")
            if resp.status_code == 200:
                return HealthStatus(healthy=True)
            return HealthStatus(healthy=False, detail=f"HTTP {resp.status_code}")
        except Exception as exc:  # noqa: BLE001
            return HealthStatus(healthy=False, detail=str(exc))

    @staticmethod
    def _model_tls_request(node: Any, provider_config: dict[str, Any] | None) -> dict[str, int] | None:
        """Behind the machine's model-TLS proxy, when its agent can run one: which ports."""
        from faden_backend.services import machine_tls  # noqa: PLC0415

        if node is None or not settings.machine_tls_enabled:
            return None
        if not machine_tls.supported(getattr(node, "capabilities_json", None)):
            return None
        config = provider_config or {}
        public = int(config.get("host_port") or config.get("container_port") or 8000)
        return {"public_port": public, "internal_port": machine_tls.internal_port(public)}

    @classmethod
    def _required_model_tls(cls, node: Any, provider_config: dict[str, Any] | None) -> dict[str, int]:
        """The model-TLS ports for an engine on a machine; refused where the proxy cannot be used.

        Without them the agent publishes the engine on every address, and the
        engine asks no credential of a caller (port_bind.py, ASVS 5.0 V12.3.1).
        """
        tls = cls._model_tls_request(node, provider_config)
        if tls is not None:
            return tls
        if node is None:
            reason = "no_machine"
        elif not settings.machine_tls_enabled:
            reason = "switched_off"
        else:
            reason = "agent"
        raise port_bind.MachineTlsRequired(reason)

    @staticmethod
    def _check_machine_bind(runtime: LLMRuntime) -> None:
        """Refuse to start a machine's engine that its agent made without the model-TLS proxy.

        The agent starts and restarts the container it has, with the ports it
        was made with: only a save or a new deploy puts it behind the proxy.
        ``machine_tls`` is what the agent answered when it last made it.
        """
        if not runtime.machine_tls:
            raise port_bind.MachineTlsRequired("plain")

    async def _runtime_model_tls(
        self, session: Any, runtime: LLMRuntime, provider_config: dict[str, Any] | None,
    ) -> dict[str, int]:
        """:meth:`_required_model_tls` for the machine *runtime* is assigned to."""
        node = await session.get(InfraNode, runtime.assigned_node_id) if runtime.assigned_node_id else None
        return self._required_model_tls(node, provider_config)

    async def _build_node_deploy_payload(
        self,
        runtime: LLMRuntime,
        session: Any,
    ) -> dict[str, Any]:
        """Build a full deploy-compatible payload for a node command.

        Used by start/restart so the node agent can fall back to a fresh
        ``deploy_workload`` when the container doesn't exist yet.
        """
        provider_dao = ProviderDAO(session)
        model_dao = ModelDAO(session)
        provider = await provider_dao.get(runtime.provider_id)
        model = await model_dao.get(runtime.model_id)
        prov_config = runtime.provider_config or {}
        gpu_request = prov_config.get("gpu_request", "")
        if not gpu_request and provider and provider.type.value in ("vllm", "tgi"):
            gpu_request = "all"
        ipc_mode = prov_config.get("ipc_mode", "")
        if not ipc_mode and gpu_request and provider and provider.type.value in ("vllm", "tgi"):
            ipc_mode = "host"
        model_source = prov_config.get("model_source") or "sync_from_server"
        image_source = prov_config.get("image_source") or "pull_from_registry"
        return {
            "model_tls": await self._runtime_model_tls(session, runtime, prov_config),
            "runtime_id": str(runtime.id),
            "runtime_name": runtime.name,
            "container_name": self._node_container_name(runtime.name),
            "provider_id": str(runtime.provider_id),
            "provider_type": provider.type.value if provider else "vllm",
            "model": model.hf_repo_id or "" if model else "",
            "model_id": str(runtime.model_id),
            "generic_config": runtime.generic_config or {},
            "provider_config": runtime_guard.for_machine(prov_config),
            "openai_compat": runtime.openai_compat,
            "model_sync": self._build_model_sync_payload(
                model, source=model_source,
            ) if model else {},
            "image_source": image_source,
            "gpu_request": gpu_request,
            "ipc_mode": ipc_mode,
            "shm_size": prov_config.get("shm_size", ""),
            "memory_limit": prov_config.get("memory_limit", ""),
            "cpu_limit": prov_config.get("cpu_limit", ""),
            "container_port": prov_config.get("container_port", ""),
        }

    # ------------------------------------------------------------------
    # Providers
    # ------------------------------------------------------------------

    async def create_provider(
        self,
        provider_dao: ProviderDAO,
        *,
        name: str,
        type_: ProviderType,
        target: ProviderTarget = ProviderTarget.LOCAL_DOCKER,
        endpoint_url: str | None = None,
        api_key: str | None = None,
        remote_model: str | None = None,
        litellm_provider: str | None = None,
        litellm_model: str | None = None,
        extra_params: dict[str, Any] | None = None,
    ) -> LLMProvider:
        """Register a new LLM engine provider.

        For ``REMOTE_ENDPOINT`` providers, ``endpoint_url`` is required
        and points to an existing OpenAI-compatible API (vLLM, Ollama,
        TGI, NVIDIA NIM, etc.).  No Docker container is managed — the
        runtime simply proxies to that URL.
        """
        if (
            target == ProviderTarget.REMOTE_ENDPOINT
            and not endpoint_url
            and not litellm_provider
        ):
            raise ValueError(
                "endpoint_url or litellm_provider is required for remote providers",
            )

        # ── capacity enforcement ─────────────────────────────
        _lim = self._caps.get("remote_providers")
        if _lim is not None and target == ProviderTarget.REMOTE_ENDPOINT:
            if await provider_dao.count_by_target(ProviderTarget.REMOTE_ENDPOINT) >= _lim:
                from fastapi import HTTPException  # noqa: PLC0415

                raise HTTPException(
                    status_code=402,
                    detail=f"Provider limit reached: this server allows {_lim} remote providers.",
                )

        # Normalise the URL so the gateway proxy does not duplicate /v1.
        if endpoint_url:
            endpoint_url = _normalize_base_url(endpoint_url)

        adapter = get_adapter(type_)
        capabilities = adapter.default_capabilities()
        if target == ProviderTarget.REMOTE_ENDPOINT:
            capabilities["remote"] = True
            if remote_model and remote_model.strip():
                capabilities["remote_model"] = remote_model.strip()

        return await provider_dao.create(
            name=name,
            type_=type_,
            target=target,
            capabilities=capabilities,
            endpoint_url=endpoint_url,
            api_key_encrypted=seal_provider_key(api_key),
            litellm_provider=litellm_provider,
            litellm_model=litellm_model,
            extra_params=extra_params,
        )

    # ------------------------------------------------------------------
    # Model download
    # ------------------------------------------------------------------

    async def start_download(
        self,
        model_dao: ModelDAO,
        job_dao: DownloadJobDAO,
        *,
        hf_repo_id: str,
        hf_revision: str | None = None,
        display_name: str | None = None,
        tags: list[str] | None = None,
    ) -> tuple[LLMModel, DownloadJob | None]:
        """Create a model record + download job and dispatch the Taskiq task.

        Returns (model, job). If dispatch fails, job.error_message is set
        to the dispatch error string (model & job are still persisted).

        A repo that is already kept is not kept twice. Every download used
        to make a new record, so the deploy picker offered the same model
        three times -- one of them a failed download, indistinguishable from
        the others. Now an available copy is returned as it is (job is None:
        there is nothing to fetch), one already downloading is joined, and a
        failed one is retried in place.
        """
        # Every caller checks the id first; this is the last line, before any record exists.
        if not is_hub_repo_id(hf_repo_id):
            raise ValueError(HUB_REPO_REFUSED)
        existing = await model_dao.find_by_repo(hf_repo_id, hf_revision)
        if existing is not None and existing.status == ModelStatus.AVAILABLE:
            return existing, None
        if existing is not None and existing.status == ModelStatus.DOWNLOADING:
            active = await job_dao.active_for_model(existing.id)
            if active is not None:
                return existing, active
        if existing is not None:
            existing.status = ModelStatus.DOWNLOADING
            model = existing
        else:
            model = await model_dao.create(
                display_name=display_name or hf_repo_id,
                source=ModelSource.HUGGINGFACE,
                hf_repo_id=hf_repo_id,
                hf_revision=hf_revision,
                tags=tags,
                status=ModelStatus.DOWNLOADING,
            )
        job = await job_dao.create(model.id)

        # Files land in the standard HF cache layout directly under
        # model_store_root so vLLM can resolve models by repo ID.
        target_dir = settings.model_store_root

        # Dispatch async task — non-fatal if RabbitMQ is temporarily
        # unreachable; the user can retry from the Jobs page.
        from faden_backend.services.llm.tasks import download_model_task  # noqa: PLC0415

        try:
            await download_model_task.kiq(
                model_id=str(model.id),
                job_id=str(job.id),
                hf_repo_id=hf_repo_id,
                hf_revision=hf_revision,
                target_dir=target_dir,
            )
            log.info("Dispatched download task for %s (job=%s)", hf_repo_id, job.id)
        except Exception as exc:
            log.warning(
                "Failed to dispatch download task for %s (job=%s): %s",
                hf_repo_id,
                job.id,
                exc,
                exc_info=True,
            )
            # Store the dispatch error on the job so callers can surface it
            job.error_message = f"Dispatch failed: {exc}"

        return model, job

    # ------------------------------------------------------------------
    # Model registration (local path / import)
    # ------------------------------------------------------------------

    async def register_local_model(
        self,
        model_dao: ModelDAO,
        artifact_dao: ArtifactDAO,
        *,
        display_name: str,
        path: str,
        tags: list[str] | None = None,
    ) -> LLMModel:
        """Register a model already present on disk: a folder inside the model store.

        It scans the folder the check resolved, not *path* again, so a link
        changed in between does not lead the scan out of the store.
        """
        # Guard against path traversal — ensure the resolved path is
        # within the configured model store root.
        resolved = os.path.realpath(path)
        store_root = os.path.realpath(settings.model_store_root)
        if not resolved.startswith(store_root + os.sep):
            msg = f"Path '{path}' resolves outside the model store root '{settings.model_store_root}'."
            raise ValueError(msg)

        model = await model_dao.create(
            display_name=display_name,
            source=ModelSource.LOCAL_PATH,
            tags=tags,
            status=ModelStatus.AVAILABLE,
        )
        artifacts = await asyncio.to_thread(scan_model_directory, resolved)
        if artifacts:
            await artifact_dao.create_batch(model.id, artifacts)
        return model

    # ------------------------------------------------------------------
    # HF cache auto-discovery
    # ------------------------------------------------------------------

    async def auto_import_hf_cache(
        self,
        model_dao: ModelDAO,
        artifact_dao: ArtifactDAO,
        *,
        host_cache: bool = False,
    ) -> list[LLMModel]:
        """Scan HF cache directories and auto-import any new models.

        Scans the app-managed cache (``model_store_root``). With
        *host_cache* also the default HuggingFace cache
        (``~/.cache/huggingface/hub``) and the host-mounted HF cache
        (``host_hf_cache_dir``) if configured: those hold what other tools
        on the machine fetched, so only an administrator's explicit scan
        brings them in, not the scan that runs when the tab opens.
        Models whose ``hf_repo_id`` is already registered are skipped.
        Newly imported models are tagged ``["local"]``, set to AVAILABLE
        and pinned to the cached snapshot's commit (``hf_revision``), so a
        later download fetches the files that were imported.

        Returns the list of newly created model records.
        """
        existing_models = await model_dao.list_all()
        registered_repos: set[str] = {
            m.hf_repo_id for m in existing_models if m.hf_repo_id
        }

        # Directories to scan -- deduplicated by resolved path
        cache_dirs: list[Path] = []
        seen_resolved: set[Path] = set()
        app_cache = Path(settings.model_store_root)
        default_cache = Path.home() / ".cache" / "huggingface" / "hub"

        candidates = [app_cache]
        if host_cache:
            candidates.append(default_cache)
            if settings.host_hf_cache_dir:
                candidates.append(Path(settings.host_hf_cache_dir))

        for d in candidates:
            resolved = d.resolve()
            if resolved.is_dir() and resolved not in seen_resolved:
                cache_dirs.append(d)
                seen_resolved.add(resolved)

        if not cache_dirs:
            return []

        imported: list[LLMModel] = []

        for cache_dir in cache_dirs:
            try:
                cache_info = scan_cache_dir(cache_dir)
            except Exception:
                log.debug("Could not scan HF cache at %s", cache_dir, exc_info=True)
                continue

            for repo in cache_info.repos:
                if repo.repo_type != "model":
                    continue
                if repo.repo_id in registered_repos:
                    continue

                # Pick the latest revision snapshot
                revisions = sorted(
                    repo.revisions,
                    key=lambda r: r.last_modified,
                    reverse=True,
                )
                if not revisions:
                    continue
                snapshot_path = revisions[0].snapshot_path
                if not snapshot_path.is_dir():
                    continue
                if not _has_weights(snapshot_path):
                    # A config.json or README fetched on its own (by a model
                    # page, a tokenizer lookup) is not a model on this server:
                    # hosting it would have nothing to load.
                    continue

                model = await model_dao.create(
                    display_name=repo.repo_id,
                    source=ModelSource.HUGGINGFACE,
                    hf_repo_id=repo.repo_id,
                    hf_revision=revisions[0].commit_hash,
                    tags=["local"],
                    status=ModelStatus.AVAILABLE,
                )
                artifacts = await asyncio.to_thread(scan_model_directory, str(snapshot_path))
                if artifacts:
                    await artifact_dao.create_batch(model.id, artifacts)

                imported.append(model)
                registered_repos.add(repo.repo_id)
                log.info("Auto-imported HF cache model: %s", repo.repo_id)

        return imported

    # ------------------------------------------------------------------
    # Runtimes
    # ------------------------------------------------------------------

    async def create_runtime(
        self,
        runtime_dao: RuntimeDAO,
        provider_dao: ProviderDAO,
        model_dao: ModelDAO,
        artifact_dao: ArtifactDAO,
        *,
        name: str,
        provider_id: uuid.UUID,
        model_id: uuid.UUID,
        generic_config: dict[str, Any] | None = None,
        provider_config: dict[str, Any] | None = None,
        openai_compat: bool = True,
        target_node_id: uuid.UUID | None = None,
        placement_hints: dict[str, Any] | None = None,
        model_source: str | None = None,
        image_source: str | None = None,
        superuser: bool = False,
        approved_by: str = "",
    ) -> LLMRuntime:
        """Create a runtime, validate compatibility, and start the container.

        *superuser* says whether the person saving it holds the administrator
        right; *approved_by* is their id, kept with what only they may set
        (``runtime_guard.approve``).
        """
        _refuse_engine_values(provider_config)
        # Fetch references
        provider = await provider_dao.get(provider_id)
        if provider is None:
            raise ValueError(f"Provider {provider_id} not found")
        # What only a superuser may set needs a superuser's save (ASVS 5.0 V8.2.1).
        # A remote endpoint runs no container, so its settings start nothing.
        if provider.target != ProviderTarget.REMOTE_ENDPOINT:
            provider_config = runtime_guard.approve(
                provider_config, generic_config, previous=None, superuser=superuser, by=approved_by,
            )

        model = await model_dao.get(model_id)
        if model is None:
            raise ValueError(f"Model {model_id} not found")

        # When the remote node will download from HuggingFace directly,
        # the model record may still be in "downloading" state on the
        # server — that's fine because the node fetches it independently.
        node_downloads_model = model_source == "download_from_hf"
        if not node_downloads_model and model.status != ModelStatus.AVAILABLE:
            raise ValueError(f"Model {model_id} is not available (status={model.status})")

        artifacts = await artifact_dao.list_by_model(model_id)
        adapter = get_adapter(provider.type)

        # Validate compatibility — skip for remote providers (no local
        # artifacts, model lives on the remote endpoint) and for
        # node-side HF downloads (artifacts don't exist locally yet).
        if provider.target != ProviderTarget.REMOTE_ENDPOINT and not node_downloads_model:
            compat = adapter.validate_model(model, artifacts)
            if not compat.compatible:
                raise ValueError(f"Model not compatible with {provider.type}: {compat.reason}")

        # Create DB record
        runtime = await runtime_dao.create(
            name=name,
            provider_id=provider_id,
            model_id=model_id,
            generic_config=generic_config,
            provider_config=provider_config,
            openai_compat=openai_compat,
        )

        # ── Remote endpoint providers — no container needed ──────────
        if provider.target == ProviderTarget.REMOTE_ENDPOINT:
            endpoint_url = _remote_base_url(provider)
            runtime.execution_target = "remote"
            await runtime_dao.set_container_ref(runtime.id, None, endpoint_url)
            await runtime_dao.set_status(runtime.id, RuntimeStatus.RUNNING)
            log.info(
                "Remote runtime %r → %s (no container)",
                runtime.name,
                endpoint_url,
            )
            # Publish to gateway — remote runtimes are immediately routable;
            # from then on remote_health holds them to their endpoint.
            await self._publish_remote_runtime(runtime, provider, endpoint_url, healthy=True)
            return runtime

        # ── Node cluster mode (backend scheduler + node commands) ─────────
        if settings.node_cluster_enabled or target_node_id:
            node_service = self._build_node_control_service(runtime_dao.session)
            selected_node, explain = await self._select_node_for_runtime(
                node_service=node_service,
                provider=provider,
                runtime=runtime,
                target_node_id=target_node_id,
            )
            runtime.execution_target = "node"
            runtime.assigned_node_id = selected_node.id
            runtime.desired_state = "running"
            runtime.placement_explain_json = explain | {"placement_hints": placement_hints or {}}
            await node_service.upsert_workload_assignment(
                runtime_id=runtime.id,
                node_id=selected_node.id,
                desired_state=runtime.desired_state,
                actual_state="pending",
            )
            # Derive GPU request — vLLM and TGI always need GPU access
            gpu_request = (provider_config or {}).get("gpu_request", "")
            if not gpu_request and provider.type.value in ("vllm", "tgi"):
                gpu_request = "all"
            ipc_mode = (provider_config or {}).get("ipc_mode", "")
            if not ipc_mode and gpu_request and provider.type.value in ("vllm", "tgi"):
                ipc_mode = "host"

            tls_request = self._required_model_tls(selected_node, provider_config)
            command = await node_service.issue_command(
                node_id=selected_node.id,
                command_type=NodeCommandType.DEPLOY_WORKLOAD.value,
                payload={
                    "model_tls": tls_request,
                    "runtime_id": str(runtime.id),
                    "runtime_name": runtime.name,
                    "container_name": self._node_container_name(runtime.name),
                    "provider_id": str(provider.id),
                    "provider_type": provider.type.value,
                    "model_id": str(model.id),
                    "generic_config": generic_config or {},
                    "provider_config": runtime_guard.for_machine(provider_config),
                    "openai_compat": openai_compat,
                    "placement_hints": placement_hints or {},
                    "model": model.hf_repo_id or "",
                    "model_sync": self._build_model_sync_payload(
                        model, source=model_source or "sync_from_server",
                    ),
                    "image_source": image_source
                    or (provider_config or {}).get("image_source")
                    or "pull_from_registry",
                    "gpu_request": gpu_request,
                    "ipc_mode": ipc_mode,
                    "shm_size": (provider_config or {}).get("shm_size", ""),
                    "memory_limit": (provider_config or {}).get("memory_limit", ""),
                    "cpu_limit": (provider_config or {}).get("cpu_limit", ""),
                    "container_port": (provider_config or {}).get("container_port", ""),
                },
                issued_by=None,
                correlation_id=str(runtime.id),
                timeout_sec=settings.node_command_default_timeout_sec,
                idempotency_key=f"runtime:{runtime.id}:deploy",
            )
            runtime.last_command_id = command.id
            await runtime_dao.set_status(runtime.id, RuntimeStatus.STARTING)
            return runtime

        # ── Local Docker providers — build and start container ───────
        # Build container spec
        spec: ContainerSpec = adapter.build_container_spec(
            runtime=runtime,
            provider=provider,
            model=model,
            artifacts=artifacts,
            model_store_root=await store_mount.store_source(self.docker, settings.model_store_root),
            hf_token=await self._hf_token(runtime_dao.session),
        )

        # Commit the runtime record *before* starting slow Docker
        # operations so the DB connection is not held idle in a
        # transaction (avoids asyncpg command_timeout).
        await runtime_dao.session.commit()

        # Create and start the container
        try:
            container_info = await self.docker.create_container(
                image=spec.image,
                name=spec.name,
                cmd=spec.cmd,
                entrypoint=spec.entrypoint,
                env=spec.env,
                ports=spec.ports,
                volumes=spec.volumes,
                gpu_devices=spec.gpu_devices,
                gpu_vendor=spec.gpu_vendor,
                devices=spec.devices,
                security_opt=spec.security_opt,
                group_add=spec.group_add,
                healthcheck=spec.healthcheck,
                labels=spec.labels,
                ipc_mode=spec.ipc_mode,
                cap_drop=spec.cap_drop,
                auto_start=True,
            )
            container_id, endpoint_url = await self._place_container(container_info, runtime.id)
            await runtime_dao.set_container_ref(runtime.id, container_id, endpoint_url)
            await runtime_dao.set_status(runtime.id, RuntimeStatus.STARTING)
            # Publish to gateway with unknown health — will be promoted
            # to healthy once reconciliation detects the container is up.
            if endpoint_url:
                await self.gateway_sync.publish_runtime(
                    runtime_id=runtime.id,
                    alias=runtime.name,
                    base_url=endpoint_url,
                    backend_provider_type=provider.type.value,
                    is_remote=False,
                    health_status="unknown",
                    litellm_model=model.hf_repo_id or None,
                    task=runtime_kind(runtime),
                    tools=runtime_calls_tools(runtime),
                    text_marking=provider.text_marking,
                )
        except Exception as exc:
            log.exception("Failed to start runtime container: %s", exc)
            # Roll back: remove the runtime DB record so the provider
            # can be cleaned up without a dangling reference.
            await runtime_dao.delete(runtime.id)
            raise

        return runtime

    @staticmethod
    def _check_start(runtime: LLMRuntime) -> None:
        """Refuse a container whose superuser-only settings no superuser approved (ASVS 5.0 V8.3.1)."""
        if runtime.execution_target == "node" or runtime.container_ref:
            runtime_guard.check_start(runtime.provider_config, runtime.generic_config)

    async def _check_local_bind(self, container_ref: str) -> None:
        """Refuse to start a container made to publish the engine's port on the network (port_bind.py).

        One Docker cannot read is not started either: the check fails closed
        (ASVS 5.0 V16.5.3). Only a container that is gone passes, as its start
        fails by itself.
        """
        try:
            info = await self.docker.inspect_container(container_ref)
        except Exception as exc:
            if isinstance(exc, DockerError) and exc.status == 404:  # Docker's "no such container"
                return
            log.warning("Could not inspect container %s before its start; not started", container_ref)
            raise port_bind.RuntimePortUnchecked from exc
        ports = port_bind.open_bindings(info)
        if ports:
            raise port_bind.RuntimePortRefused(ports)

    async def start_runtime(
        self,
        runtime_dao: RuntimeDAO,
        runtime_id: uuid.UUID,
    ) -> LLMRuntime:
        """Start an existing stopped runtime."""
        runtime = await runtime_dao.get(runtime_id)
        if runtime is None:
            raise ValueError(f"Runtime {runtime_id} not found")
        self._check_start(runtime)

        if runtime.execution_target == "node" and runtime.assigned_node_id:
            node_service = self._build_node_control_service(runtime_dao.session)
            payload = await self._build_node_deploy_payload(runtime, runtime_dao.session)
            self._check_machine_bind(runtime)
            command = await node_service.issue_command(
                node_id=runtime.assigned_node_id,
                command_type=NodeCommandType.START_WORKLOAD.value,
                payload=payload,
                issued_by=None,
                correlation_id=str(runtime.id),
                timeout_sec=settings.node_command_default_timeout_sec,
                idempotency_key=f"runtime:{runtime.id}:start",
            )
            runtime.last_command_id = command.id
            await runtime_dao.set_status(runtime_id, RuntimeStatus.STARTING)
            return runtime

        # Remote runtimes have no container — just mark as running
        if not runtime.container_ref:
            await self._resume_remote_runtime(runtime_dao, runtime_id)
            return runtime

        await self._check_local_bind(runtime.container_ref)
        await self.docker.start(runtime.container_ref)
        await runtime_dao.set_status(runtime_id, RuntimeStatus.STARTING)
        return runtime

    async def stop_runtime(
        self,
        runtime_dao: RuntimeDAO,
        runtime_id: uuid.UUID,
    ) -> LLMRuntime:
        """Stop a running runtime."""
        runtime = await runtime_dao.get(runtime_id)
        if runtime is None:
            raise ValueError(f"Runtime {runtime_id} not found")

        if runtime.execution_target == "node" and runtime.assigned_node_id:
            node_service = self._build_node_control_service(runtime_dao.session)
            command = await node_service.issue_command(
                node_id=runtime.assigned_node_id,
                command_type=NodeCommandType.STOP_WORKLOAD.value,
                payload={
                    "runtime_id": str(runtime.id),
                    "runtime_name": runtime.name,
                    "container_name": self._node_container_name(runtime.name),
                },
                issued_by=None,
                correlation_id=str(runtime.id),
                timeout_sec=settings.node_command_default_timeout_sec,
                idempotency_key=f"runtime:{runtime.id}:stop",
            )
            runtime.last_command_id = command.id
            await runtime_dao.set_status(runtime_id, RuntimeStatus.STOPPING)
            return runtime

        # Remote runtimes have no container — just mark as stopped
        if not runtime.container_ref:
            await runtime_dao.set_status(runtime_id, RuntimeStatus.STOPPED)
            await self.gateway_sync.set_instance_health(
                runtime_id=runtime_id, health_status="unhealthy",
            )
            return runtime

        await runtime_dao.set_status(runtime_id, RuntimeStatus.STOPPING)
        await runtime_dao.session.commit()
        await self.docker.stop(runtime.container_ref)
        await runtime_dao.set_status(runtime_id, RuntimeStatus.STOPPED)
        await self.gateway_sync.set_instance_health(
            runtime_id=runtime_id, health_status="unhealthy",
        )
        return runtime

    async def _resume_remote_runtime(self, runtime_dao: RuntimeDAO, runtime_id: uuid.UUID) -> None:
        """Mark a remote runtime running and route to it; the next probe checks it."""
        await runtime_dao.set_status(runtime_id, RuntimeStatus.RUNNING)
        remote_health.forget(runtime_id)
        await self.gateway_sync.set_instance_health(runtime_id=runtime_id, health_status="healthy")

    async def _publish_remote_runtime(
        self, runtime: LLMRuntime, provider: LLMProvider, base_url: str, *, healthy: bool,
    ) -> None:
        await self.gateway_sync.publish_runtime(
            runtime_id=runtime.id,
            alias=runtime.name,
            base_url=base_url,
            backend_provider_type=provider.type.value,
            is_remote=True,
            health_status="healthy" if healthy else "unhealthy",
            api_key_encrypted=provider.api_key_encrypted,
            litellm_provider=provider.litellm_provider,
            litellm_model=provider.litellm_model,
            extra_params=provider.extra_params,
            tools=_calls_tools(provider),
            vision=_sees_pictures(provider),
            text_marking=provider.text_marking,
            context_length=_context_length(provider),
        )

    async def publish_text_marking(self, runtime_dao: RuntimeDAO, provider: LLMProvider) -> None:
        """Bring what an administrator set about marking a provider's chat answers to its routes now."""
        runtimes = await runtime_dao.list_by_provider(provider.id)
        source = None
        if provider.source_kind and provider.source_id:
            source = (provider.source_kind, provider.source_id)
        await self.gateway_sync.set_text_marking(
            runtime_ids=[runtime.id for runtime in runtimes],
            source=source,
            text_marking=provider.text_marking,
        )

    async def sync_remote_routes(self, runtime_dao: RuntimeDAO, provider: LLMProvider) -> int:
        """Bring a remote provider's runtimes and gateway routes into line with it.

        Its endpoint, key and LiteLLM settings are copied into each runtime and
        its route when the runtime is made. An edit to the provider reached
        neither: the gateway kept sending prompts to the old address while the
        data residency map, which reads the provider, placed the new one.

        A runtime that was down is given another chance at the new address;
        a stopped one stays stopped. Returns how many runtimes were updated.
        """
        base_url = _remote_base_url(provider)
        runtimes = await runtime_dao.list_by_provider(provider.id)
        for runtime in runtimes:
            runtime.endpoint_url = base_url
            remote_health.forget(runtime.id)
            if runtime.status == RuntimeStatus.ERROR:
                await runtime_dao.set_status(runtime.id, RuntimeStatus.RUNNING)
            await self._publish_remote_runtime(
                runtime, provider, base_url, healthy=runtime.status == RuntimeStatus.RUNNING,
            )
        if runtimes:
            log.info(
                "Remote provider %r now routes to %s (%d runtimes)", provider.name, base_url, len(runtimes),
            )
        return len(runtimes)

    async def restart_runtime(
        self,
        runtime_dao: RuntimeDAO,
        runtime_id: uuid.UUID,
    ) -> LLMRuntime:
        """Restart a runtime container."""
        runtime = await runtime_dao.get(runtime_id)
        if runtime is None:
            raise ValueError(f"Runtime {runtime_id} not found")
        self._check_start(runtime)

        if runtime.execution_target == "node" and runtime.assigned_node_id:
            node_service = self._build_node_control_service(runtime_dao.session)
            payload = await self._build_node_deploy_payload(runtime, runtime_dao.session)
            self._check_machine_bind(runtime)
            command = await node_service.issue_command(
                node_id=runtime.assigned_node_id,
                command_type=NodeCommandType.RESTART_WORKLOAD.value,
                payload=payload,
                issued_by=None,
                correlation_id=str(runtime.id),
                timeout_sec=settings.node_command_default_timeout_sec,
                idempotency_key=f"runtime:{runtime.id}:restart",
            )
            runtime.last_command_id = command.id
            await runtime_dao.set_status(runtime_id, RuntimeStatus.STARTING)
            return runtime

        # Remote runtimes have no container — back into routing, like a start:
        # after a stop, a restart left the status running and the route off.
        if not runtime.container_ref:
            await self._resume_remote_runtime(runtime_dao, runtime_id)
            return runtime

        await self._check_local_bind(runtime.container_ref)
        await runtime_dao.session.commit()
        await self.docker.restart(runtime.container_ref)
        await runtime_dao.set_status(runtime_id, RuntimeStatus.STARTING)
        return runtime

    @staticmethod
    def _approved_update(
        runtime: LLMRuntime,
        provider: LLMProvider | None,
        provider_config: Any,
        generic_config: Any,
        *,
        superuser: bool,
        approved_by: str,
    ) -> Any:
        """The ``provider_config`` an update writes (``...``: as it is), checked against the runtime's own.

        What only a superuser may set needs a superuser's save (ASVS 5.0 V8.2.1);
        a remote endpoint runs no container, so its settings start nothing.
        """
        if provider is None or provider.target == ProviderTarget.REMOTE_ENDPOINT:
            return provider_config
        approved = runtime_guard.approve(
            runtime.provider_config if provider_config is ... else provider_config,
            runtime.generic_config if generic_config is ... else generic_config,
            previous=runtime.provider_config,
            previous_generic=runtime.generic_config,
            superuser=superuser,
            by=approved_by,
        )
        if provider_config is not ... or approved != runtime.provider_config:
            return approved
        return provider_config

    async def update_and_restart_runtime(
        self,
        runtime_dao: RuntimeDAO,
        provider_dao: ProviderDAO,
        model_dao: ModelDAO,
        artifact_dao: ArtifactDAO,
        runtime_id: uuid.UUID,
        *,
        name: str | None = None,
        generic_config: dict | None = ...,
        provider_config: dict | None = ...,
        openai_compat: bool | None = None,
        target_node_id: uuid.UUID | None = None,
        placement_hints: dict[str, Any] | None = None,
        superuser: bool = False,
        approved_by: str = "",
    ) -> LLMRuntime:
        """Update runtime config, tear down the old container, and start a new one.

        *superuser* and *approved_by* as for :meth:`create_runtime`.
        """
        if provider_config is not ...:
            _refuse_engine_values(provider_config)
        runtime = await runtime_dao.get(runtime_id)
        if runtime is None:
            raise ValueError(f"Runtime {runtime_id} not found")
        provider_config = self._approved_update(
            runtime,
            await provider_dao.get(runtime.provider_id),
            provider_config,
            generic_config,
            superuser=superuser,
            approved_by=approved_by,
        )

        # Update DB fields
        runtime = await runtime_dao.update_config(
            runtime_id,
            name=name,
            generic_config=generic_config,
            provider_config=provider_config,
            openai_compat=openai_compat,
        )
        if runtime is None:
            raise ValueError(f"Runtime {runtime_id} not found")

        if runtime.execution_target == "node":
            node_service = self._build_node_control_service(runtime_dao.session)
            provider = await provider_dao.get(runtime.provider_id)
            if provider is None:
                raise ValueError(f"Provider {runtime.provider_id} not found")
            model = await model_dao.get(runtime.model_id)
            if target_node_id is not None:
                runtime.assigned_node_id = target_node_id
            if runtime.assigned_node_id is None:
                selected_node, explain = await self._select_node_for_runtime(
                    node_service=node_service,
                    provider=provider,
                    runtime=runtime,
                    target_node_id=target_node_id,
                )
                runtime.assigned_node_id = selected_node.id
                runtime.placement_explain_json = explain | {"placement_hints": placement_hints or {}}
            prov_config = runtime.provider_config or {}
            gpu_request = prov_config.get("gpu_request", "")
            if not gpu_request and provider.type.value in ("vllm", "tgi"):
                gpu_request = "all"
            ipc_mode = prov_config.get("ipc_mode", "")
            if not ipc_mode and gpu_request and provider.type.value in ("vllm", "tgi"):
                ipc_mode = "host"
            model_source = prov_config.get("model_source") or "sync_from_server"
            image_source = prov_config.get("image_source") or "pull_from_registry"
            command = await node_service.issue_command(
                node_id=runtime.assigned_node_id,
                command_type=NodeCommandType.UPDATE_WORKLOAD.value,
                payload={
                    # The agent makes the container anew from this payload: it names
                    # the proxy as a deploy does, or the engine came back on every address.
                    "model_tls": await self._runtime_model_tls(runtime_dao.session, runtime, prov_config),
                    "runtime_id": str(runtime.id),
                    "runtime_name": runtime.name,
                    "container_name": self._node_container_name(runtime.name),
                    "provider_id": str(provider.id),
                    "provider_type": provider.type.value,
                    "model_id": str(runtime.model_id),
                    "generic_config": runtime.generic_config or {},
                    "provider_config": runtime_guard.for_machine(prov_config),
                    "model": model.hf_repo_id or "" if model else "",
                    "openai_compat": runtime.openai_compat,
                    "placement_hints": placement_hints or {},
                    "model_sync": self._build_model_sync_payload(
                        model, source=model_source,
                    ) if model else {},
                    "image_source": image_source,
                    "gpu_request": gpu_request,
                    "ipc_mode": ipc_mode,
                    "shm_size": prov_config.get("shm_size", ""),
                    "memory_limit": prov_config.get("memory_limit", ""),
                    "cpu_limit": prov_config.get("cpu_limit", ""),
                    "container_port": prov_config.get("container_port", ""),
                },
                issued_by=None,
                correlation_id=str(runtime.id),
                timeout_sec=settings.node_command_default_timeout_sec,
                idempotency_key=f"runtime:{runtime.id}:update",
            )
            runtime.last_command_id = command.id
            await runtime_dao.set_status(runtime.id, RuntimeStatus.STARTING)
            return runtime

        # Remote runtimes — just mark running, nothing else to do
        provider = await provider_dao.get(runtime.provider_id)
        if provider and provider.target == ProviderTarget.REMOTE_ENDPOINT:
            await self._resume_remote_runtime(runtime_dao, runtime_id)
            return runtime

        # Prepare everything we need from the DB before Docker work
        model = await model_dao.get(runtime.model_id)
        if model is None:
            raise ValueError(f"Model {runtime.model_id} not found")
        artifacts = await artifact_dao.list_by_model(runtime.model_id)
        adapter = get_adapter(provider.type)

        spec: ContainerSpec = adapter.build_container_spec(
            runtime=runtime,
            provider=provider,
            model=model,
            artifacts=artifacts,
            model_store_root=await store_mount.store_source(self.docker, settings.model_store_root),
            hf_token=await self._hf_token(runtime_dao.session),
        )

        # Commit DB changes *before* starting slow Docker operations so
        # the connection is not held idle in a transaction (which triggers
        # asyncpg command_timeout / idle_in_transaction_session_timeout).
        await runtime_dao.session.commit()

        # Tear down old container (best-effort)
        await self._teardown_runtime(runtime)

        # Rebuild with updated config
        container_info = await self.docker.create_container(
            image=spec.image,
            name=spec.name,
            cmd=spec.cmd,
            entrypoint=spec.entrypoint,
            env=spec.env,
            ports=spec.ports,
            volumes=spec.volumes,
            gpu_devices=spec.gpu_devices,
            gpu_vendor=spec.gpu_vendor,
            devices=spec.devices,
            security_opt=spec.security_opt,
            group_add=spec.group_add,
            healthcheck=spec.healthcheck,
            labels=spec.labels,
            ipc_mode=spec.ipc_mode,
            cap_drop=spec.cap_drop,
            auto_start=True,
        )
        container_id, endpoint_url = await self._place_container(container_info, runtime.id)
        await runtime_dao.set_container_ref(runtime.id, container_id, endpoint_url)
        await runtime_dao.set_status(runtime.id, RuntimeStatus.STARTING)
        # The new container may have another address; the gateway kept the old one.
        await self.gateway_sync.set_instance_base_url(runtime_id=runtime.id, base_url=endpoint_url)
        return runtime

    async def _place_container(
        self, container_info: dict[str, Any], runtime_id: uuid.UUID,
    ) -> tuple[str, str | None]:
        """A new runtime container's id and address.

        On the runtimes network the address is the engine's name there; without one, its port
        binding on 127.0.0.1 (runtime_network.py).
        """
        container_id = container_info.get("Id", "")
        address = await self._join_runtime_network(container_id, runtime_id)
        return container_id, address or self._extract_endpoint(container_info)

    async def _join_runtime_network(self, container_id: str, runtime_id: uuid.UUID) -> str | None:
        """Put a new runtime container on the runtimes network; its address there, or ``None`` without one.

        A container that cannot join is removed again (best effort) and the error raised: a runtime the
        gateway cannot reach should not be left running as if it could (runtime_network.py).
        """
        try:
            return await runtime_network.join(self.docker, container_id, runtime_id)
        except Exception:
            try:
                await self.docker.delete(container_id, force=True)
            except Exception:  # the join's error is the one to report
                log.warning(
                    "Could not remove the runtime container that did not join %s", runtime_network.network(),
                )
            raise

    async def delete_runtime(
        self,
        runtime_dao: RuntimeDAO,
        runtime_id: uuid.UUID,
    ) -> None:
        """Stop, remove the container, and delete the runtime record."""
        runtime = await runtime_dao.get(runtime_id)
        if runtime is None:
            raise ValueError(f"Runtime {runtime_id} not found")
        if runtime.execution_target == "node" and runtime.assigned_node_id:
            node_service = self._build_node_control_service(runtime_dao.session)
            await node_service.issue_command(
                node_id=runtime.assigned_node_id,
                command_type=NodeCommandType.REMOVE_WORKLOAD.value,
                payload={
                    "runtime_id": str(runtime.id),
                    "runtime_name": runtime.name,
                    "container_name": self._node_container_name(runtime.name),
                },
                issued_by=None,
                correlation_id=str(runtime.id),
                timeout_sec=settings.node_command_default_timeout_sec,
                idempotency_key=f"runtime:{runtime.id}:remove",
            )
            await self.gateway_sync.unpublish_runtime(runtime_id=runtime_id, alias=runtime.name)
            await deprovision_for_runtime(runtime_id)
            await runtime_dao.delete(runtime_id)
            return
        # Flush pending work and release the idle transaction before
        # slow Docker teardown.
        await runtime_dao.session.commit()
        await self._teardown_runtime(runtime)
        # Remove gateway routing records + generated dashboard/target
        await self.gateway_sync.unpublish_runtime(
            runtime_id=runtime_id, alias=runtime.name,
        )
        await deprovision_for_runtime(runtime_id)
        await runtime_dao.delete(runtime_id)

    async def delete_provider(
        self,
        provider_dao: ProviderDAO,
        runtime_dao: RuntimeDAO,
        provider_id: uuid.UUID,
        *,
        model_dao: ModelDAO | None = None,
    ) -> None:
        """Cascade-delete: stop & remove runtimes, then delete the provider.

        Auto-provisioned placeholder models that become orphaned (no
        remaining runtimes reference them) are cleaned up as well.
        """
        provider = await provider_dao.get(provider_id)
        if provider is None:
            raise ValueError(f"Provider {provider_id} not found")

        # Tear down every runtime that belongs to this provider.
        runtimes = await runtime_dao.list_by_provider(provider_id)
        # Collect model_ids so we can check for orphans after removal.
        orphan_candidate_ids: set[uuid.UUID] = {rt.model_id for rt in runtimes}
        # Flush pending work before slow Docker teardown.
        await runtime_dao.session.commit()
        for rt in runtimes:
            # Node-deployed runtimes need a REMOVE_WORKLOAD command
            if rt.execution_target == "node" and rt.assigned_node_id:
                node_service = self._build_node_control_service(runtime_dao.session)
                await node_service.issue_command(
                    node_id=rt.assigned_node_id,
                    command_type=NodeCommandType.REMOVE_WORKLOAD.value,
                    payload={
                        "runtime_id": str(rt.id),
                        "runtime_name": rt.name,
                        "container_name": self._node_container_name(rt.name),
                    },
                    issued_by=None,
                    correlation_id=str(rt.id),
                    timeout_sec=settings.node_command_default_timeout_sec,
                    idempotency_key=f"runtime:{rt.id}:remove",
                )
            else:
                await self._teardown_runtime(rt)
            # Remove gateway routing records + generated dashboard/target
            await self.gateway_sync.unpublish_runtime(
                runtime_id=rt.id, alias=rt.name,
            )
            await deprovision_for_runtime(rt.id)
            await runtime_dao.delete(rt.id)

        await provider_dao.delete(provider_id)

        # ── Clean up orphaned auto-provisioned models ─────────────
        if model_dao is not None:
            for mid in orphan_candidate_ids:
                model = await model_dao.get(mid)
                if model is None:
                    continue
                # Only auto-clean models that were machine-created, not
                # user-managed models (downloaded from HF, registered, etc.).
                if not (model.tags and "auto-provisioned" in model.tags):
                    continue
                if await model_dao.is_used_by_any_runtime(mid):
                    continue
                log.info(
                    "Cleaning up orphaned auto-provisioned model %s (%s)",
                    mid, model.display_name,
                )
                await model_dao.delete(mid)

    async def _teardown_runtime(self, runtime: LLMRuntime) -> None:
        """Stop and remove the Docker container for a runtime (best-effort)."""
        if not runtime.container_ref:
            return
        # Node runtimes are cleaned up via REMOVE_WORKLOAD command, not
        # local Docker — skip here to avoid bogus warnings.
        if runtime.execution_target == "node":
            return
        # The gateway stops routing to it first: once the container is gone, its address leads nowhere
        # (runtime_network.py). A save makes the next one, and the reconcile marks that one healthy.
        await self.gateway_sync.set_instance_health(runtime_id=runtime.id, health_status="unhealthy")
        try:
            await self.docker.stop(runtime.container_ref)
        except Exception:
            log.warning("Could not stop container %s during delete", runtime.container_ref)
        try:
            await self.docker.delete(runtime.container_ref, force=True)
        except Exception:
            log.warning("Could not delete container %s", runtime.container_ref)

    async def reconcile_runtime_status(
        self,
        runtime_dao: RuntimeDAO,
        runtime: LLMRuntime,
    ) -> LLMRuntime:
        """Check actual Docker container state and reconcile the DB status.

        Handles the following transitions:
        - STARTING → RUNNING  when container is healthy
        - STARTING/RUNNING → ERROR  when container is dead/exited, or gone
        - CREATING → ERROR  when container never started
        """
        # Remote runtimes (no container) — nothing to reconcile
        if not runtime.container_ref:
            return runtime

        # Node-deployed runtimes are managed by the remote agent, not
        # the local Docker daemon — but verify the node is still online.
        if runtime.execution_target == "node":
            if runtime.status in (
                RuntimeStatus.RUNNING,
                RuntimeStatus.STARTING,
                RuntimeStatus.CREATING,
            ) and runtime.assigned_node_id:
                node_dao = NodeControlDAO(runtime_dao.session)
                node = await node_dao.get_node_by_id(runtime.assigned_node_id)
                if node is None or node.status == NodeHealthStatus.OFFLINE:
                    runtime.status_message = "Node offline"
                    await runtime_dao.set_status(runtime.id, RuntimeStatus.ERROR)
                    await self.gateway_sync.set_instance_health(
                        runtime_id=runtime.id, health_status="unhealthy",
                    )
                    log.warning(
                        "Runtime %r on offline node %s — marking ERROR",
                        runtime.name,
                        runtime.assigned_node_id,
                    )
                    updated = await runtime_dao.get(runtime.id)
                    return updated or runtime
            return runtime

        # Only reconcile transient statuses
        if runtime.status not in (
            RuntimeStatus.CREATING,
            RuntimeStatus.STARTING,
            RuntimeStatus.RUNNING,
        ):
            return runtime

        try:
            info = await self.docker.inspect_container(runtime.container_ref)
            state = info.get("State", {})
            docker_status = state.get("Status", "").lower()

            if docker_status == "running":
                # Container is up — promote STARTING/CREATING → RUNNING
                if runtime.status in (RuntimeStatus.CREATING, RuntimeStatus.STARTING):
                    await runtime_dao.set_status(runtime.id, RuntimeStatus.RUNNING)
                    log.info(
                        "Runtime %r reconciled %s → running (container alive)",
                        runtime.name,
                        runtime.status.value,
                    )
                    # Promote gateway instance to healthy now that container is up
                    await self.gateway_sync.set_instance_health(
                        runtime_id=runtime.id, health_status="healthy",
                    )
            elif docker_status in ("exited", "dead", "removing"):
                # Container has crashed / stopped unexpectedly
                exit_code = state.get("ExitCode", -1)
                runtime.status_message = f"Container {docker_status} (exit code {exit_code})"
                await runtime_dao.set_status(runtime.id, RuntimeStatus.ERROR)
                log.warning(
                    "Runtime %r container %s is %s (exit=%s) — marking ERROR",
                    runtime.name,
                    runtime.container_ref,
                    docker_status,
                    exit_code,
                )
                await self.gateway_sync.set_instance_health(
                    runtime_id=runtime.id, health_status="unhealthy",
                )
        except Exception as exc:
            # Container doesn't exist at all — mark as error. A running one too, when Docker says it has
            # none (404): its address must not stay routed (runtime_network.py, ASVS 5.0 V16.5.3).
            gone = isinstance(exc, DockerError) and exc.status == 404
            if runtime.status in (RuntimeStatus.CREATING, RuntimeStatus.STARTING) or (
                gone and runtime.status == RuntimeStatus.RUNNING
            ):
                runtime.status_message = f"Container {runtime.container_ref} not found"
                await runtime_dao.set_status(runtime.id, RuntimeStatus.ERROR)
                log.warning(
                    "Runtime %r container %s not found — marking ERROR",
                    runtime.name,
                    runtime.container_ref,
                )
                await self.gateway_sync.set_instance_health(
                    runtime_id=runtime.id, health_status="unhealthy",
                )

        # Re-fetch to return the updated object
        updated = await runtime_dao.get(runtime.id)
        return updated or runtime

    async def reconcile_all_runtimes(
        self,
        runtime_dao: RuntimeDAO,
    ) -> list[LLMRuntime]:
        """Reconcile status for all runtimes and return the updated list."""
        runtimes = await runtime_dao.list_all()
        result: list[LLMRuntime] = []
        for rt in runtimes:
            reconciled = await self.reconcile_runtime_status(runtime_dao, rt)
            result.append(reconciled)
        return result

    async def get_runtime_health(
        self,
        runtime_dao: RuntimeDAO,
        provider_dao: ProviderDAO,
        runtime_id: uuid.UUID,
    ) -> dict[str, Any]:
        """Probe runtime health via its adapter.

        Also reconciles the DB status with actual container state:
        promotes STARTING → RUNNING when healthy, or marks ERROR when
        the container has died.
        """
        runtime = await runtime_dao.get(runtime_id)
        if runtime is None:
            raise ValueError(f"Runtime {runtime_id} not found")
        provider = await provider_dao.get(runtime.provider_id)
        if provider is None:
            raise ValueError(f"Provider {runtime.provider_id} not found")

        # Reconcile container state first
        runtime = await self.reconcile_runtime_status(runtime_dao, runtime)

        adapter = get_adapter(provider.type)
        if getattr(runtime, "machine_tls", False) and runtime.endpoint_url:
            # Behind its machine's model-TLS proxy, which wants the gateway's certificate.
            health = await self._machine_tls_health(runtime_dao.session, runtime.endpoint_url)
        else:
            health = await adapter.get_health(runtime)

        # Promote STARTING → RUNNING when the health probe passes
        if health.healthy and runtime.status == RuntimeStatus.STARTING:
            await runtime_dao.set_status(runtime_id, RuntimeStatus.RUNNING)
            log.info("Runtime %r is healthy — promoted to RUNNING", runtime.name)

        return {"healthy": health.healthy, "detail": health.detail}

    # ------------------------------------------------------------------
    # Delete model (safety check)
    # ------------------------------------------------------------------

    async def delete_model(
        self,
        model_dao: ModelDAO,
        model_id: uuid.UUID,
        *,
        job_dao: DownloadJobDAO | None = None,
        artifact_dao: ArtifactDAO | None = None,
        remove_files: bool = False,
    ) -> int:
        """Delete a model, its jobs, and artifacts; with *remove_files*, its files on this server too.

        Running / queued jobs are automatically cancelled before deletion.
        Raises ValueError if the model is in use: by a running runtime, or by
        a cluster deployment (the database would refuse the delete anyway, as
        an error nobody could read). Returns the bytes of files removed.
        """
        if await model_dao.is_used_by_running_runtime(model_id):
            raise ValueError("Cannot delete model that is used by a running runtime")
        in_use = await self._deployments_using(model_dao.session, model_id)
        if in_use:
            raise ValueError(
                "The model is used by deployment " + ", ".join(in_use)
                + ". Delete the deployment first; one being removed from its cluster lets go within a minute."
            )

        model = await model_dao.get(model_id)
        store_dir = self._own_store_dir(model) if (remove_files and model is not None) else None
        if store_dir is not None and model is not None and await self._repo_kept_elsewhere(model_dao, model):
            store_dir = None  # another record still uses these files

        # Cancel any active download jobs first
        if job_dao is not None:
            cancelled = await job_dao.cancel_active_for_model(model_id)
            if cancelled:
                log.info("Cancelled %d active jobs for model %s", cancelled, model_id)
                # A download stops at its next file, and would write into a
                # directory removed under it: leave the files this time.
                store_dir = None
            await job_dao.delete_by_model(model_id)

        # Delete artifacts
        if artifact_dao is not None:
            await artifact_dao.delete_by_model(model_id)

        # Delete the model itself
        deleted = await model_dao.delete(model_id)
        if not deleted:
            raise ValueError(f"Model {model_id} not found")

        if store_dir is None:
            return 0
        return await asyncio.to_thread(_remove_tree, store_dir)

    @staticmethod
    async def _deployments_using(session: Any, model_id: uuid.UUID) -> list[str]:
        """Names of the cluster deployments using *model_id*, deleted-but-not-yet-gone included."""
        from sqlalchemy import select  # noqa: PLC0415

        from faden_backend.db.models.inference import InferenceDeployment  # noqa: PLC0415

        rows = await session.execute(select(InferenceDeployment.name).where(InferenceDeployment.model_id == model_id))
        return [str(name) for name in rows.scalars().all()]

    @staticmethod
    async def _repo_kept_elsewhere(model_dao: ModelDAO, model: LLMModel) -> bool:
        """Whether another model record uses the same repository, and so the same files."""
        from sqlalchemy import func, select  # noqa: PLC0415

        count = await model_dao.session.scalar(
            select(func.count()).select_from(LLMModel).where(
                LLMModel.hf_repo_id == model.hf_repo_id, LLMModel.id != model.id,
            )
        )
        return bool(count)

    @staticmethod
    def _own_store_dir(model: LLMModel) -> Path | None:
        """The model's directory in this server's model store, when removing it is ours to do.

        Only a model this server downloaded from Hugging Face: one registered
        from a path is the operator's own files, and anything outside the
        store is not ours to remove.
        """
        from faden_backend.settings import settings  # noqa: PLC0415

        if not model.hf_repo_id or str(getattr(model.source, "value", model.source)) != "huggingface":
            return None
        root = Path(settings.model_store_root).resolve()
        target = (root / f"models--{model.hf_repo_id.replace('/', '--')}").resolve()
        if root not in target.parents or not target.is_dir():
            return None
        return target

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _build_node_control_service(self, session) -> NodeControlService:
        """Construct node control service from the current request session."""
        dao = NodeControlDAO(session)
        return NodeControlService(
            dao=dao,
            pepper=settings.machine_pepper,
            enrollment_ttl_minutes=settings.node_enrollment_ttl_minutes,
            default_command_timeout_sec=settings.node_command_default_timeout_sec,
            gateway_sync=self.gateway_sync,
        )

    async def _select_node_for_runtime(
        self,
        *,
        node_service: NodeControlService,
        provider: LLMProvider,
        runtime: LLMRuntime,
        target_node_id: uuid.UUID | None,
    ) -> tuple[InfraNode, dict[str, Any]]:
        """Select node by pinning or backend scheduler."""
        if target_node_id is not None:
            node = await node_service.get_node_record(node_id=target_node_id)
            if node is None:
                raise ValueError(f"Target node {target_node_id} not found")
            return node, {
                "selected_node_id": str(node.id),
                "selection_mode": "pinned",
                "runtime_name": runtime.name,
                "ts": datetime.now(tz=UTC).isoformat(),
            }
        node, explain = await node_service.schedule_node_for_runtime(
            provider=provider,
            runtime_name=runtime.name,
        )
        explain["selection_mode"] = "scheduler"
        return node, explain

    @staticmethod
    def _extract_endpoint(container_info: dict[str, Any]) -> str | None:
        """Extract the host endpoint URL from container inspect data."""
        try:
            network_settings = container_info.get("NetworkSettings", {})
            port_map = network_settings.get("Ports", {})
            bindings = port_map.get("8000/tcp")
            if bindings and isinstance(bindings, list) and bindings[0]:
                host_ip = bindings[0].get("HostIp", "127.0.0.1")
                host_port = bindings[0].get("HostPort", "8000")
                if host_ip in ("", "0.0.0.0"):
                    host_ip = "127.0.0.1"
                return f"http://{host_ip}:{host_port}"
        except Exception:
            log.warning("Could not extract endpoint from container info")
        return None

    @staticmethod
    def _build_model_sync_payload(
        model: LLMModel,
        *,
        source: str = "sync_from_server",
    ) -> dict[str, Any] | None:
        """Build the ``model_sync`` dict for remote node deployment."""
        from faden_backend.services.llm.artifacts import build_model_sync_payload

        return build_model_sync_payload(model, source=source)


def _remove_tree(path: Path) -> int:
    """Remove *path*, a model's folder in the cache; the bytes freed. Best effort: what is left is logged.

    Since huggingface_hub 2.x a downloaded file lives in the cache's shared store,
    ``<root>/blobs/<xx>/<hash>``, and the model's folder holds a link to it, so
    that two models with the same file keep it once. Removing the folder alone
    left those files behind. The library's own deletion removes the folder, then
    each shared file no other model links to any more.
    """
    from huggingface_hub import DeleteCacheStrategy  # noqa: PLC0415

    shared_dir = (path.parent / "blobs").resolve()
    size = 0
    shared: dict[Path, int] = {}
    for file in path.rglob("*"):
        try:
            if file.is_symlink():
                target = file.resolve()
                if target.is_relative_to(shared_dir) and target.is_file():
                    shared[target] = target.stat().st_size
            elif file.is_file():
                size += file.stat().st_size
        except OSError:
            pass
    try:
        DeleteCacheStrategy(
            expected_freed_size=0,
            blobs=frozenset(),
            refs=frozenset(),
            repos=frozenset({path}),
            snapshots=frozenset(),
            cache_dir=path.parent,
        ).execute()
    except OSError:
        log.warning("Could not remove every file under %s", path, exc_info=True)
    if path.exists():
        log.warning("Could not remove every file under %s", path)
    return size + sum(n for target, n in shared.items() if not target.exists())
