r"""Ray deployment lifecycle orchestrator (Phase 3).

Drives an :class:`~faden_backend.db.models.inference.InferenceDeployment`
toward its desired state by compiling the stored spec into a Ray
``LLMServingArgs`` document (via :mod:`...drivers.ray.compiler`) and running
a *named* Ray Serve application on the environment's head node through the
node agent (via :class:`~...drivers.ray.client.RayClusterClient`).

Lifecycle (observed ``DeploymentPhase``):

    PENDING -> PREPARING -> APPLYING -> RUNNING
                                    \-> DEGRADED
                                    \-> FAILED
    STOPPING -> STOPPED (desired stop converged)
             -> DELETED (desired delete converged)
             -> FAILED  (the application still there after STOP_DEADLINE)

Design constraints (verified against the Phase 2/3 code):

* **No Ray imports.** The backend stays Ray-free; the agent is the only
  component that imports ``ray.serve``.  This module only builds plain
  dictionaries and talks to the node agent through node commands.
* **Named-app semantics.** Every deployment owns a stable app name
  (``faden-<deployment-id>``).  Serve deploys/updates exactly that
  application and leaves other named apps untouched; delete uses
  ``serve.delete(name)``.
* **Strict mutations, best-effort probes.**  RUN/DELETE_SERVE_APP go through
  the client's strict path (a terminal agent failure raises with the real
  cause and is recorded as a FAILED phase).  Status probes are best-effort:
  "not observed" never wedges the reconcile loop.
* **Act vs. Observe gating.**  The orchestrator checks whether the desired
  config hash and generation match the applied state. If already applied and
  healthy, it skips re-deployment and performs status observation only, avoiding
  wasteful rollout cycles.
* **Readiness convergence.**  After a successful run, the orchestrator polls
  the Serve status tier (``GET_RAY_SERVE_STATUS``) for the app's deployment to
  reach RUNNING with >=1 ready replica, then publishes the
  :class:`InferenceEndpoint`.  Readiness is NOT part of the same transaction
  as the mutation: if the probe is merely unobserved, the row stays pending
  and a later pass re-observes.

This module is imported lazily by :class:`~...drivers.ray.driver.RayDriver`
(like ``environment.py``) so importing the driver does not pull the
orchestrator's dependencies at registry time.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import posixpath
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from faden_backend.db.dao.inference_dao import (
    EnvironmentNodeDAO,
    EndpointDAO,
)
from faden_backend.db.models.inference import (
    DeploymentDesiredState,
    DeploymentPhase,
    EndpointStatus,
    EnvironmentDesiredState,
    EnvironmentStatus,
    InferenceDeployment,
    InferenceEnvironment,
    InferenceEnvironmentNode,
)
from faden_backend.db.models.llm import LLMModel
from faden_backend.db.models.node_control import InfraNode, NodeHealthStatus
from faden_backend.services.inference.artifacts import (
    ArtifactReadiness,
    ModelArtifactCoordinator,
)
from faden_backend.services.inference import env_drops
from faden_backend.services.inference.bundles import (
    node_and_bundle_for,
    default_bundle_registry,
    running_mounts,
    runtime_bundle_payload_for,
    translate_host_path_to_container,
)
from faden_backend.services.inference.drivers.ray.logs import (
    START_FAILED,
    EngineFailure,
    engine_root_cause,
)
from faden_backend.services.inference.drivers.ray.client import (
    RayClusterClient,
    RayCommandError,
)
from faden_backend.services.inference.drivers.ray.commands import NodeCommandGateway
from faden_backend.services.inference.drivers.ray.compiler import (
    IMAGE_ENGINE,
    ArtifactResolutionError,
    _sanitize_model_id,
    compile_deployment,
)
from faden_backend.services.inference.drivers.ray.addresses import machine_addresses
from faden_backend.services.inference.drivers.ray.schemas import (
    EnvironmentConfigRefused,
    RayEnvironmentConfig,
    check_environment_config,
    is_loopback,
)
from faden_backend.services import machine_tls
from faden_backend.services.inference import engine_guard
from faden_backend.services.nodes.this_host import in_url
from faden_backend.services.provenance import watermark
from faden_backend.settings import settings

if TYPE_CHECKING:  # pragma: no cover - import-time only
    from faden_backend.services.nodes.service import NodeControlService


def _gateway(node_control: "NodeControlService | NodeCommandGateway") -> NodeCommandGateway:
    if isinstance(node_control, NodeCommandGateway):
        return node_control
    return NodeCommandGateway(node_control)

log = logging.getLogger(__name__)

#: Bind every Serve proxy to all interfaces.  The backend cannot know which
#: node Ray will place a proxy on, so this is the only address that is valid
#: on all of them.
_WILDCARD_BIND = "0.0.0.0"  # noqa: S104 - see _serve_options
_WILDCARD_BINDS = frozenset({_WILDCARD_BIND, "::", ""})

#: Why a cluster's Serve cannot go behind the head's model-TLS proxy
#: (``_DeploymentFacts.model_tls_off``). The console words each reason
#: (``clusters.model_tls.off.<reason>``); these are the deployment's message.
SERVE_LISTENER_REASONS: dict[str, str] = {
    "switched_off": "Model traffic TLS is switched off on this server (FADEN_BACKEND_MACHINE_TLS_ENABLED).",
    "pinned_host": "The cluster pins serve_http_host, which keeps Serve off the model-TLS proxy.",
    "host_path": "Ray runs on the head machine's host, not in the runtime container, so the model-TLS proxy "
    "cannot be put in front of Serve.",
    "agent": "The agent on the head machine cannot run the model-TLS proxy: update it (re-run the install "
    "line on that machine).",
}


class ServeListenerRefusedError(Exception):
    """Serve would listen on the network without the model-TLS proxy, and the cluster does not allow it."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(
            f"{SERVE_LISTENER_REASONS.get(reason, reason)} Serve is not started on the network without it, "
            "unless the cluster allows an open listener (serve_open_listener)."
        )


def model_tls_off_reason(
    *, enabled: bool, pinned_host: str | None, runtime_bundle: Any, supported: bool,
) -> str | None:
    """Why Serve cannot go behind the model-TLS proxy, first reason first; ``None`` when it can."""
    if not enabled:
        return "switched_off"
    if pinned_host:
        return "pinned_host"
    if runtime_bundle is None:
        return "host_path"
    if not supported:
        return "agent"
    return None

# Must match the name the environment manager starts the container under.
_RUNTIME_CONTAINER_NAME = "faden-ray-runtime"

# Readiness poll: how often to re-probe Serve, and the per-pass budget before
# we give up *this pass* and leave the row pending for the next pass.  The
# agent-side load (weights download + engine init) dominates; the reconcile
# loop's 30s cadence re-enters the row until readiness is observed.
_READINESS_POLL_SEC = 5.0
_READINESS_PASS_BUDGET_SEC = 60.0

#: How long a stop may take before it is called failed. Serve deletes an
#: application by stopping its copies, and a big model's engine can take
#: minutes to let go of its GPU; the helper on the machine waits a minute and
#: then reports "not deleted". That was recorded as a failed stop, which left
#: the reconciler's queue -- so the page read Failed until something else
#: looked again, by which time the application was long gone.
STOP_DEADLINE_SEC = 600.0

#: How an apply ends whose outcome nobody saw: the agent's helper exited
#: cleanly and printed nothing (``agent/faden_agent/ray/container.py``,
#: ``run_serve_app``). After a reboot on 23 Dec 2026 the 27B's apply ended so,
#: and Ray served the copy six minutes later while the row read Failed.
_NO_RESULT = "(exit 0): no result from helper"
#: How long such an apply is checked again, never sent again, while the
#: cluster cannot say what it runs: sending it again replaces every copy
#: (``_scale``). Then it reads Failed, as before, until Check now. It also
#: bounds sending it again when the app is missing and each answer is lost.
_UNCONFIRMED_WAIT = timedelta(minutes=20)
#: How long after an apply a "RUNNING" from Serve may still be the earlier
#: version's, when no rollout was seen in between (``_follow_restart``).
_RESTART_TAKE_UP = timedelta(seconds=60)
#: Phases whose copy count is of copies that serve, and those whose count is not.
_SERVING = frozenset({DeploymentPhase.RUNNING.value, DeploymentPhase.DEGRADED.value})
_NOT_SERVING = frozenset({
    DeploymentPhase.FAILED.value, DeploymentPhase.STOPPING.value, DeploymentPhase.STOPPED.value,
})
_UNCONFIRMED_MESSAGE = (
    "The model was sent to the cluster and its answer did not come back. "
    "Checking whether it runs before sending it again."
)
#: Serve's states of an app that runs or is starting what it was given: a
#: failed deployment that Serve runs so is taken over by Check now.
_TAKEN_OVER_STATES = frozenset({"RUNNING", "DEPLOYING"})
#: An apply nobody saw end is taken over in any of Serve's states of an app
#: given it, so readiness judges it as after an apply that answered (a start
#: that failed reads Failed with its cause, and is not sent again).
_UNCONFIRMED_STATES = frozenset({"RUNNING", "DEPLOYING", "UNHEALTHY", "DEPLOY_FAILED"})


def app_name_for(deployment: InferenceDeployment) -> str:
    """Stable, collision-free Ray Serve app name for a deployment.

    The full deployment UUID is used (not the human name, which may collide
    and is mutable) so rename never re-targets the live app.  Ray app names
    allow ``[a-zA-Z0-9_-]``; the UUID hex + hyphens satisfy that directly.
    """
    return f"faden-{deployment.id}"


def _serve_app_entry(status: Any, name: str) -> dict[str, Any] | None:
    """Extract one app's entry from a parsed ``RayServeStatus`` apps map."""
    if status is None:
        return None
    apps = getattr(status, "apps", None) or {}
    app = apps.get(name)
    if not app or not isinstance(app, dict):
        return None
    return app


def _apply_again(entry: dict[str, Any] | None) -> bool:
    """Whether Serve's entry for an applied app means it must be applied again.

    When Serve does not run it, or it failed with no copy that answers. A
    failed change whose earlier copies still answer is degraded, not gone:
    the same settings again would restart those copies too, on every pass,
    until none answers. Saving other settings applies them (``need_apply``).
    """
    if entry is None:
        return True
    return (entry.get("status") or "").upper() == "DEPLOY_FAILED" and _replica_counts(entry)[0] < 1


def _cluster_head(environment: Any) -> str | None:
    """Ray's id for the cluster's live head, from the last cluster observation.

    It changes whenever a head is started again -- a cluster re-formed after
    its head died, a head machine that rebooted -- and a new head starts with
    no Serve applications. Taken from Ray rather than from Fadenstack's own
    bookkeeping so a restart that happened any other way is noticed too.
    """
    observed = getattr(environment, "observed_status_json", None) or {}
    cluster = observed.get("cluster") or {}
    if not cluster.get("alive"):
        return None
    for node in cluster.get("nodes") or []:
        if not isinstance(node, dict) or not node.get("is_head"):
            continue
        if node.get("alive") is False or str(node.get("state", "ALIVE")).upper() not in {"ALIVE", "UP", "ACTIVE"}:
            continue
        return str(node.get("node_id") or "") or None
    return None


def _outcome_unknown(exc: Any) -> bool:
    """Whether a refused RUN_SERVE_APP left its outcome unknown rather than failed (``_NO_RESULT``).

    The helper exited cleanly without saying what Serve did, so serve.run may
    well have taken the app. A helper that exits with an error, or answers
    with one, failed.
    """
    return _NO_RESULT in str(getattr(exc, "detail", "") or "")


def _pending_apply(deployment: InferenceDeployment) -> dict[str, Any] | None:
    """This generation's apply whose outcome is unknown, if one was made (any configuration)."""
    pending = (deployment.observed_status_json or {}).get("unconfirmed_apply")
    if not isinstance(pending, dict) or pending.get("generation") != deployment.generation:
        return None
    return pending


def _unconfirmed_apply(deployment: InferenceDeployment, config_hash: str) -> dict[str, Any] | None:
    """The apply of *config_hash* in this generation whose outcome is unknown, if one was made."""
    pending = _pending_apply(deployment)
    if pending is None or pending.get("config_hash") != config_hash:
        return None
    return pending


def _waited_out(pending: dict[str, Any], field: str = "at") -> bool:
    """Whether *field* of an unconfirmed apply lies over ``_UNCONFIRMED_WAIT`` back (or is unknown)."""
    try:
        at = datetime.fromisoformat(str(pending.get(field)))
    except (TypeError, ValueError):
        return True
    return datetime.now(tz=UTC) - at > _UNCONFIRMED_WAIT


def _verdict_of(doc: Any, app_name: str, states: frozenset[str]) -> tuple[str, dict[str, Any] | None]:
    """What the head's description (DESCRIBE_RAY_CLUSTER) says of *app_name*: see ``_runs_as_compiled``.

    ``("taken", app)`` with the app's entry; otherwise ``("apply", None)`` or
    ``("unknown", None)``.
    """
    if not isinstance(doc, dict) or not doc.get("attached"):
        return "unknown", None
    if any(str(e).startswith("serve:") for e in doc.get("errors") or []):
        return "unknown", None  # Serve's apps could not be listed: absence is not shown
    app = next((a for a in doc.get("apps") or [] if isinstance(a, dict) and a.get("name") == app_name), None)
    if app is None or str(app.get("status") or "").upper() not in states:
        return "apply", None
    check = app.get("verify")
    if not isinstance(check, dict) or check.get("error"):
        return "unknown", None
    return ("taken", app) if check.get("equal") else ("apply", None)


def _no_serve_instance(detail: str | None) -> bool:
    """Whether a Serve probe's error says the cluster has no Serve running.

    That is what a freshly started head answers: the cluster is there and
    reachable, and Serve has simply not been started on it -- an absent
    application, as opposed to a probe that could not see.
    """
    return "no serve instance" in (detail or "").lower()


def _reported_run(deployment: Any) -> dict[str, Any]:
    """What the agent said the last apply did (``last_run``), or the observation's copy.

    ``observation`` is replaced by every pass -- a pass waiting for the copies
    to start records no ``run`` -- so the agent's report is kept on its own
    key when an apply returns. Read from ``observation.run`` only for rows
    written before that.
    """
    observed = getattr(deployment, "observed_status_json", None) or {}
    run = observed.get("last_run")
    if not isinstance(run, dict) or not run:
        run = (observed.get("observation") or {}).get("run") or {}
    return run if isinstance(run, dict) else {}


def shape_hash(llm_serving_args: dict[str, Any]) -> str:
    """The compiled config's hash with each model's copy count left out.

    Two configs of the same shape differ in how many copies run and nothing
    else -- a change Serve can make without restarting a copy (``_scale``).
    """
    shape = json.loads(json.dumps(llm_serving_args))
    for config in _model_configs(shape):
        if isinstance(config, dict) and isinstance(config.get("deployment_config"), dict):
            config["deployment_config"].pop("num_replicas", None)
    return hashlib.sha256(json.dumps(shape, sort_keys=True).encode()).hexdigest()


def _model_configs(llm_serving_args: dict[str, Any]) -> list[Any]:
    """The compiled models: Serve LLM's ``llm_configs``, or a picture model's ``image_configs``."""
    return list(llm_serving_args.get("llm_configs") or llm_serving_args.get("image_configs") or [])


def _fixed_count(llm_serving_args: dict[str, Any]) -> int | None:
    """The one model's fixed copy count, or ``None`` (autoscaled, or not one model)."""
    configs = _model_configs(llm_serving_args)
    if len(configs) != 1 or not isinstance(configs[0], dict):
        return None
    deployment = configs[0].get("deployment_config") or {}
    count = deployment.get("num_replicas")
    if deployment.get("autoscaling_config") is not None:
        return None
    return count if isinstance(count, int) and not isinstance(count, bool) else None


def _reported_route_prefix(deployment: Any) -> str | None:
    """The route prefix the agent said it mounted the app on, if it said.

    Recorded in ``observed_status.observation.run`` by the apply step.  An
    older agent that reports none leaves this ``None`` and the caller falls
    back to the documented convention.
    """
    run = _reported_run(deployment)
    prefix = run.get("route_prefix")
    if not isinstance(prefix, str) or not prefix.startswith("/"):
        return None
    # "/" means the app is at the root; the endpoint path is appended as-is.
    return "" if prefix == "/" else prefix.rstrip("/")


def _applied_at(deployment: InferenceDeployment) -> datetime | None:
    """When this deployment's application was last handed to Serve (``applied_at``)."""
    raw = (deployment.observed_status_json or {}).get("applied_at")
    try:
        return datetime.fromisoformat(raw) if raw else None
    except (TypeError, ValueError):
        return None


def _served_since_applied(deployment: InferenceDeployment) -> bool:
    """Whether a copy of the version last handed to Serve has served (``served_at``).

    A copy of such a version that fails later -- a drain moving it, a machine
    out of memory -- is no failed start of that version: Serve starts it again.
    """
    raw = (deployment.observed_status_json or {}).get("served_at")
    try:
        served = datetime.fromisoformat(raw) if raw else None
    except (TypeError, ValueError):
        return False
    applied = _applied_at(deployment)
    return served is not None and (applied is None or served >= applied)


def _note_served(deployment: InferenceDeployment, ready: int, app_status: str) -> None:
    """Record that the version last handed to Serve serves, the first time a copy of it does.

    Only once Serve says the app runs (``RUNNING``): while it rolls out a
    new version (``DEPLOYING``), the old version's copies count as ready.
    """
    if app_status == "RUNNING" and ready >= 1 and not _served_since_applied(deployment):
        # From now on a copy that fails is restarted by Serve, never stopped
        # as a failed start (``_observe_serving``).
        deployment.observed_status_json = {
            **(deployment.observed_status_json or {}), "served_at": datetime.now(tz=UTC).isoformat(),
        }


def _restarting(deployment: InferenceDeployment) -> bool:
    """Whether Serve replaces the copies of a model that served, for this generation's apply (``restart``).

    Every apply replaces every copy (``_scale``). While it does, the copies
    that answer may be the earlier version's: they serve, but they are no
    sign that the new settings run.
    """
    mark = (deployment.observed_status_json or {}).get("restart")
    return isinstance(mark, dict) and mark.get("generation") == deployment.generation


def _follow_restart(deployment: InferenceDeployment, ready: int, app_status: str) -> bool:
    """Whether Serve still replaces the copies (``_restarting``), the mark dropped once it is done.

    Done when Serve runs the new version or gave up on it. A "RUNNING" or
    "DEPLOY_FAILED" may still be the earlier version's right after the apply,
    so it counts once the rollout was seen (a status in between, or no copy
    up) or ``_RESTART_TAKE_UP`` has passed. Only then is a serving copy taken
    as the new version's (``_note_served``).
    """
    restarting = _restarting(deployment)
    if restarting:
        observed = dict(deployment.observed_status_json or {})
        mark = dict(observed["restart"])
        if app_status in ("DEPLOYING", "UNHEALTHY") or (app_status and ready < 1):
            mark["rolling"] = True
        applied_at = _applied_at(deployment)
        taken_up = bool(mark.get("rolling")) or (
            applied_at is None or datetime.now(tz=UTC) - applied_at > _RESTART_TAKE_UP
        )
        if taken_up and app_status in ("RUNNING", "DEPLOY_FAILED"):
            observed.pop("restart", None)
            restarting = False
        else:
            observed["restart"] = mark
        deployment.observed_status_json = observed
    if not restarting:
        _note_served(deployment, ready, app_status)
    return restarting


def _may_scale_to_zero(spec_data: dict[str, Any] | None) -> bool:
    """Whether Serve may take the model down to no copy while it is idle (autoscaled, minimum 0).

    Its requests are what start a copy again, so it stays routed at 0 copies.
    """
    autoscale = ((spec_data or {}).get("scale") or {}).get("autoscale") or {}
    return autoscale.get("min_replicas") == 0


def _waiting_message(failure: EngineFailure | None, reason: str | None) -> tuple[str | None, bool]:
    """What a pass says while no copy serves yet, and whether Ray is trying a failed start again."""
    if failure is None or not failure.start_failed:
        return reason, False
    if failure.own_cause:
        return f"A start failed: {failure.cause}. Ray is trying again.", True
    # Not the start's own traceback: the engine's last error may be a request's.
    return "A start failed. Ray is trying again.", True


async def _failure_with_cause(
    app: dict[str, Any] | None, app_name: str, after: datetime | None = None,
) -> str:
    """Serve's reason, after the engine's own when there is one.

    A replica whose engine failed to start reads, from Serve, "Engine core
    initialization failed. See root cause above" -- and the root cause is
    only in the engine's output: ``ValueError: There is no module or
    parameter named 'ngram_embedding.weight_scale'`` for Qwen3.8 on vLLM
    0.29. Read from Loki (``logs.engine_root_cause``), it goes first.
    """
    detail = _failure_detail(app)
    failure = await engine_root_cause(app_name, after=after)
    if failure is None:
        return detail
    if not failure.own_cause:
        # Not a start's own traceback: it may be a request's error.
        return f"{detail} (the engine's last error: {failure.cause})"
    return f"{failure.cause}. Serve: {detail}"


def _failure_detail(app: dict[str, Any] | None, *, limit: int = 600) -> str:
    """The reason an application failed, in the operator's status message.

    Ray puts the useful text on the *deployment* inside the application, not
    on the application itself, whose ``message`` is usually empty.  Reading
    only the outer one produced "application DEPLOY_FAILED:" with nothing
    after the colon -- a failure with no reason, for a problem whose reason
    was sitting one level down:

        ValueError: Free memory on device cuda:0 (109.83/121.69 GiB) on
        startup is less than desired GPU memory utilization (0.92, ...)
    """
    if not app:
        return ""
    outer = str(app.get("message") or "").strip()
    inner = ""
    for entry in (app.get("deployments") or {}).values():
        if not isinstance(entry, dict):
            continue
        text = str(entry.get("message") or "").strip()
        if text and (entry.get("status") or "").upper() in ("DEPLOY_FAILED", "UNHEALTHY"):
            inner = text
            break
        if text and not inner:
            inner = text
    detail = inner or outer
    cause = _traceback_cause(detail)
    if cause is not None:
        # A replica that failed to start: Ray's first line is only "failed to
        # start 3 times in a row ... Error:", then frames, and the reason is
        # the traceback's *last* exception line. Cut at the limit, the message
        # ended in "return self. ..." and never reached "Cannot find an
        # appropriate cached snapshot folder" -- the one line that mattered.
        headline = detail.splitlines()[0].strip()
        if headline.endswith("Error:"):
            headline = headline[: -len("Error:")].rstrip()
        detail = f"{headline} {cause}" if cause not in headline else headline
    if len(detail) > limit:
        detail = detail[:limit].rstrip() + " ..."
    return detail


_EXCEPTION_LINE = re.compile(r"^\s*((?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*(?:Error|Exception|Exit|Timeout)\w*)(?:\([^)]*\))?: (\S.*)$")


def _traceback_cause(text: str) -> str | None:
    """The last exception line of a traceback in *text*, or None when there is none."""
    if "Traceback" not in text and '\n  File "' not in text:
        return None
    for line in reversed(text.splitlines()):
        match = _EXCEPTION_LINE.match(line)
        if match:
            return f"{match.group(1)}: {match.group(2).strip()}"
    return None


#: Serve's message, from the first failure on, for a copy that died while it was set up.
_SETUP_FAILED = "failed to start with exception"


def _setup_failure(app: dict[str, Any] | None) -> str | None:
    """Why a copy of *app* died while Serve set it up, as Serve says while it retries.

    "A replica failed to start with exception. Retrying 2 more time(s).
    Error: <traceback>" sits on the model deployment from the first failure.
    A copy that never reached its engine -- a setting vLLM cannot take --
    leaves nothing in the engine's log, so this is where it is seen. An engine
    that did start and fail reads the same here, with only "Engine core
    initialization failed" for a cause; that one is left to the engine's log
    (``engine_root_cause``), which names the real one.
    """
    if not app:
        return None
    for entry in _model_server_deployments(app).values():
        text = str((entry or {}).get("message") or "") if isinstance(entry, dict) else ""
        if _SETUP_FAILED not in text:
            continue
        cause = _traceback_cause(text)
        if cause is None:
            last = [line.strip() for line in text.split("Error:", 1)[-1].splitlines() if line.strip()]
            cause = last[-1] if last else None
        if cause and not START_FAILED.search(cause):
            return cause
    return None


def _model_server_deployments(app: dict[str, Any]) -> dict[str, Any]:
    """The app's model-serving deployments (the ``OpenAiIngress`` excluded).

    ``build_openai_app`` creates one ``LLMServer:<model>`` deployment per
    model plus one ingress deployment; only the former are model replicas.
    A picture model's app is its one ``ImageServer:<model>`` deployment.
    """
    deployments = app.get("deployments") or {}
    servers = {k: v for k, v in deployments.items() if str(k).startswith(("LLMServer", "ImageServer"))}
    if not servers:  # naming changed upstream: fall back to "not the ingress"
        servers = {k: v for k, v in deployments.items() if "Ingress" not in str(k)}
    return servers


def _replica_counts(app: dict[str, Any]) -> tuple[int, int]:
    """(ready, total) model replicas of *app*."""
    ready = total = 0
    for dep in _model_server_deployments(app).values():
        dep_ready = int(dep.get("num_replicas_ready") or 0)
        ready += dep_ready
        total += dep_ready + int(dep.get("num_replicas_pending") or 0)
    return ready, total


def _app_deployment_readiness(app: dict[str, Any], *, want_active: bool) -> tuple[bool, str | None]:
    """Decide whether a named app's deployment has converged.

    Returns ``(converged, reason)``.  ``converged`` is True when:

    * ``want_active`` and the app is RUNNING with >=1 ready model replica; or
    * not ``want_active`` and the app is absent (deleted) or RUNNING with
      zero ready model replicas (scaled to zero).

    Ray's ``ApplicationStatus`` is the app-level signal; the per-deployment
    status + ``replica_states`` (flattened by the agent into
    ``num_replicas_ready``) is the replica-level signal.  The ingress
    deployment is never counted as a model replica.
    """
    status = (app.get("status") or "").upper()
    message = app.get("message")
    ready, _total = _replica_counts(app)

    if want_active:
        if status != "RUNNING":
            # DEPLOYING / DEPLOY_FAILED / UNHEALTHY / DELETING / ...
            detail = message or _failure_detail(app) or ""
            if status == "DEPLOYING" and not detail:
                return False, "Starting the first copy."
            return False, f"Ray reports the application {status or 'UNKNOWN'}{': ' + detail if detail else ''}."
        if ready < 1:
            dep_messages = [
                f"{name}={(dep.get('status') or '').upper()} {dep.get('message', '')}".strip()
                for name, dep in _model_server_deployments(app).items()
            ]
            detail = "; ".join(m for m in dep_messages if m) or "no ready replicas yet"
            return False, f"waiting for ready replicas: {detail}"
        return True, f"Serving on {_plural(ready, 'copy')}."

    # want_active is False: converged when the app is gone or has no replicas.
    if not (app.get("deployments") or {}):
        return True, f"application {status or 'absent'}"
    if ready == 0:
        return True, "scaled to zero"
    return False, f"application still {status or 'active'} with {ready} ready replica(s)"


def _copies_wanted(spec_data: dict[str, Any] | None) -> tuple[int, bool]:
    """(copies asked for, autoscaled?) from a deployment spec."""
    scale = (spec_data or {}).get("scale") or {}
    autoscale = scale.get("autoscale")
    if autoscale:
        return int(autoscale.get("min_replicas") or 1), True
    return int(scale.get("replicas") or 1), False


def _gpus_per_copy(spec_data: dict[str, Any] | None) -> float:
    replica = (((spec_data or {}).get("resources") or {}).get("replica")) or {}
    try:
        return float(replica.get("gpus", 1) or 0)
    except (TypeError, ValueError):
        return 1.0


def _settled(app: dict[str, Any], ready: int, wanted: int, *, autoscaled: bool) -> bool:
    """Has the app reached the number of copies asked for?"""
    if (app.get("status") or "").upper() != "RUNNING":
        return False
    return ready >= wanted if autoscaled else ready == wanted


def _plural(n: int | float, word: str) -> str:
    if n == 1:
        return f"{n} {word}"
    return f"{n} {word[:-1]}ies" if word.endswith("y") else f"{n} {word}s"


def _scaling_message(
    *,
    ready: int,
    wanted: int,
    autoscaled: bool,
    gpus_per_copy: float,
    cluster_gpus: float,
    app: dict[str, Any] | None,
) -> str:
    """What a deployment that is serving, but not yet at its count, says.

    It used to say "app application DEPLOYING:" -- the application's status
    with its empty message, prefixed twice -- while the page showed "Starting"
    for a model that was serving throughout. Asked for more copies than the
    cluster has accelerators, it said the same thing forever.
    """
    if autoscaled:
        return f"Serving on {_plural(ready, 'copy')}; scaling toward at least {wanted}."
    if ready > wanted:
        return f"Serving on {_plural(ready, 'copy')}; stopping {ready - wanted} to reach {wanted}."
    missing = wanted - ready
    if missing <= 0:
        # The count is reached; Ray is still settling (a copy it stopped, or
        # its own status not yet back to RUNNING).
        return f"Serving on {_plural(ready, 'copy')}; finishing the change."
    if gpus_per_copy > 0 and cluster_gpus > 0 and wanted * gpus_per_copy > cluster_gpus:
        fits = int(cluster_gpus // gpus_per_copy)
        each = _plural(int(gpus_per_copy) if gpus_per_copy.is_integer() else gpus_per_copy, "accelerator")
        return (
            f"Serving on {ready} of {wanted} copies. {wanted - fits} cannot start: each copy "
            f"needs {each}, and this cluster has {int(cluster_gpus)}, so {fits} fit. "
            f"Scale to {fits}, or add a machine to the cluster."
        )
    message = f"Serving on {ready} of {wanted} copies; {missing} more starting."
    stuck = [
        str(dep.get("message") or "").strip()
        for dep in _model_server_deployments(app or {}).values()
        if "to be scheduled" in str(dep.get("message") or "")
    ]
    if stuck:
        message += (
            " Ray has not found room for it yet -- another deployment may be using the "
            "accelerators it needs."
        )
    return message


@dataclass
class _DeploymentFacts:
    """Resolved inputs for one reconcile pass (all None on failure)."""

    app_name: str
    environment: InferenceEnvironment | None = None
    head_node_id: uuid.UUID | None = None
    head_host: str | None = None
    model: LLMModel | None = None
    model_source: str | None = None
    hf_repo_id: str | None = None
    hf_revision: str | None = None
    availability_root_path: str | None = None
    artifact_readiness: ArtifactReadiness | None = None
    artifact_root_path: str | None = None
    spec_data: dict[str, Any] | None = None
    total_replicas: int = 0
    #: The runtime bundle certified for the *head* node, and its rendered
    #: launch contract.  Both are per-machine facts: on a cluster spanning
    #: two platforms the image differs by node even though the container
    #: name does not.  ``None`` means the head runs Ray on the host.
    runtime_bundle: Any = None
    runtime_bundle_payload: dict[str, Any] | None = None
    #: The composed mount table -- the bundle's, plus the head node's own
    #: paths.  What the container will actually be started with.
    runtime_mounts: list[Any] = field(default_factory=list)
    #: Why the machines' copies cannot be given one model path: they sit at
    #: different paths inside the runtime containers, or a container cannot see
    #: one. Copying again changes neither, so the gate says it instead of waiting.
    artifact_layout_blockers: list[str] = field(default_factory=list)
    #: Serve goes behind the head's model-TLS proxy: the machine CA is on and
    #: the head's agent can run the proxy (``services/machine_tls``).
    model_tls: bool = False
    #: Why not, when ``model_tls`` is off (``SERVE_LISTENER_REASONS``).
    model_tls_off: str | None = None
    #: Ray's resource for the machine every copy is pinned to
    #: (``resources.replica.machine``), ``node:<address>``.
    node_resource: str | None = None
    #: The cluster pins a ``serve_http_host`` that is not loopback or one of its
    #: machines' addresses (saved before the API refused it): it is not used.
    serve_host_refused: bool = False


@dataclass
class _ResolveError:
    detail: str
    failed: bool = True  # False => transient (wait for a later pass)


class RayDeploymentManager:
    """Drives an InferenceDeployment toward its desired state via node commands."""

    def __init__(self) -> None:
        # Stateless: the NodeControlService is handed in per pass so a single
        # instance can be reused across sessions/deployments (mirrors
        # ``RayEnvironmentManager``).
        pass

    # ------------------------------------------------------------------
    # Public entry point (reconcile seam)
    # ------------------------------------------------------------------

    async def reconcile_deployment(
        self,
        session: Any,
        deployment: InferenceDeployment,
        *,
        node_control: "NodeControlService | None" = None,
    ) -> None:
        """Drive *deployment* toward its desired state.

        Mutates *session* (command rows + observed state) but does not commit —
        the caller owns the transaction boundary.  Every terminal outcome is
        recorded via ``set_observed`` so the row is honest and the
        pending-observation predicate behaves.
        """
        log.info(
            "Reconciling Ray deployment %s desired=%s phase=%s",
            deployment.id, deployment.desired_state, deployment.phase,
        )
        if node_control is None:
            # Honest no-op: nothing was observed live, so the row must stay
            # in the pending-observation queue (do NOT stamp observed_generation).
            self._observe(
                deployment, DeploymentPhase.PENDING,
                "node control service unavailable; no live action taken", False,
                observed={"reconciled": False, "reason": "no node control"},
                mark_observed=False,
            )
            return

        # Desired stopped/deleted: converge by deleting the named app. Before
        # the full resolve, which needs the model, the spec and the runtime's
        # picture support -- none of which a teardown uses. A deleted model
        # or a spec that no longer validates used to fail the deployment
        # here, and the application it had started ran on with nothing left
        # to stop it.
        if deployment.desired_state in (
            DeploymentDesiredState.STOPPED.value,
            DeploymentDesiredState.DELETED.value,
        ):
            await self._reconcile_absent(session, deployment, node_control)
            return

        facts = await self._resolve(session, deployment)

        # Unresolvable inputs are terminal for the active path.
        if isinstance(facts, _ResolveError):
            failed = facts.failed
            phase = DeploymentPhase.FAILED if failed else DeploymentPhase.PENDING
            self._observe(
                deployment, phase, facts.detail, False,
                observed={"reconciled": not failed, "reason": facts.detail},
                # Transient PENDING (e.g. no head yet) must stay in the
                # pending-observation queue; only terminal FAILED is observed.
                mark_observed=failed,
            )
            return

        app_name = facts.app_name

        # ------------------------------------------------------------------
        # Desired ACTIVE
        # ------------------------------------------------------------------

        # 3'. Not on a cluster that is meant to be stopped. Its status lags the
        # operator: it reads "ready" until its teardown has had its turn in the
        # pass, and applying in between started models on a cluster that was
        # being stopped -- two applies of 75 s each after a Stop, which the
        # Stop then waited out. Whatever the model was doing, it now waits for
        # its cluster, routed nowhere, and starts again with it; "degraded"
        # stays for a cluster that is meant to run and does not.
        if not await self._cluster_wanted(session, facts.environment):
            name = getattr(facts.environment, "name", None) or "its cluster"
            self._observe(
                deployment, DeploymentPhase.PENDING,
                f"Waiting for its cluster: {name} is stopped. The model starts again with it.", False,
                observed={"reconciled": False, "reason": "cluster stopped", "app": app_name},
                # Observed: the wait is the answer, and leaving the generation
                # behind read "checking now" for as long as the cluster was
                # stopped. PENDING keeps the row in the queue on its own.
                ready_replicas=0,
                total_replicas=_copies_wanted(facts.spec_data)[0],
            )
            return

        # 3. Gate on the environment (head must exist).
        if facts.head_node_id is None:
            self._observe(
                deployment, DeploymentPhase.PENDING,
                "no head node bound to environment; waiting", False,
                observed={"reconciled": False, "reason": "no head"},
            )
            return

        # 3b. Gate on environment readiness (F40): a deployment never acts on
        # a cluster that is not up — that would fail RUN_SERVE_APP and park
        # the deployment in FAILED.  Stay PENDING (unobserved) and re-check.
        env_status = getattr(facts.environment, "status", None)
        if env_status != EnvironmentStatus.READY:
            if deployment.phase in (DeploymentPhase.RUNNING.value, DeploymentPhase.DEGRADED.value):
                # It was serving. Nothing is applied to a cluster that is not
                # up, but what is still serving is worth saying -- and what is
                # not has to stop being routed to.
                await self._observe_on_unready_cluster(session, deployment, facts, node_control)
                return
            self._observe(
                deployment, DeploymentPhase.PENDING,
                f"environment not ready ({env_status}); waiting", False,
                observed={"reconciled": False, "reason": "environment not ready"},
                mark_observed=False,
            )
            return

        # 3a. Already applied at this generation: this pass is a look, not a
        # deploy. Nothing below is recomputed for it -- the compiled config
        # depends on where the model is, and "where" wobbles: a pass that ran
        # while the agents were reconnecting read the model as not on the
        # machines, compiled the remote source instead of the local copy, saw
        # a new config hash, and re-applied -- restarting a model that was
        # serving perfectly well. It is re-applied only when it is gone.
        observed_json = deployment.observed_status_json or {}
        applied_hash = observed_json.get("applied_config_hash")
        if (
            applied_hash
            and observed_json.get("applied_generation") == deployment.generation
            and deployment.phase in (DeploymentPhase.RUNNING.value, DeploymentPhase.DEGRADED.value)
        ):
            client = self._client_for(node_control)
            if not await self._gone(client, deployment, facts):
                await self._copy_to_new_members(session, facts, node_control)
                cached = observed_json.get("observation", {}).get(
                    "run", {"app": app_name, "deployed": True, "cached": True}
                )
                await self._observe_serving(
                    session, deployment, facts, client,
                    config_hash=applied_hash, run_result=cached, observing=True,
                )
                return

        # 3b'. Not while a machine is away. Where the model lives is read from
        # the members that are connected, so with one reconnecting it reads
        # as absent there: the config compiled to the remote source instead
        # of the local copy and was applied -- twice on the DGX pair, across
        # two backend restarts. A reconnect takes seconds; wait for it.
        away = await self._members_away(session, facts.environment)
        if away:
            phase = (
                DeploymentPhase(deployment.phase)
                if deployment.phase in (DeploymentPhase.RUNNING.value, DeploymentPhase.DEGRADED.value)
                else DeploymentPhase.PENDING
            )
            self._observe(
                deployment, phase,
                f"Waiting for {', '.join(away)} to reconnect before applying.", False,
                observed={"reconciled": False, "reason": "member offline"},
                mark_observed=False,
            )
            return

        # 2. Plan (compile the spec into a LLMServingArgs document), with the
        # text watermark's key version it was applied with: a newer one is
        # taken only when it is applied again anyway (step 4).
        applied_mark = (deployment.observed_status_json or {}).get("applied_watermark")
        pinned = applied_mark.get("key_version") if isinstance(applied_mark, dict) else None
        try:
            llm_serving_args = self._compile(facts, watermark_version=pinned)
        except ArtifactResolutionError as exc:
            self._observe(
                deployment, DeploymentPhase.FAILED, f"artifact resolution failed: {exc}",
                False, observed={"reconciled": False, "reason": "resolve-artifact"},
            )
            return
        except ValueError as exc:
            self._observe(
                deployment, DeploymentPhase.FAILED, f"unsupported spec for Ray: {exc}",
                False, observed={"reconciled": False, "reason": "compile"},
            )
            return
        except Exception as exc:  # noqa: BLE001 - any compile failure is a FAILED phase
            self._observe(
                deployment, DeploymentPhase.FAILED, f"compile failed: {exc}",
                False, observed={"reconciled": False, "reason": "compile"},
            )
            return

        # 3c. Preparation gate (WI-5): Gate on artifact readiness across environment nodes
        readiness = facts.artifact_readiness
        artifacts_cfg = (facts.environment.config_json or {}).get("artifacts") or {}

        # The runtime bundle is air-gapped by construction: the Phase 4B
        # contract forbids this path from touching Hugging Face or NGC, and
        # the certified image carries ``HF_HUB_OFFLINE=1`` to enforce it.  So
        # "fall back to remote source" was never something the architecture
        # offers -- it only deferred the failure into Ray, which reported it
        # four minutes later as
        #
        #     Failed to create vLLM engine config: Cannot find an appropriate
        #     cached snapshot folder for the specified revision
        #
        # while the precise reason ("model_sync payload with files is
        # required") had been sitting in artifact readiness the whole time.
        #
        # So a remote fetch is now opt-in rather than assumed.  ``offline_only``
        # is still honoured for anything that sets it.
        allow_remote_fetch = bool(artifacts_cfg.get("allow_remote_fetch", False))
        offline_only = bool(artifacts_cfg.get("offline_only", False))

        # A deployment that loads from a path on the machines says the files
        # are there: there is nothing to copy, and the coordinator must not
        # start copying a model over the one a running engine is reading
        # (a taken-over deployment is one, see takeover.py).
        local_path = ((facts.spec_data or {}).get("artifacts") or {}).get("source") == "local_path"
        if readiness is not None and not readiness.all_ready and not local_path:
            # Evidence that a sync was *attempted and failed*.  That is the
            # case which used to slip through: readiness already knew exactly
            # why ("model_sync payload with files is required"), and we
            # deployed anyway.
            #
            # Deliberately narrower than "not all_ready".  A model with no
            # artifact record at all is not evidence of anything -- the node
            # may already hold it in its own Hugging Face cache, which is a
            # supported way to run -- so that case still proceeds and lets the
            # engine be the judge.
            has_hard_blockers = bool(readiness.failed_node_ids)
            # A missing server-side manifest is weaker -- it means we have not
            # recorded one, not that the model is absent -- so it only decides
            # the question when the operator has declared the environment
            # offline-only.
            no_manifest = offline_only and readiness.manifest_sha256 is None
            cannot_reach_offline = (
                has_hard_blockers and not allow_remote_fetch
            ) or no_manifest
            retry_later = False
            if cannot_reach_offline and has_hard_blockers and not no_manifest:
                # A failed copy is not a broken machine: the stream carrying it
                # may simply have dropped. Let the coordinator retry the ones
                # past their backoff before calling the deployment failed --
                # stopping here for good left a model hosted from the
                # marketplace failed until someone pressed "sync again".
                retry = await ModelArtifactCoordinator(session, gateway=_gateway(node_control)).ensure(
                    model=facts.model, environment=facts.environment, fetch_to_server=False,
                )
                if retry.waiting_on:
                    # The server's copy is still arriving (or its interrupted
                    # download was just resumed): the copies that failed were
                    # of a model that was not all there. Nothing is wrong
                    # now -- say what is being waited on, not "failed".
                    facts.artifact_readiness = retry
                    self._observe(
                        deployment,
                        DeploymentPhase.PREPARING,
                        retry.waiting_on,
                        False,
                        observed={
                            "reconciled": False,
                            "reason": "model_downloading_to_server",
                            "failed_node_ids": retry.failed_node_ids,
                        },
                        mark_observed=False,
                    )
                    return
                still_failed = [n for n in retry.failed_node_ids if not await self._retry_issued(session, facts, n)]
                # The failed nodes' own blockers were already there; anything
                # ``ensure`` added (no copy to send, the re-issue failing) is new.
                new_blockers = [b for b in retry.blockers if b not in readiness.blockers]
                if not still_failed and not new_blockers:
                    facts.artifact_readiness = retry
                    self._observe(
                        deployment,
                        DeploymentPhase.PREPARING,
                        "Copying the model to the machines again after a failed attempt.",
                        False,
                        observed={
                            "reconciled": False,
                            "reason": "preparing_artifacts",
                            "retried_node_ids": retry.failed_node_ids,
                        },
                        mark_observed=False,
                    )
                    return
                # Inside its backoff, nothing new in the way: fail for now,
                # but stay in the reconcile queue so a later pass retries it.
                retry_later = not new_blockers
            if cannot_reach_offline:
                blockers = list(readiness.blockers)
                if readiness.manifest_sha256 is None and not blockers:
                    blockers.append(
                        f"No local manifest or cache directory found on server for model {facts.hf_repo_id or (facts.model.id if facts.model else 'unknown')}"
                    )
                blocker_msg = "; ".join(blockers) if blockers else f"Model sync failed on nodes: {', '.join(readiness.failed_node_ids)}"
                from faden_backend.services.inference import machine_downloads  # noqa: PLC0415

                on_machines = machine_downloads.enabled(facts.environment)
                self._observe(
                    deployment,
                    DeploymentPhase.FAILED,
                    # Say what is wrong in the operator's terms and name the
                    # node, rather than making them read a Ray traceback.
                    (
                        f"The machines could not download the model from Hugging Face: {blocker_msg}"
                        if on_machines
                        else f"The model is not on every machine yet, and this runtime cannot download it: {blocker_msg}"
                    )
                    + (
                        (" The download is tried again in a few minutes." if on_machines
                         else " The copy is tried again in a few minutes.")
                        if retry_later else ""
                    ),
                    False,
                    observed={
                        "reconciled": False,
                        "reason": "artifact_blocked",
                        "blockers": blockers,
                        "failed_node_ids": readiness.failed_node_ids,
                        "retry_later": retry_later,
                    },
                    mark_observed=not retry_later,
                )
                return

            # Always give the coordinator a chance to act.  It self-throttles:
            # in-flight syncs are left alone and a failed node is only retried
            # after a backoff.  Short-circuiting on the first failure meant a
            # transient error permanently disabled local artifacts for this
            # deployment, because this branch then never called ``ensure``
            # again.
            gateway = _gateway(node_control)
            coordinator = ModelArtifactCoordinator(session, gateway=gateway)
            # A model this server lacks is fetched here, then copied to the
            # machines -- the only way it reaches them: SYNC_MODEL carries
            # files from this server, and the runtime is air-gapped (above).
            # Only an environment that lets the engine download
            # (``allow_remote_fetch``) is left to fetch it itself.
            #
            # This used to fetch only a model already downloading here. Any
            # other model with no copy on this server "fell back to remote
            # source", and Ray failed it three times with "Cannot find an
            # appropriate cached snapshot folder": on the release VM, a model
            # whose catalogue entry a takeover had added, while the wizard
            # said the server kept it.
            #
            # Not for a model that serves already: whatever it loads from, it
            # is running, and a health check must neither start a download
            # for it nor turn it back to "preparing".
            serving = deployment.phase in (DeploymentPhase.RUNNING.value, DeploymentPhase.DEGRADED.value)
            server_only = offline_only or (not allow_remote_fetch and not serving)
            # Keep what ``ensure`` decided. It is the call that knows whether a
            # sync could actually be issued, and it refuses with a sentence
            # naming the model and the directory it looked in -- "this server
            # has no local copy to send". Discarding it and reporting the
            # readiness from before the attempt left a deployment sitting on
            # "Copying the model" for as long as anyone was willing to watch,
            # with nothing ever copying and nothing saying so.
            readiness = await coordinator.ensure(
                model=facts.model,
                environment=facts.environment,
                fetch_to_server=server_only,
            )
            facts.artifact_readiness = readiness

            if facts.artifact_layout_blockers:
                # Copies the machines hold at different container paths, or
                # that a container cannot see: copying again changes neither.
                # ``ensure``'s fresh readiness knows nothing of that, so this
                # pass used to say "Artifacts syncing" for good, with the reason
                # in neither the API nor the console. Nor is it a case for the
                # remote fallback below: a serving model would be applied again
                # without its local copies.
                self._observe(
                    deployment,
                    DeploymentPhase.PREPARING,
                    "; ".join(facts.artifact_layout_blockers),
                    False,
                    observed={
                        "reconciled": False,
                        "reason": "artifact_layout",
                        "blockers": list(facts.artifact_layout_blockers),
                    },
                    mark_observed=False,
                )
                return

            cannot_reach = bool(readiness.failed_node_ids or readiness.blockers)

            if server_only and readiness.blockers:
                # Server-only: nothing else is going to fetch this model, so
                # the coordinator's refusal is the end of the road and the
                # operator needs to read it. With remote fetch allowed the
                # same refusal is not fatal -- the node downloads the model
                # itself -- and it falls through to that path below.
                self._observe(
                    deployment,
                    DeploymentPhase.FAILED,
                    f"The model cannot be sent to the cluster and this "
                    f"environment may not download it: "
                    f"{'; '.join(readiness.blockers)}",
                    False,
                    observed={
                        "reconciled": False,
                        "reason": "artifact_unavailable",
                        "blockers": readiness.blockers,
                    },
                    mark_observed=True,
                )
                return

            if not server_only and cannot_reach:
                log.info(
                    "Local artifact sync cannot be reached (%s); falling back to remote source for deployment %s",
                    readiness.blockers or readiness.failed_node_ids,
                    deployment.id,
                )
            else:

                obs_data: dict[str, Any] = {
                    "reconciled": False,
                    "reason": "preparing_artifacts",
                    "ready_node_ids": readiness.ready_node_ids,
                    "pending_node_ids": readiness.pending_node_ids,
                }
                if not server_only:
                    obs_data["remote_fallback_available"] = True

                if readiness.waiting_on:
                    obs_data["reason"] = "model_downloading_to_server"
                self._observe(
                    deployment,
                    DeploymentPhase.PREPARING,
                    # Say what is actually being waited on. "Artifacts
                    # syncing" while the server was still downloading the
                    # model described a copy that had not started.
                    readiness.waiting_on
                    or "Artifacts syncing across environment members; waiting for readiness",
                    False,
                    observed=obs_data,
                    mark_observed=False,
                )
                return

        client = self._client_for(node_control)

        # 4. Apply only when needed (act vs. observe): the config changed, the
        # last apply failed, or the app is missing from the cluster (e.g. the
        # cluster restarted).  Re-running an unchanged app restarts replicas.
        config_hash = hashlib.sha256(
            json.dumps(llm_serving_args, sort_keys=True).encode()
        ).hexdigest()
        applied_hash = (deployment.observed_status_json or {}).get("applied_config_hash")
        # PREPARING is deliberately NOT a trigger here.  When artifact
        # preparation changes what gets deployed it changes the resolved model
        # path, which changes ``config_hash`` and triggers an apply on its own.
        # Treating the phase itself as a trigger meant any excursion through
        # PREPARING on a *running* deployment (a node joining the environment,
        # a STALE digest) re-ran ``serve.run`` with an identical config and
        # restarted every replica for nothing.
        current_head = _cluster_head(facts.environment)
        applied_head = (deployment.observed_status_json or {}).get("applied_head")
        head_moved = bool(applied_head and current_head and applied_head != current_head)
        pending = _pending_apply(deployment)
        need_apply = (
            (applied_hash != config_hash)
            or (deployment.phase == DeploymentPhase.FAILED.value)
            # The cluster's head was started again since this was applied --
            # re-formed after it died, or its machine rebooted -- and a new
            # head starts with no Serve applications at all.
            or head_moved
            # An apply nobody saw end is settled below, never by readiness:
            # the applied hash may already match (a failed start recorded
            # it), and the last run's output is not this one's.
            or pending is not None
        )
        config_shape = shape_hash(llm_serving_args)
        if (
            need_apply
            and applied_hash
            and not head_moved
            and pending is None
            and deployment.phase != DeploymentPhase.FAILED.value
            and (deployment.observed_status_json or {}).get("applied_shape_hash") == config_shape
        ):
            # Only the copy count changed. Deploying again would replace every
            # copy (see ``_scale``); Serve changes the count alone.
            scaled = await self._scale(deployment, facts, client, _fixed_count(llm_serving_args))
            if scaled is None:
                return
            need_apply = not scaled
        if not need_apply:
            serve_status = await self._probe_serve(
                client, facts.head_node_id, app_name, facts.runtime_bundle_payload
            )
            if serve_status is not None and serve_status.alive:
                if _apply_again(_serve_app_entry(serve_status, app_name)):
                    need_apply = True
            elif serve_status is not None and _no_serve_instance(serve_status.detail):
                # The cluster answered, and it has no Serve at all: the app is
                # absent, not unobserved.
                need_apply = True
            # An unobserved probe (alive=False) is not proof of absence: do
            # not redeploy on it — readiness below keeps the row pending.

        run_result: dict[str, Any] = {}
        # What Serve already ran as applied, taken over instead of a deploy.
        taken_run: dict[str, Any] | None = None
        if need_apply:
            missing = engine_guard.unapproved(facts.spec_data or {})
            if missing:
                # Settings only a superuser may set that no superuser's save
                # approved (saved before the stamp, or taken over as it ran):
                # no start and no re-apply until one saves it (ASVS 5.0 V8.3.1).
                # A look that applies nothing goes on (``_observe``: degraded).
                self._observe(
                    deployment, DeploymentPhase.FAILED, str(engine_guard.EngineSettingsUnapproved(missing)),
                    False, observed={"reconciled": False, "reason": "unapproved", "unapproved": missing},
                )
                return
            try:
                serve_options = self._serve_options(facts)
            except ServeListenerRefusedError as exc:
                # Fail closed before anything is sent: a Serve that already
                # listens keeps doing so (it binds once), and is flagged on the
                # cluster's page; a new one is not started on the network.
                # Copies that serve now go on serving: nothing is restarted.
                serving = (deployment.ready_replicas or 0) > 0
                message = str(exc)
                if serving:
                    message = f"The running copies keep serving; this change is not applied. {message}"
                self._observe(
                    deployment,
                    DeploymentPhase.DEGRADED if serving else DeploymentPhase.FAILED,
                    message,
                    False,
                    observed={"reconciled": False, "reason": "serve_listener", "listener": exc.reason},
                )
                return
            # Applied anyway, so with the current watermark key (the copies
            # start again in any case).
            current = self._compile(facts)
            if current != llm_serving_args:
                llm_serving_args = current
                config_hash = hashlib.sha256(
                    json.dumps(llm_serving_args, sort_keys=True).encode()
                ).hexdigest()
                config_shape = shape_hash(llm_serving_args)
            # Serve may already run exactly this: the last apply failed --
            # Check now applies a failed deployment again -- or nobody saw how
            # it ended. Sending it again would replace every copy (``_scale``).
            # Only Serve LLM's configurations are checked by the head
            # (``inspect.py``): a picture model's are not, and it is applied
            # as before.
            verifiable = bool(llm_serving_args.get("llm_configs"))
            # A failed deployment has none pending: Check now starts it over.
            failed = deployment.phase == DeploymentPhase.FAILED.value
            unconfirmed = _unconfirmed_apply(deployment, config_hash) if verifiable and not failed else None
            if verifiable and (unconfirmed is not None or failed):
                verdict, taken_run = await self._runs_as_compiled(
                    facts, client, llm_serving_args,
                    _UNCONFIRMED_STATES if unconfirmed is not None else _TAKEN_OVER_STATES,
                )
                if verdict == "unknown" and unconfirmed is not None:
                    if not _waited_out(unconfirmed):
                        self._observe(
                            deployment, DeploymentPhase.APPLYING,
                            _UNCONFIRMED_MESSAGE, False,
                            observed={"reconciled": False, "reason": "apply-unconfirmed", "app": app_name},
                            mark_observed=False,
                        )
                        return
                    # Still no answer: failed, as before, and not sent again
                    # by itself, since it may serve. Check now decides.
                    observed_now = dict(deployment.observed_status_json or {})
                    observed_now.pop("unconfirmed_apply", None)
                    deployment.observed_status_json = observed_now
                    self._observe(
                        deployment, DeploymentPhase.FAILED,
                        f"serve.run({app_name}) failed: its answer did not come back, and the cluster could "
                        "not say within 20 minutes whether the model runs.", False,
                        observed={"reconciled": False, "reason": "apply-unconfirmed", "app": app_name},
                    )
                    return
            if taken_run is not None:
                run_result = taken_run
                log.info("Deployment %s: Serve already runs config %s; taken over without a deploy",
                         deployment.id, config_hash[:8])
            else:
                try:
                    run_result = await client.run_serve_app(
                        head_node_id=facts.head_node_id,
                        app_name=app_name,
                        llm_serving_args=llm_serving_args,
                        serve_options=serve_options,
                        idem_prefix=f"inference-dep:run:{deployment.id}:{deployment.generation}",
                        runtime_bundle=facts.runtime_bundle_payload,
                    )
                except RayCommandError as exc:
                    if exc.error_code == "command_timeout":
                        # Outcome unknown, not a failure: the next pass resumes the
                        # same in-flight command through its idempotency key.
                        self._observe(
                            deployment, DeploymentPhase.APPLYING,
                            f"serve.run({app_name}) submitted; result not observed yet", False,
                            observed={"reconciled": False, "reason": "apply-unobserved"},
                            mark_observed=False,
                        )
                        return
                    # Sent again while the app was missing, and again no
                    # answer: after ``_UNCONFIRMED_WAIT`` of that, it failed.
                    since = (unconfirmed or {}).get("since")
                    bounded = bool(since) and _waited_out(unconfirmed or {}, "since")
                    if verifiable and _outcome_unknown(exc) and not bounded:
                        # Not a failure either, and the command is over: the
                        # next pass asks the cluster what runs before sending
                        # it again (above), and goes on waiting meanwhile.
                        now = datetime.now(tz=UTC).isoformat()
                        observed_now = dict(deployment.observed_status_json or {})
                        observed_now["unconfirmed_apply"] = {
                            "config_hash": config_hash,
                            "generation": deployment.generation,
                            "at": now,
                            # The first such answer of this configuration.
                            "since": since or now,
                        }
                        deployment.observed_status_json = observed_now
                        self._observe(
                            deployment, DeploymentPhase.APPLYING,
                            _UNCONFIRMED_MESSAGE, False,
                            observed={"reconciled": False, "reason": "apply-unconfirmed", "app": app_name,
                                      "error_code": exc.error_code},
                            mark_observed=False,
                            # As after an apply that answered: a new head runs
                            # none of the copies counted before.
                            ready_replicas=0 if head_moved else None,
                        )
                        return
                    observed_now = dict(deployment.observed_status_json or {})
                    observed_now.pop("unconfirmed_apply", None)
                    deployment.observed_status_json = observed_now
                    self._observe(
                        deployment, DeploymentPhase.FAILED,
                        f"serve.run({app_name}) failed: {exc.detail}", False,
                        observed={"reconciled": False, "reason": "apply", "error_code": exc.error_code},
                    )
                    return
            # Kept apart from ``observation``, which the passes that wait for
            # the copies replace: publishing reads it (route prefix, model TLS).
            observed_now = dict(deployment.observed_status_json or {})
            observed_now.pop("unconfirmed_apply", None)
            observed_now["last_run"] = run_result
            # What a later change is compared with: one that differs from it
            # only in the copy count is made without a deploy (``_scale``).
            observed_now["applied_shape_hash"] = config_shape
            # From here on the engine's output is this run's: an earlier
            # run's failure is never taken for it (``engine_root_cause``).
            # Taken over, the copies are those of the apply nobody saw end,
            # or of the last one.
            applied_at = datetime.now(tz=UTC).isoformat()
            if taken_run is not None:
                applied_at = (unconfirmed or {}).get("at") or observed_now.get("applied_at") or applied_at
            observed_now["applied_at"] = applied_at
            # Serve now replaces the copies of a model that served with other
            # settings (taken over: the apply nobody saw end did). A new head
            # runs none of them, and the count of a failed or stopping row is
            # not of copies that serve. A serving row may read Applying or
            # Preparing here: an apply whose answer did not come, or a model
            # file it waited for.
            if (
                not head_moved
                and applied_hash != config_hash
                and deployment.phase not in _NOT_SERVING
                and (deployment.ready_replicas or 0) > 0
            ):
                observed_now["restart"] = {"generation": deployment.generation}
            else:
                observed_now.pop("restart", None)
            # How its answers are watermarked, never the key: published with
            # the endpoint for the gateway's receipts, and kept for step 2.
            observed_now["applied_watermark"] = watermark.published(
                llm_serving_args, watermark.installed_keys(), tokenizer=facts.hf_repo_id,
            )
            deployment.observed_status_json = observed_now
        else:
            run_result = _reported_run(deployment) or {"app": app_name, "deployed": True, "cached": True}
            # No piece of the digest: it covers the text watermark key (ASVS 5.0 V14.2.6).
            log.info("Deployment %s already applied as compiled; observing only", deployment.id)

        restarting = need_apply and _restarting(deployment)
        if need_apply and (deployment.phase != DeploymentPhase.RUNNING.value or restarting):
            # Waiting for the copies takes minutes and the pass commits only at
            # its end. After a cluster restart the page went on reading
            # "Checking again before restarting anything" for the whole wait
            # while the model was in fact being applied again. (A serving
            # model being scaled keeps reading Running: it is.)
            restarted = bool(applied_head and current_head and applied_head != current_head)
            if taken_run is not None:
                message = "The cluster already runs this model as set: taken over without starting it again."
            elif restarted:
                message = "The cluster was restarted: applying the model again; its copies are starting."
            elif restarting:
                # Its copies serve until Serve stops them: not Starting yet,
                # and not "Serving" as set either (one-box test, 23 Dec 2026).
                message = "Applied; the copies restart with the new settings."
            else:
                message = "Applied; waiting for the copies to start."
            self._observe(
                deployment,
                DeploymentPhase(deployment.phase)
                if restarting and deployment.phase in _SERVING
                else DeploymentPhase.APPLYING,
                message,
                False,
                observed={"reconciled": False, "action": "taken-over" if taken_run is not None else "run",
                          "app": app_name, "run": run_result},
                mark_observed=False,
                **({"ready_replicas": 0} if restarted and taken_run is None else {}),
            )
            await self._commit_progress(session)

        if current_head and (need_apply or not applied_head):
            # Which head this was applied on, so a head started since is
            # noticed. Recorded on an observation too, for deployments applied
            # before this was kept.
            self._remember_head(deployment, current_head)

        await self._observe_serving(
            session, deployment, facts, client,
            config_hash=config_hash, run_result=run_result,
        )

    async def _runs_as_compiled(
        self,
        facts: _DeploymentFacts,
        client: RayClusterClient,
        llm_serving_args: dict[str, Any],
        states: frozenset[str],
    ) -> tuple[str, dict[str, Any] | None]:
        """Whether Serve already runs this app exactly as *llm_serving_args* say.

        ``("taken", run)`` when the app is in one of *states* with them --
        *run* is recorded as the agent reports a run: route prefix, external
        scaler, where Serve listens. ``("apply", None)`` when the app is
        absent, in another state, or runs something else. ``("unknown",
        None)`` when the cluster could not say.

        The head checks it as for a takeover (``takeover.py``): against the
        configuration Serve holds, both validated by Ray's own ``LLMConfig``
        (``agent/faden_agent/ray/inspect.py``). So a different watermark key
        or engine setting never counts as the same.
        """
        from faden_backend.services.inference import takeover  # noqa: PLC0415

        app_name = facts.app_name
        if facts.head_node_id is None:
            return "unknown", None
        try:
            doc = await client.describe_cluster(
                node_id=facts.head_node_id, verify={app_name: llm_serving_args}, budget_sec=60,
            )
        except Exception as exc:  # a check that fails is no answer (an agent without it, a fake)
            log.info("Deployment app %s: could not ask the cluster what runs (%s)", app_name, exc)
            return "unknown", None
        verdict, app = _verdict_of(doc, app_name, states)
        if app is None or doc is None:
            return verdict, None
        head_name = facts.environment.name if facts.environment is not None else "the head"
        try:
            serving = await takeover._serving(  # noqa: SLF001 - the takeover's own reading of where Serve listens
                client, head_node_id=facts.head_node_id, head_name=head_name, doc=doc,
            )
        except Exception as exc:  # unconfirmed (TakeoverError) or no answer from the proxy
            log.info("Deployment app %s: where Serve listens is unconfirmed (%s)", app_name, exc)
            return "unknown", None
        run: dict[str, Any] = {"app": app_name, "deployed": True, "taken_over": True}
        if isinstance(app.get("route_prefix"), str):
            run["route_prefix"] = app["route_prefix"]
        if app.get("external_scaler"):
            run["external_scaler"] = True
        run.update(serving or {})
        return "taken", run

    async def _scale(
        self,
        deployment: InferenceDeployment,
        facts: "_DeploymentFacts",
        client: RayClusterClient,
        count: int | None,
    ) -> bool | None:
        """Change only how many copies run, the running ones left alone: ``True`` if it did.

        Deploying the app again replaces every copy of its model, whatever
        changed: the runtime deploys with ``serve.run_many``, which carries no
        version, so Serve gives each deploy a random one and takes it for new
        code. Scaling the 27B on the DGX pair from two copies to one stopped
        both for eight minutes; from one to two replaced both. An app deployed
        with Ray's external scaler (``external_scaler`` in the agent's report;
        fixed copy counts only) takes the count alone (SCALE_SERVE_APP).

        ``False`` when this cannot be done in place -- autoscaled, deployed
        without the scaler, an agent that does not know the command, the app
        gone: the caller deploys it again. ``None`` when the outcome is
        unknown (the command timed out): the next pass resumes it.

        ``True`` without asking Serve when a drain already scaled the app to
        *count* for this very generation (``last_scale``, written by
        ``membership._lower_counts``). Asking again for a count Serve already
        has is not needed, and an answer that could not be read sent the app
        to a redeploy: on the DGX pair, a drain's duplicate scale replaced the
        model's last serving copy (A12, 29 Dec 2026).
        """
        if count is None or count < 1 or not _reported_run(deployment).get("external_scaler"):
            return False
        last = (deployment.observed_status_json or {}).get("last_scale") or {}
        if last.get("generation") == deployment.generation and last.get("replicas") == count:
            log.info("Deployment %s: Serve already runs %d copies (scaled by a drain)", deployment.id, count)
            return True
        try:
            result = await client.scale_serve_app(
                head_node_id=facts.head_node_id,
                app_name=facts.app_name,
                replicas=count,
                idem_prefix=f"inference-dep:scale:{deployment.id}:{deployment.generation}",
                runtime_bundle=facts.runtime_bundle_payload,
            )
        except RayCommandError as exc:
            if exc.error_code == "command_timeout":
                self._observe(
                    deployment, DeploymentPhase(deployment.phase),
                    f"Asked for {_plural(count, 'copy')}; the answer has not come back yet.", False,
                    observed={"reconciled": False, "reason": "scale-unobserved"},
                    mark_observed=False,
                )
                return None
            log.info("Deployment %s: scaling in place failed (%s); deploying again",
                     deployment.id, exc.detail)
            return False
        if not result.get("scaled"):
            log.info(
                "Deployment %s: cannot scale in place (%s); deploying again",
                deployment.id, result.get("reason") or result.get("error"),
            )
            return False
        observed_now = dict(deployment.observed_status_json or {})
        observed_now["last_scale"] = {
            "replicas": count, "at": datetime.now(tz=UTC).isoformat(), "generation": deployment.generation,
        }
        deployment.observed_status_json = observed_now
        log.info("Deployment %s scaled in place to %d copies", deployment.id, count)
        return True

    async def _observe_serving(
        self,
        session,
        deployment: InferenceDeployment,
        facts: "_DeploymentFacts",
        client: RayClusterClient,
        *,
        config_hash: str,
        run_result: dict[str, Any],
        observing: bool = False,
    ) -> None:
        """Read how the applied app is doing and record it (steps 5 and 6).

        *observing* is a health check of an app applied earlier, as opposed
        to the follow-up of an apply this pass made.
        """
        app_name = facts.app_name

        # 5. Observe readiness (best-effort; unobserved stays pending).
        observed, ready, total = await self._poll_readiness(
            client,
            head_node_id=facts.head_node_id,
            app_name=app_name,
            runtime_bundle=facts.runtime_bundle_payload,
        )

        app_status = ((observed or {}).get("status") or "").upper()
        applied_at = _applied_at(deployment)
        restarting = _follow_restart(deployment, ready, app_status)
        if app_status == "DEPLOY_FAILED" and ready > 0:
            # New copies could not start, and the ones already serving go on:
            # Serve keeps the old version when the new one fails. Serving with
            # fewer copies than asked is degraded, not failed -- and still
            # routed to (publication goes by ready copies).
            cause = await _failure_with_cause(observed, app_name, applied_at)
            wanted = _copies_wanted(facts.spec_data)[0]
            self._observe(
                deployment, DeploymentPhase.DEGRADED,
                f"{ready} of {wanted} copies serve; the others failed to start: {cause}".strip(), False,
                observed={"reconciled": False, "reason": "copies-failed", "app": app_name},
                ready_replicas=ready,
                total_replicas=wanted,
                config_hash=config_hash,
            )
            return
        if app_status == "DEPLOY_FAILED":
            # Terminal on Ray's side (replica startup exhausted its retries):
            # surface why.  Out of the queue until the spec changes or a
            # reconcile is requested (phase FAILED forces a re-apply).
            cause = await _failure_with_cause(observed, app_name, applied_at)
            self._observe(
                deployment, DeploymentPhase.FAILED, f"application DEPLOY_FAILED: {cause}".strip(), False,
                observed={"reconciled": False, "reason": "deploy-failed", "app": app_name},
                config_hash=config_hash,
            )
            return
        if app_status == "UNHEALTHY":
            cause = await _failure_with_cause(observed, app_name, applied_at)
            self._observe(
                deployment, DeploymentPhase.DEGRADED, f"application UNHEALTHY: {cause}".strip(), False,
                observed={"reconciled": False, "reason": "unhealthy", "app": app_name},
                mark_observed=False,
                ready_replicas=ready,
                total_replicas=_copies_wanted(facts.spec_data)[0],
                config_hash=config_hash,
            )
            return

        if not observed and observing:
            # A look that got no answer. The model is as it was, as far as
            # anyone knows: "serve.run accepted" would claim an apply nobody
            # made. The next health check looks again.
            self._observe(
                deployment, DeploymentPhase(deployment.phase),
                "Could not check the model just now; it is looked at again within a minute.", False,
                observed={"reconciled": False, "action": "observe", "app": app_name, "run": run_result},
                # A restart is followed to its end, not left to the health check.
                mark_observed=not restarting,
                config_hash=config_hash,
            )
            return

        if not observed:
            # Mutation succeeded but we can't see the app yet: leave the row
            # lagging (do NOT mark observed) so a later pass re-observes.  The
            # applied config hash is recorded, so that pass only observes —
            # re-running an unchanged app would restart its replicas.
            self._observe(
                deployment, DeploymentPhase.APPLYING,
                "serve.run accepted; waiting for readiness observation", False,
                observed={
                    "reconciled": False,
                    "action": "run",
                    "app": app_name,
                    "run": run_result,
                },
                mark_observed=False,
                config_hash=config_hash,
            )
            return

        wanted, autoscaled = _copies_wanted(facts.spec_data)
        environment = facts.environment
        cluster = ((environment.observed_status_json or {}).get("cluster") or {}) if environment else {}
        scaling_message = _scaling_message(
            ready=ready,
            wanted=wanted,
            autoscaled=autoscaled,
            gpus_per_copy=_gpus_per_copy(facts.spec_data),
            cluster_gpus=float(cluster.get("total_gpus") or 0),
            app=observed,
        )
        if restarting and ready >= 1:
            # Copies answer while Serve replaces them, earlier ones or new: it
            # serves, and is routed by the copies that answer, but the change
            # is not done. It said "Serving on 1 copy" for four minutes after
            # Save and restart (one-box test, 23 Dec 2026). Queued, so the
            # next pass looks again. Short of the count or over it, how far
            # and whether the rest can be placed says more.
            message = f"Serving on {_plural(ready, 'copy')} while the copies restart with the new settings."
            self._observe(
                deployment, DeploymentPhase.RUNNING,
                message if autoscaled or ready == wanted else scaling_message, False,
                observed={
                    "reconciled": False,
                    "action": "restarting",
                    "app": app_name,
                    "app_status": (observed or {}).get("status"),
                    "ready_replicas": ready,
                },
                mark_observed=False,
                ready_replicas=ready,
                total_replicas=wanted,
                config_hash=config_hash,
            )
            await self._publish_endpoint(
                session, deployment, facts, app_name, ready_replicas=ready,
            )
            return
        if ready >= 1 and not _settled(observed, ready, wanted, autoscaled=autoscaled):
            # Serving, and still changing size: a scale up or down in
            # progress, or copies that cannot be placed. It stays Serving --
            # it is -- and stays queued so the count is followed to the end.
            self._observe(
                deployment, DeploymentPhase.RUNNING, scaling_message, False,
                observed={
                    "reconciled": False,
                    "action": "scaling",
                    "app": app_name,
                    "app_status": (observed or {}).get("status"),
                    "ready_replicas": ready,
                },
                mark_observed=False,
                ready_replicas=ready,
                total_replicas=wanted,
                config_hash=config_hash,
            )
            await self._publish_endpoint(
                session, deployment, facts, app_name, ready_replicas=ready,
            )
            return

        converged, reason = _app_deployment_readiness(observed, want_active=True)
        if not converged:
            # While no copy is up, the engine's own output says whether a
            # start already failed -- Serve only says so after three, each
            # loading the whole model again (fifteen minutes for Qwen3.8).
            failure = await engine_root_cause(app_name, after=applied_at) if ready < 1 else None
            # A copy that died while Serve set it up -- a setting vLLM cannot
            # take -- never reached its engine; Serve says so while it retries.
            setup = _setup_failure(observed)
            if setup is not None and (failure is None or not failure.start_failed):
                failure = EngineFailure(cause=setup, start_failed=True)
            # Stopped only while no copy serves: stopping now would take down
            # the copies of the version that works. And never once this
            # version has served: then the failure is not in what it is asked
            # to run (a lab cluster, 23 Dec 2026: a drain left no copy up, and
            # the app was deleted).
            if failure is not None and failure.recurs and ready < 1 and not _served_since_applied(deployment):
                # It would fail the same way on every attempt: stop now.
                await self._stop_failed_start(
                    deployment, facts, client, failure.cause, config_hash=config_hash,
                )
            else:
                waiting, retrying = _waiting_message(failure, reason)
                self._observe(
                    deployment, DeploymentPhase.APPLYING, waiting, False,
                    observed={
                        "reconciled": False,
                        "action": "waiting",
                        "app": app_name,
                        "app_status": (observed or {}).get("status"),
                        **({"reason": "start-retrying"} if retrying else {}),
                    },
                    mark_observed=False,
                    # No copy answers (Serve said so): the count it had kept
                    # the page at 1 of 1 and the model routed while nothing
                    # served (one-box test, 23 Dec 2026). Publication goes by
                    # it, as for an unhealthy app. A model that may scale to
                    # zero keeps it: its requests start a copy again.
                    ready_replicas=None if _may_scale_to_zero(facts.spec_data) else ready,
                    config_hash=config_hash,
                )
            return

        # 6. Converged: mark RUNNING, observed, and publish the endpoint.
        self._observe(
            deployment, DeploymentPhase.RUNNING, reason, True,
            observed={
                "reconciled": True,
                "action": "run",
                "app": app_name,
                "run": run_result,
                "ready_replicas": ready,
            },
            ready_replicas=ready,
            total_replicas=wanted,
            config_hash=config_hash,
        )
        await self._publish_endpoint(
            session, deployment, facts, app_name, ready_replicas=ready,
        )

    # ------------------------------------------------------------------
    # Teardown (desired stopped or deleted)
    # ------------------------------------------------------------------

    async def _reconcile_absent(
        self,
        session: Any,
        deployment: InferenceDeployment,
        node_control: NodeControlService,
    ) -> None:
        """Converge *deployment* to no application on its cluster.

        Asks the head to delete the application whether or not this row ever
        recorded applying it: an apply can be on its way to the head when
        the deployment is deleted, and the head runs its commands in the
        order they were issued, so this delete lands after that apply.
        Deciding from the row alone left that application running with no
        deployment to own it.
        """
        is_stop = deployment.desired_state == DeploymentDesiredState.STOPPED.value
        converged_phase = DeploymentPhase.STOPPED if is_stop else DeploymentPhase.DELETED
        action_name = "stop" if is_stop else "delete"
        app_name = app_name_for(deployment)

        environment = await self._environment_of(session, deployment.environment_id)
        head = await self._head_node_of(session, environment) if environment is not None else None
        if head is None:
            # Nothing remote to delete without a head.
            nothing = "its cluster is gone" if environment is None else "no head node bound"
            await self._observe_absent(
                session, deployment, converged_phase, f"{nothing}; nothing to {action_name}",
                action=f"no-op-{action_name}",
            )
            return
        if not await self._cluster_wanted(session, environment):
            # Stopping the cluster takes Ray down, and every application with
            # it; a stopped head has no helper to ask, and the delete would
            # wait out its deadline over an application that is not there.
            await self._observe_absent(
                session, deployment, converged_phase,
                f"its cluster is stopped; nothing to {action_name}",
                action=f"no-op-{action_name}",
            )
            return
        if not is_stop and await self._node_away(session, head):
            # The delete would wait the whole command budget for a machine
            # that is not there, holding up every other cluster's pass. An
            # application it still runs when it is back has no owner, and the
            # cluster page lists it to be removed (takeover.note_stray_apps).
            await self._observe_absent(
                session, deployment, converged_phase,
                f"the head machine is away; nothing to {action_name} now",
                action=f"no-op-{action_name}",
            )
            return

        runtime = await runtime_bundle_payload_for(session, head, driver="ray", environment=environment)
        reason: str | None = None
        try:
            result = await self._client_for(node_control).delete_serve_app(
                head_node_id=head,
                app_name=app_name,
                runtime_bundle=runtime,
            )
            ok = bool(result.get("deleted"))
            reason = result.get("error") or result.get("detail")
        except RayCommandError as exc:
            # The head has no such application (never applied), or could not
            # be reached within the budget. Either way the deployment
            # converges; a leftover is listed on the cluster page.
            log.info("delete_serve_app(%s) on %s: %s", app_name, head, exc.detail)
            ok = True
        if not ok:
            gave_up = self._observe_stopping(deployment, app_name, action_name, reason)
            if gave_up and not is_stop:
                # A delete always finishes: a failed one was never purged, and
                # its row sat hidden with its name taken. What the head still
                # runs has no owner now, and the cluster page lists it.
                await self._observe_absent(
                    session, deployment, converged_phase,
                    f"serve.delete({app_name}) did not finish within {int(STOP_DEADLINE_SEC // 60)} minutes; "
                    "deleted here, and listed on its cluster's page if it still runs",
                    action=action_name, app=app_name,
                )
            return
        await self._observe_absent(
            session, deployment, converged_phase, f"serve.delete({app_name}) ok",
            action=action_name, app=app_name,
        )

    async def _observe_absent(
        self,
        session: Any,
        deployment: InferenceDeployment,
        phase: DeploymentPhase,
        message: str,
        *,
        action: str,
        app: str | None = None,
    ) -> None:
        """Record a converged stop/delete: nothing serving, endpoints retired."""
        observed_status = dict(deployment.observed_status_json or {})
        observed_status.pop("stopping_since", None)
        observed_status.pop("stopping_generation", None)
        deployment.observed_status_json = observed_status
        observed: dict[str, Any] = {"reconciled": True, "action": action}
        if app:
            observed["app"] = app
        self._observe(
            deployment, phase, message, True,
            observed=observed,
            # Nothing is serving once the application is gone. Without this
            # the row kept the counts it had while it was running, so a
            # stopped deployment's page read "Copies (ready / wanted) 1 / 1"
            # over a cluster with no Serve application on it at all -- and the
            # screen an operator checks to confirm a stop told them it had not
            # happened.
            ready_replicas=0,
            total_replicas=0,
        )
        await self._retire_endpoints(session, deployment.id)

    @staticmethod
    async def _node_away(session: Any, node_id: uuid.UUID) -> bool:
        """Whether *node_id* has no agent connected, as the database says now (not the pass's copy)."""
        status = (
            await session.execute(select(InfraNode.status).where(InfraNode.id == node_id))
        ).scalar_one_or_none()
        return str(getattr(status, "value", status) or "").lower() == NodeHealthStatus.OFFLINE.value

    # ------------------------------------------------------------------
    # Resolution
    # ------------------------------------------------------------------

    async def _resolve(self, session, deployment: InferenceDeployment) -> "_DeploymentFacts | _ResolveError":
        facts = _DeploymentFacts(app_name=app_name_for(deployment))
        try:
            facts.spec_data = dict(deployment.spec_json or {})
            facts.total_replicas = self._plan_total_replicas(facts.spec_data)
        except Exception as exc:  # noqa: BLE001 - malformed spec is a terminal 4xx-ish failure
            return _ResolveError(f"invalid deployment spec: {exc}", failed=True)
        # A deployment saved before the list of env vars existed may hold a name
        # it refuses: it starts without the name, and the administrator is told
        # once (``env_drops.note_dropped``). Saving the spec again refuses it.
        facts.spec_data, dropped = env_drops.allowed_spec(facts.spec_data)
        await env_drops.note_dropped(session, deployment, target_type="inference_deployment", names=dropped)

        environment = await self._environment_of(session, deployment.environment_id)
        if environment is None:
            return _ResolveError("environment not found", failed=True)
        facts.environment = environment

        pin = ((facts.spec_data.get("resources") or {}).get("replica") or {}).get("machine")
        if pin:
            facts.node_resource = await self._machine_resource(session, environment, str(pin))
            if facts.node_resource is None:
                return _ResolveError(
                    f"resources.replica.machine {pin!r} is not a machine of this cluster", failed=True,
                )

        head = await self._head_node_of(session, environment)
        if head is None:
            # Transient: the environment may not have converged yet.
            return _ResolveError(
                "environment has no head node", failed=False
            )
        facts.head_node_id = head
        facts.head_host = await self._host_of(session, head)
        await self._check_pinned_serve_host(session, facts)
        head_row, facts.runtime_bundle = await node_and_bundle_for(
            session, head, driver="ray", environment=environment
        )
        # Behind the model-TLS proxy only where the head's agent can run it and
        # Serve runs in the runtime container (where the agent can see what it
        # binds); an operator pinning serve_http_host keeps the old way.
        facts.model_tls_off = model_tls_off_reason(
            enabled=settings.machine_tls_enabled,
            pinned_host=self._environment_config(facts).serve_http_host,
            runtime_bundle=facts.runtime_bundle,
            supported=machine_tls.supported(getattr(head_row, "capabilities_json", None)),
        )
        facts.model_tls = facts.model_tls_off is None
        if facts.runtime_bundle is not None:
            # The mount table as the agent will see it: the bundle's own
            # mounts plus the head's paths.  ``_resolve`` keeps it because the
            # model-path translation below reads it, and translating against
            # the bundle alone would miss every mount the node supplied.
            #
            # The head's container keeps the mounts it was started with when a
            # newer release would give it others, until the cluster restarts
            # (``runtime_choice``). Serve resolves the model inside that
            # container, so the path is translated with what it has: the
            # mounts of this release would name a path it does not hold, change
            # the config hash and re-apply a serving model into a failure.
            # A cluster started before the record was kept gets what its
            # agent reports, else today's.
            running = await running_mounts(session, environment, head)
            facts.runtime_mounts = (
                running
                if running is not None
                else default_bundle_registry.mounts_for_node(facts.runtime_bundle, head_row)
            )
            facts.runtime_bundle_payload = (
                default_bundle_registry.container_launch_spec(
                    facts.runtime_bundle,
                    name=_RUNTIME_CONTAINER_NAME,
                    node=head_row,
                )
            )

        engine = str(((facts.spec_data.get("engine") or {}).get("name")) or "").strip().lower()
        if (
            engine == IMAGE_ENGINE
            and facts.runtime_bundle is not None
            and not facts.runtime_bundle.compatibility_matrix.supported_pipelines
        ):
            # Not a failure: it starts once the cluster runs a runtime that has
            # picture models (the cluster's Runtime card).
            return _ResolveError(
                f"Waiting for a runtime with picture models: {facts.runtime_bundle.display_name} has none. "
                "Switch the cluster to one that has.",
                failed=False,
            )

        model = await self._model_of(session, deployment.model_id)
        if model is None:
            return _ResolveError("model not found", failed=True)
        facts.model = model
        facts.model_source = getattr(model, "source", "huggingface") or "huggingface"
        facts.hf_repo_id = model.hf_repo_id
        facts.hf_revision = model.hf_revision

        # Evaluate model artifact readiness across environment member nodes (WI-3, WI-5)
        coordinator = ModelArtifactCoordinator(session)
        readiness = await coordinator.evaluate(model=model, environment=environment)
        facts.artifact_readiness = readiness

        # One compiled ``model_source`` is used by every replica on every node,
        # so the nodes have to agree on where the model is -- inside their
        # runtime containers, which is where Serve loads it. They can keep it in
        # different host folders (``model_store_root`` is per-agent; agent 0.3.3
        # gives a new install its own store while an older machine keeps
        # ``~/.cache/huggingface``): each machine's store is mounted at the same
        # container path (``/models``, ``bundles._NODE_MOUNT_POINTS``), so both
        # hold the model at ``/models/models--<repo>/snapshots/<commit>``.
        # Comparing the host folders refused such a cluster for good.
        node_roots = {str(node): root for node, root in readiness.root_paths.items() if root}
        distinct_roots = set(node_roots.values())
        host_root_path = node_roots.get(str(head)) or next(iter(sorted(distinct_roots)), None)
        facts.artifact_root_path = host_root_path
        facts.availability_root_path = None
        layout: list[str] = []
        if facts.runtime_bundle is None:
            # Ray on the host: the engine reads the host path itself.
            if len(distinct_roots) > 1:
                layout.append(
                    "Nodes report different artifact roots "
                    f"({', '.join(sorted(distinct_roots))}); a single model path cannot be compiled"
                )
            elif readiness.all_ready and host_root_path:
                facts.availability_root_path = host_root_path
        elif node_roots:
            seen, unmapped = await self._container_roots(
                session, environment, str(head), head_row, node_roots, facts,
            )
            layout.extend(unmapped)
            # Compared as normalised paths; compiled as the head's, translated
            # exactly as before, so a serving model's config hash stays put.
            paths = {posixpath.normpath(path) for _name, path in seen.values()}
            if len(paths) > 1:
                where = "; ".join(f"{name}: {path}" for name, path in sorted(seen.values()))
                layout.append(
                    "The machines hold the model at different paths inside their runtime containers "
                    f"({where}), so one model path cannot be given to every copy"
                )
            elif readiness.all_ready and paths and not unmapped:
                facts.availability_root_path = (seen.get(str(head)) or next(iter(seen.values())))[1]
        if layout:
            readiness.blockers.extend(layout)
            readiness.all_ready = False
            facts.artifact_layout_blockers = layout

        return facts

    @staticmethod
    async def _container_roots(
        session,
        environment: InferenceEnvironment,
        head: str,
        head_row: Any,
        node_roots: dict[str, str],
        facts: "_DeploymentFacts",
    ) -> tuple[dict[str, tuple[str, str]], list[str]]:
        """Each machine's copy as its runtime container sees it, and the copies no container can be shown to see.

        Keyed by node id: the machine's name, for the sentence that names it,
        and the path. A machine's path is translated with its own container's
        mounts: what it was started with (``running_mounts``), else what its
        runtime would give it now -- the head's rule (``_resolve``).
        """
        seen: dict[str, tuple[str, str]] = {}
        unmapped: list[str] = []
        for node_id, root in sorted(node_roots.items()):
            if node_id == head:
                row, bundle, mounts = head_row, facts.runtime_bundle, facts.runtime_mounts or []
            else:
                row, bundle = await node_and_bundle_for(session, node_id, driver="ray", environment=environment)
                running = await running_mounts(session, environment, node_id)
                mounts = running if running is not None else (
                    default_bundle_registry.mounts_for_node(bundle, row) if bundle is not None else None
                )
            name = str(getattr(row, "agent_id", None) or node_id)
            if mounts is None:
                # A member always has a runtime (the cluster refuses one
                # without); this is a machine that lost its certification.
                unmapped.append(
                    f"Machine {name} holds the model at {root} but has no certified runtime, "
                    "so the path its container sees is not known"
                )
                continue
            translated = translate_host_path_to_container(root, mounts)
            if translated:
                seen[node_id] = (name, translated)
            else:
                unmapped.append(
                    f"Host artifact root {root} on machine {name} is not mapped under any container mount"
                    + (f" in bundle {bundle.bundle_id}" if bundle is not None else "")
                )
        return seen, unmapped

    async def _copy_to_new_members(self, session, facts: "_DeploymentFacts", node_control) -> None:
        """Send this serving model's files to machines that joined the cluster after it was deployed.

        Without them, a copy Ray places on such a machine -- a scale-up, a
        drain elsewhere -- fails to load: the runtime is offline. Only for a
        model whose files are tracked (some machine holds it READY), and only
        machines with no record of it at all: a model loading from the
        machines' own cache, or a taken-over one, is never copied over.
        """
        if facts.model is None or facts.environment is None:
            return
        if ((facts.spec_data or {}).get("artifacts") or {}).get("source") == "local_path":
            return
        from faden_backend.db.dao.inference_dao import ModelAvailabilityDAO  # noqa: PLC0415
        from faden_backend.db.models.inference import ModelAvailabilityStatus  # noqa: PLC0415

        coordinator = ModelArtifactCoordinator(session, gateway=_gateway(node_control))
        nodes = await coordinator.eligible_nodes(facts.environment)
        if not nodes:
            return
        rows = await ModelAvailabilityDAO(session).list_for_nodes(facts.model.id, [n.id for n in nodes])
        recorded = {r.node_id for r in rows}
        ready = any(r.status == ModelAvailabilityStatus.READY.value for r in rows)
        if not ready or all(n.id in recorded for n in nodes):
            return
        if await self._members_away(session, facts.environment):
            return
        try:
            await coordinator.ensure(model=facts.model, environment=facts.environment, fetch_to_server=False)
        except Exception:  # noqa: BLE001 - a copy for later never disturbs a model that serves
            log.warning("Could not send %s to the cluster's new machines", facts.model.id, exc_info=True)

    @staticmethod
    async def _machine_resource(session, environment: InferenceEnvironment, pin: str) -> str | None:
        """Ray's resource for the cluster machine named *pin* (agent name, host or id), or None.

        Ray knows a machine by the address it was started on: the cluster's
        fabric binding, else the machine's host.
        """
        wanted = pin.strip().lower()
        bindings = ((environment.observed_status_json or {}).get("resolved_fabric") or {}).get("node_bindings") or {}
        for node in await EnvironmentNodeDAO(session).machines(environment.id):
            names = {str(node.id), str(node.agent_id or ""), str(node.host or "").removeprefix("host=")}
            if wanted not in {n.strip().lower() for n in names if n}:
                continue
            address = str((bindings.get(str(node.id)) or {}).get("ip") or "").strip()
            address = address or str(node.host or "").removeprefix("host=").strip()
            return f"node:{address}" if address else None
        return None

    @staticmethod
    async def _members_away(session, environment) -> list[str]:
        """Names of the cluster's machines with no agent connected."""
        return sorted(
            node.agent_id or node.host or str(node.id)
            for node in await EnvironmentNodeDAO(session).machines(environment.id)
            if str(node.status or "").lower() == NodeHealthStatus.OFFLINE.value
        )

    @staticmethod
    async def _cluster_wanted(session, environment: InferenceEnvironment) -> bool:
        """Whether the cluster is meant to run, as the database says now.

        Not the attribute: the pass session keeps every row it loaded across
        its commits (``expire_on_commit=False``), so the cluster read here is
        the one loaded when the pass began -- from before a Stop that came in
        while the pass was applying models.
        """
        desired = (
            await session.execute(
                select(InferenceEnvironment.desired_state).where(InferenceEnvironment.id == environment.id)
            )
        ).scalar_one_or_none()
        return str(getattr(desired, "value", desired) or "") == EnvironmentDesiredState.RUNNING.value

    async def _environment_of(self, session, environment_id: uuid.UUID) -> InferenceEnvironment | None:
        try:
            return await session.get(InferenceEnvironment, environment_id)
        except Exception:  # pragma: no cover - defensive
            return None

    async def _head_node_of(
        self, session, environment: InferenceEnvironment
    ) -> uuid.UUID | None:
        """Resolve the head node of *environment* (mirrors environment manager)."""
        result = await session.execute(
            select(InferenceEnvironmentNode).where(
                InferenceEnvironmentNode.environment_id == environment.id
            )
        )
        members = list(result.scalars().all())
        if environment.head_node_id is not None:
            preferred = next(
                (n for n in members if n.node_id == environment.head_node_id), None
            )
            if preferred is not None:
                return preferred.node_id
        for member in members:
            role = (member.role or "").lower()
            if role == "head":
                return member.node_id
        # Fall back to the explicit column even without a membership row.
        return environment.head_node_id

    async def _host_of(self, session, node_id: uuid.UUID) -> str | None:
        node = await session.get(InfraNode, node_id)
        if node is None:
            return None
        host = getattr(node, "host", None)
        if host:
            host = str(host).strip()
            if host.startswith("host="):
                host = host[len("host="):]
            if not host:
                host = None
        return host

    async def _model_of(self, session, model_id: uuid.UUID) -> LLMModel | None:
        try:
            return await session.get(LLMModel, model_id)
        except Exception:  # pragma: no cover
            return None

    # ------------------------------------------------------------------
    # Plan (compile)
    # ------------------------------------------------------------------

    def _plan_total_replicas(self, spec_data: dict[str, Any]) -> int:
        scale = (spec_data or {}).get("scale") or {}
        autoscale = scale.get("autoscale")
        if autoscale:
            return int(autoscale.get("min_replicas") or 1)
        return int(scale.get("replicas") or 1)

    def _watermark_key(self, facts: _DeploymentFacts, pinned: int | None) -> tuple[int, int] | None:
        """(version, key) of the text watermark the deployment starts with, or ``None`` for none.

        With the provenance module on and keys given, on a runtime that has the
        watermark (vLLM 0.30 or later). *pinned* is the version the deployment
        was last applied with: kept while it is, so a new version restarts no
        model by itself (``_reconcile_one`` takes the current one for an apply).
        """
        keys = watermark.installed_keys()
        bundle = facts.runtime_bundle
        matrix = getattr(bundle, "compatibility_matrix", None)
        if keys is None or not watermark.runtime_has_it(getattr(matrix, "vllm_version", None)):
            return None
        return keys.pick(pinned)

    def _compile(self, facts: _DeploymentFacts, *, watermark_version: int | None = None) -> dict[str, Any]:
        """Compile the spec into ``LLMServingArgs``.

        *watermark_version* is the text watermark's key version to keep
        (``_watermark_key``); ``None`` takes the current one.

        :raises: :class:`ArtifactResolutionError` / ``ValueError`` — translated
            to a FAILED phase by the caller.
        """
        return compile_deployment(
            spec_data=facts.spec_data,
            model_display_name=facts.model.display_name,
            model_source=facts.model_source,
            hf_repo_id=facts.hf_repo_id,
            hf_revision=facts.hf_revision,
            availability_root_path=facts.availability_root_path,
            desired_state="active",
            node_resource=facts.node_resource,
            watermark_key=self._watermark_key(facts, watermark_version),
        )

    # ------------------------------------------------------------------
    # Readiness observation (best-effort)
    # ------------------------------------------------------------------

    async def _poll_readiness(
        self,
        client: RayClusterClient,
        *,
        head_node_id: uuid.UUID,
        app_name: str,
        runtime_bundle: dict[str, Any] | None = None,
    ) -> "tuple[dict[str, Any] | None, int, int]":
        """Poll the Serve status tier for *app_name*; return (entry, ready, total).

        ``entry`` is the per-app dict (or ``None`` if never observed).  The
        per-pass budget bounds how long a single reconcile pass blocks on the
        probe; on expiry the caller leaves the row pending for a later pass.
        """
        deadline = asyncio.get_event_loop().time() + _READINESS_PASS_BUDGET_SEC
        last: dict[str, Any] | None = None
        ready = total = 0
        while True:
            status = await self._probe_serve(client, head_node_id, app_name, runtime_bundle)
            entry = _serve_app_entry(status, app_name)
            if entry is not None:
                last = entry
                ready, total = _replica_counts(entry)
                app_status = (entry.get("status") or "").upper()
                if app_status in ("DEPLOY_FAILED", "UNHEALTHY"):
                    return entry, ready, total  # decided by the caller; no point polling
                if ready >= 1:
                    # Serving. While copies are added Ray reports DEPLOYING, and
                    # waiting for RUNNING held the whole pass for its full
                    # budget while a copy was answering requests. The caller
                    # keeps the row queued until the count is reached.
                    return entry, ready, total

            if asyncio.get_event_loop().time() > deadline:
                return last, ready, total
            await asyncio.sleep(_READINESS_POLL_SEC)

    async def _probe_serve(
        self,
        client: RayClusterClient,
        head_node_id: uuid.UUID,
        app_name: str,
        runtime_bundle: dict[str, Any] | None = None,
    ) -> Any:
        """Best-effort Serve status probe; ``None`` when the probe itself errors."""
        try:
            return await client.probe_serve(
                head_node_id=head_node_id,
                runtime_bundle=runtime_bundle,
            )
        except Exception as exc:  # noqa: BLE001 - probe never wedges the loop
            log.warning("probe_serve for %s failed: %s", app_name, exc)
            return None

    def _environment_config(self, facts: _DeploymentFacts) -> RayEnvironmentConfig:
        raw = (facts.environment.config_json or {}) if facts.environment else {}
        try:
            config = RayEnvironmentConfig.model_validate(raw)
        except Exception:  # noqa: BLE001 - a bad env config must not break deploys
            return RayEnvironmentConfig()
        if getattr(facts, "serve_host_refused", False):
            config.serve_http_host = None
        return config

    async def _check_pinned_serve_host(self, session, facts: _DeploymentFacts) -> None:
        """Ignore a pinned ``serve_http_host`` that is not one of the cluster's own.

        The pin is the address every chat for the cluster's models is sent to.
        The API refuses a foreign one now; a cluster saved before that keeps it
        in its config, and this is where it stops being followed.
        """
        host = self._environment_config(facts).serve_http_host
        if not host or facts.environment is None:
            return
        try:
            check_environment_config(
                {"serve_http_host": host},
                machine_addresses=await machine_addresses(session, facts.environment),
            )
        except EnvironmentConfigRefused as exc:
            log.warning("Ignoring the cluster's serve_http_host: %s", exc)
            facts.serve_host_refused = True

    def _serve_options(self, facts: _DeploymentFacts) -> dict[str, Any]:
        """Serve HTTP proxy placement for the environment (F13).

        Where a proxy *binds* and where clients *reach* it are two different
        questions, and this used to answer both with one value: under
        ``HeadOnly`` it passed the head node's management IP as the bind
        address.  That is wrong in two independent ways.

        First, a socket can only bind an address that exists on the machine it
        is running on, and the backend does not choose that machine -- Ray
        does.  Hand it a specific IP and every proxy that lands anywhere else
        dies with ``EADDRNOTAVAIL``, retries, and dies again; Serve reports
        only "Failed to update the deployments", so the real cause is three
        log files away.

        Second, on a cluster bound to a separate fabric the management IP is
        not the address Ray nodes carry at all, so the bind can fail even on
        the node we meant.

        So the bind is always the wildcard, and the routable address clients
        use is resolved separately in :meth:`_publish_endpoint`.  A wildcard
        bind on the head still answers on the head's address; it simply also
        survives Ray placing the proxy somewhere we did not predict.
        """
        cfg = self._environment_config(facts)
        location = cfg.serve_proxy_location or "HeadOnly"
        # Kept as an escape hatch for an operator pinning a specific
        # interface, but never derived -- deriving it is what broke.
        host = cfg.serve_http_host or _WILDCARD_BIND
        if cfg.serve_http_host:
            log.warning(
                "Environment pins serve_http_host=%s; the Serve proxy will fail "
                "to start on any node without that address.",
                cfg.serve_http_host,
            )
        if getattr(facts, "model_tls", False):
            # Serve on the loopback address; the head's model-TLS proxy serves
            # the published port in front of it. Applies when Serve starts --
            # a Serve already listening on the network is reported by the
            # agent and published as it is (see _publish_endpoint).
            public = int(cfg.serve_http_port)
            internal = machine_tls.internal_port(public)
            return {
                "proxy_location": location,
                "http_options": {"host": "127.0.0.1", "port": internal},
                "model_tls": {"public_port": public, "internal_port": internal},
            }
        # On the network without the proxy: only where the cluster allows it
        # (ASVS 5.0 V12.3.1). A loopback pin needs no permission.
        if (host in _WILDCARD_BINDS or not is_loopback(host)) and not cfg.serve_open_listener:
            raise ServeListenerRefusedError(getattr(facts, "model_tls_off", None) or "switched_off")
        return {
            "proxy_location": location,
            "http_options": {"host": host, "port": int(cfg.serve_http_port)},
        }

    # ------------------------------------------------------------------
    # Endpoints
    # ------------------------------------------------------------------

    async def _publish_endpoint(
        self,
        session,
        deployment: InferenceDeployment,
        facts: _DeploymentFacts,
        app_name: str,
        *,
        ready_replicas: int,
    ) -> None:
        """Publish (or refresh) the logical OpenAI endpoint for a RUNNING app."""
        endpoint_dao: EndpointDAO = EndpointDAO(session)
        path = str(((facts.spec_data or {}).get("service") or {}).get("path") or "/v1")
        # The OpenAI ingress on the head's Serve proxy is the single published
        # upstream; the app is mounted at route prefix ``/<app_name>`` (the
        # agent sets it), so the base URL is <proxy>/<app_name><path>.
        cfg = self._environment_config(facts)
        head = facts.head_host or (facts.environment.address if facts.environment else None) or "head"
        # Take the prefix the agent reported rather than assuming it.  This
        # published "/<app>" while the container path was mounting at "/",
        # so the address in the UI returned 404 for a model that was serving
        # perfectly well one path up.
        prefix = _reported_route_prefix(deployment) or f"/{app_name}"
        # What the agent says it did wins over what was asked: Serve binds
        # once, so a cluster whose Serve predates model TLS keeps listening on
        # the network until it is moved (shutdown_serve), and that is where
        # its models are reached meanwhile.
        run = _reported_run(deployment)
        tls = run.get("model_tls") if isinstance(run.get("model_tls"), dict) else {}
        served = run.get("serve_http") if isinstance(run.get("serve_http"), dict) else {}
        machine = bool(tls.get("protected"))
        if machine:
            address = f"https://{in_url(head)}:{int(tls.get('public_port') or cfg.serve_http_port)}{prefix}"
        else:
            host = cfg.serve_http_host or head
            port = int(served.get("port") or cfg.serve_http_port)
            if str(served.get("host") or "") in ("127.0.0.1", "::1", "localhost"):
                port = int(cfg.serve_http_port)  # never publish a loopback-only port
            address = f"http://{in_url(host)}:{port}{prefix}"

        existing = await endpoint_dao.list_for_deployment(deployment.id)
        target = next(
            (e for e in existing if e.name == "openai"), None
        )
        published = {
            "app": app_name,
            "driver": "ray",
            # What Serve serves the model as: the compiler's request-safe id. The
            # display name went out as it was, and a name with a space in it
            # would have been refused by the server it named.
            "model": _sanitize_model_id(facts.model.display_name, getattr(facts, "hf_repo_id", None)),
            "ready_replicas": ready_replicas,
            "path": path,
            "base_url": f"{address}{path}",
            # Reached with the gateway's machine certificate (gateway_sync).
            "machine_tls": machine,
            # Serve predates model TLS on this cluster: moving it is one
            # administrator action (``move_behind_model_tls``).
            "model_tls_pending": bool(getattr(facts, "model_tls", False) and not machine),
            # How the answers are watermarked (algorithm, key version, context
            # width), for the gateway's receipts; None without the watermark.
            "watermark": (deployment.observed_status_json or {}).get("applied_watermark"),
        }
        if target is None:
            await endpoint_dao.create(
                deployment.id,
                name="openai",
                address=address,
                path=path,
                status=EndpointStatus.PUBLISHED,
            )
            target = next(
                e for e in await endpoint_dao.list_for_deployment(deployment.id) if e.name == "openai"
            )
        await endpoint_dao.update(
            target.id,
            address=address,
            status=EndpointStatus.PUBLISHED,
            status_message=f"running on {app_name} ({ready_replicas} ready)",
            published=published,
        )

    async def _retire_endpoints(self, session, deployment_id: uuid.UUID) -> None:
        """Mark the deployment's endpoints RETIRED on a converged delete/stop."""
        endpoint_dao: EndpointDAO = EndpointDAO(session)
        for endpoint in await endpoint_dao.list_for_deployment(deployment_id):
            await endpoint_dao.update(
                endpoint.id,
                status=EndpointStatus.RETIRED,
                status_message="deployment converged to deleted/stopped",
            )

    # ------------------------------------------------------------------
    # Observation
    # ------------------------------------------------------------------

    def _client_for(self, node_control: "NodeControlService") -> RayClusterClient:
        return RayClusterClient(node_control)

    async def _gone(self, client: RayClusterClient, deployment: InferenceDeployment, facts: "_DeploymentFacts") -> bool:
        """Whether an applied app has to be applied again.

        Only when it is not there to serve: its cluster's head was started
        again since it was applied (a new head has no Serve applications), or
        Serve answers without it, or answers that it is not running at all.
        A probe that could not look is not a reason: the app is left alone.
        """
        observed = deployment.observed_status_json or {}
        current_head = _cluster_head(facts.environment)
        applied_head = observed.get("applied_head")
        if applied_head and current_head and applied_head != current_head:
            return True
        status = await self._probe_serve(
            client, facts.head_node_id, facts.app_name, facts.runtime_bundle_payload
        )
        if status is not None and status.alive:
            if _apply_again(_serve_app_entry(status, facts.app_name)):
                return True
        elif status is not None and _no_serve_instance(status.detail):
            return True
        if current_head and not applied_head:
            self._remember_head(deployment, current_head)
        return False

    @staticmethod
    async def _commit_progress(session) -> None:
        try:
            await session.commit()
        except Exception:  # noqa: BLE001 - progress text is not worth failing an apply over
            log.debug("Could not commit deployment progress", exc_info=True)

    @staticmethod
    def _remember_head(deployment: InferenceDeployment, head: str) -> None:
        observed = dict(deployment.observed_status_json or {})
        observed["applied_head"] = head
        deployment.observed_status_json = observed

    async def _observe_on_unready_cluster(
        self, session, deployment: InferenceDeployment, facts: "_DeploymentFacts", node_control,
    ) -> None:
        """Report a deployment that was serving, on a cluster that is not ready.

        It used to go to PENDING with the counts it had, so a model whose
        cluster had lost its head kept reading two ready copies and kept being
        routed to. What the cluster last said decides it now:

        * the head is down -- nothing serves, whatever the count was: zero,
          which stops the gateway routing to it;
        * the head answers (a worker dropped out) -- ask Serve and report
          that: one copy of two still serves, and stays routable;
        * the cluster could not be looked at (its head machine is offline) --
          nothing is known, so the counts stay and the message says so.

        Nothing is applied: the deployment reconciler does that once the
        cluster is ready again, and re-applies if the head changed meanwhile.
        """
        environment = facts.environment
        about = getattr(environment, "status_message", None) or (
            f"The cluster is {getattr(environment, 'status', 'not ready')}."
        )
        cluster = ((getattr(environment, "observed_status_json", None) or {}).get("cluster")) or {}
        wanted = _copies_wanted(facts.spec_data)[0]
        observed = {"reconciled": False, "reason": "cluster not ready", "app": facts.app_name}

        # Observed, each of these: DEGRADED keeps the row in the queue on its
        # own, and leaving the generation behind read "checking now" on the
        # page for as long as the cluster was down.
        if cluster.get("observed", True) and not cluster.get("alive"):
            self._observe(
                deployment, DeploymentPhase.DEGRADED,
                f"Not serving. {about}", False,
                observed=observed,
                ready_replicas=0, total_replicas=wanted,
            )
            return

        # A head the cluster already suspects is not asked again from here:
        # against a dead one each question takes 30 s, and it is the cluster's
        # own look that has to get through.
        recovery = (getattr(environment, "observed_status_json", None) or {}).get("recovery") or {}
        head_suspect = recovery.get("kind") == "head"
        entry = None
        if cluster.get("alive") and not head_suspect:
            status = await self._probe_serve(
                self._client_for(node_control), facts.head_node_id, facts.app_name,
                facts.runtime_bundle_payload,
            )
            if status is not None and status.alive:
                entry = _serve_app_entry(status, facts.app_name)
        if entry is None:
            self._observe(
                deployment, DeploymentPhase.DEGRADED,
                f"Cannot check the model right now. {about}", False,
                observed=observed,
            )
            return
        ready, _total = _replica_counts(entry)
        serving = (
            f"Serving on {ready} of {_plural(wanted, 'copy')}." if ready else "Not serving."
        )
        self._observe(
            deployment, DeploymentPhase.DEGRADED,
            f"{serving} {about}", False,
            observed={**observed, "app_status": entry.get("status"), "ready_replicas": ready},
            ready_replicas=ready, total_replicas=wanted,
        )

    @staticmethod
    async def _retry_issued(session: Any, facts: _DeploymentFacts, node_id: str) -> bool:
        """Whether the coordinator has just re-issued the copy that failed on *node_id*.

        ``ensure`` answers with the readiness it read before acting, so a node
        it retried still reads as failed there; its row says otherwise.
        """
        from faden_backend.db.dao.inference_dao import ModelAvailabilityDAO  # noqa: PLC0415
        from faden_backend.db.models.inference import ModelAvailabilityStatus  # noqa: PLC0415

        try:
            row = await ModelAvailabilityDAO(session).get(facts.model.id, uuid.UUID(node_id))
        except ValueError:
            return False
        return row is not None and row.status != ModelAvailabilityStatus.FAILED.value

    async def _stop_failed_start(
        self,
        deployment: InferenceDeployment,
        facts: "_DeploymentFacts",
        client: RayClusterClient,
        cause: str,
        *,
        config_hash: str,
    ) -> None:
        """Take the app off Serve before its next attempt and say why, as FAILED.

        Out of the queue like any FAILED deployment: a spec change or a
        requested reconcile applies it again.
        """
        try:
            await client.delete_serve_app(
                head_node_id=facts.head_node_id,
                app_name=facts.app_name,
                runtime_bundle=facts.runtime_bundle_payload,
            )
        except RayCommandError as exc:
            log.warning("Stopping %s after a failed start: %s", facts.app_name, exc.detail)
        self._observe(
            deployment, DeploymentPhase.FAILED,
            f"Start failed: {cause}. Not tried again: this error comes back on every attempt.", False,
            observed={"reconciled": False, "reason": "start-failed", "app": facts.app_name},
            config_hash=config_hash,
            ready_replicas=0,
            total_replicas=0,
        )

    def _observe_stopping(
        self,
        deployment: InferenceDeployment,
        app_name: str,
        action_name: str,
        reason: str | None,
    ) -> bool:
        """Serve has not removed *app_name* yet: still stopping, or failed once past the deadline.

        Stopping stays in the reconciler's queue (not observed), so the next
        pass asks again -- by then the copies have usually let go and the
        application is gone. The clock runs from the first pass that found
        it still there, for this generation of the deployment. True once it
        has given up.
        """
        now = datetime.now(tz=UTC)
        status = dict(deployment.observed_status_json or {})
        since = now
        if status.get("stopping_generation") == deployment.generation:
            try:
                since = datetime.fromisoformat(str(status.get("stopping_since")))
            except ValueError:
                since = now
        waited = (now - since).total_seconds()
        observed = {"reconciled": False, "action": action_name, "app": app_name, "reason": reason}
        if waited < STOP_DEADLINE_SEC:
            status["stopping_since"] = since.isoformat()
            status["stopping_generation"] = deployment.generation
            deployment.observed_status_json = status
            self._observe(
                deployment, DeploymentPhase.STOPPING,
                f"serve.delete({app_name}) not done yet" + (f": {reason}" if reason else ""),
                False,
                observed=observed,
                mark_observed=False,
            )
            return False
        # Given up on: a stop asked for again starts a new wait.
        status.pop("stopping_since", None)
        status.pop("stopping_generation", None)
        deployment.observed_status_json = status
        self._observe(
            deployment, DeploymentPhase.FAILED,
            f"serve.delete({app_name}) did not finish within {int(STOP_DEADLINE_SEC // 60)} minutes"
            + (f": {reason}" if reason else ""),
            False,
            observed=observed,
        )
        return True

    def _observe(
        self,
        deployment: InferenceDeployment,
        phase: DeploymentPhase,
        phase_message: str,
        reconciled: bool,
        *,
        observed: dict[str, Any] | None = None,
        mark_observed: bool = True,
        ready_replicas: int | None = None,
        total_replicas: int | None = None,
        config_hash: str | None = None,
    ) -> None:
        """Record the pass's observation on the row (attribute mutation only).

        Mirrors ``RayEnvironmentManager._observe``: the manager owns the row's
        observed state and the caller commits.  ``mark_observed=False`` keeps
        ``observed_generation`` behind ``generation`` so the row stays in the
        pending queue for a later pass (mutation succeeded but readiness not
        yet observed — it converges on the next pass).
        """
        payload = dict(observed or {})
        payload.setdefault("reconciled", bool(reconciled))
        payload.setdefault("driver", "ray")
        if phase == DeploymentPhase.RUNNING:
            # Serving with settings only a superuser may set that none approved
            # (saved before the stamp): it goes on serving, and says why it
            # would not start again (``engine_guard.approve_spec``).
            spec = deployment.spec_json if isinstance(deployment.spec_json, dict) else {}
            missing = engine_guard.unapproved(spec)
            if missing:
                phase = DeploymentPhase.DEGRADED
                phase_message = (
                    "Serving, but no administrator has approved these settings, which only an "
                    "administrator may set: " + ", ".join(missing) + ". It does not start again until an "
                    "administrator saves it, or the settings are removed."
                    + (f" ({phase_message})" if phase_message else "")
                )
                payload["unapproved"] = missing
        observed_status = dict(deployment.observed_status_json or {})
        observed_status["observation"] = payload
        if config_hash:
            observed_status["applied_config_hash"] = config_hash
            # The generation that config belongs to: once it matches, later
            # passes only look (see step 3a).
            observed_status["applied_generation"] = deployment.generation
        if mark_observed:
            deployment.observed_generation = deployment.generation
        if phase == DeploymentPhase.FAILED:
            # Nothing of a failed deployment is routed. The count it had while
            # it served stayed on the row, and publication goes by the count:
            # the pass that failed it published it again as healthy.
            ready_replicas = 0
        deployment.phase = phase.value
        deployment.phase_message = phase_message
        deployment.observed_status_json = observed_status
        if ready_replicas is not None:
            deployment.ready_replicas = ready_replicas
        if total_replicas is not None:
            deployment.total_replicas = total_replicas


__all__ = [
    "RayDeploymentManager",
    "app_name_for",
    "shape_hash",
]
