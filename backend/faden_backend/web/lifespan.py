import asyncio
import json
import logging
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI
from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.aio_pika import AioPikaInstrumentor
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import (
    DEPLOYMENT_ENVIRONMENT,
    SERVICE_NAME,
    TELEMETRY_SDK_LANGUAGE,
    Resource,
)
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from prometheus_fastapi_instrumentator.instrumentation import (
    PrometheusFastApiInstrumentator,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from taskiq.instrumentation import TaskiqInstrumentor

from faden_backend.db.connection_budget import check_connection_budget
from faden_backend.services.docker.client import DockerService
from faden_backend.services.llm import runtime_network
from faden_backend.services.llm.gateway_sync import GatewaySyncService
from faden_backend.services.llm.service import LLMService
from faden_backend.services.notifications import (
    GatewayAlertMonitor,
    NotificationDispatcher,
)
from faden_backend.services.rabbit.lifespan import init_rabbit, shutdown_rabbit
from faden_backend.services.system_settings import runtime_sync
from faden_backend.services.system_settings.runtime_mapping import (
    get_runtime_secret_key_map,
    get_runtime_value_key_map,
    runtime_target,
    register_runtime_secret_key,
    register_runtime_value_key,
)
from faden_backend.services.observability.live import LiveTraces
from faden_backend.services.tls import build_asyncpg_ssl, build_redis_ssl_kwargs
from faden_backend.settings import settings
from faden_backend.tkq import broker
from faden_backend.web import otlp
from faden_backend.web.middleware import keep_runtimes_network_outermost
from faden_backend.services.tls import default_httpx_verify

log = logging.getLogger(__name__)

# ── Optional EE plugin ────────────────────────────────────────────
try:
    from faden_ee import setup_ee, teardown_ee  # type: ignore[import-untyped]
    from faden_ee.plugins.backend import backend_plugin  # type: ignore[import-untyped]

    _EE_AVAILABLE = True
except ImportError:  # pragma: no cover
    _EE_AVAILABLE = False
# ──────────────────────────────────────────────────────────────────

def register_hydration_key(key: str, attr: str, *, target: Any = None) -> None:
    """Register an additional runtime value key for DB hydration (used by EE plugins); onto *target*."""
    register_runtime_value_key(key, attr, target=target)


def register_hydration_secret(key: str, attr: str, *, target: Any = None) -> None:
    """Register an additional runtime secret key for DB hydration (used by EE plugins); onto *target*."""
    register_runtime_secret_key(key, attr, target=target)


def _setup_db(app: FastAPI) -> None:  # pragma: no cover
    """
    Creates connection to the database.

    This function creates SQLAlchemy engine instance,
    session_factory for creating sessions
    and stores them in the application's state property.

    :param app: fastAPI application.
    """
    engine = create_async_engine(
        str(settings.db_url),
        echo=settings.db_echo,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        connect_args={"ssl": build_asyncpg_ssl(settings.db_ssl_mode, settings.db_ssl_ca_bundle)},
    )
    session_factory = async_sessionmaker(
        engine,
        expire_on_commit=False,
    )
    app.state.db_engine = engine
    app.state.db_session_factory = session_factory
    graph_engine = create_async_engine(
        str(settings.llm_graph_db_url),
        echo=False,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        connect_args={"ssl": build_asyncpg_ssl(settings.db_ssl_mode, settings.db_ssl_ca_bundle)},
    )
    app.state.llm_graph_trace_engine = graph_engine
    app.state.llm_graph_trace_session_factory = async_sessionmaker(
        graph_engine,
        expire_on_commit=False,
    )


async def _ensure_api_secret_read_grants(app: FastAPI) -> None:  # pragma: no cover
    """Ensure faden_gateway DB role can read backend secret settings.

    faden_gateway loads its JWT verification secret from
    ``faden_backend.system_setting_secret`` at startup. If the
    ``llm_user`` role lacks SELECT rights, API falls back to empty secret
    and returns ``JWT secret is not configured``.
    """
    from sqlalchemy import text  # noqa: PLC0415

    async with app.state.db_session_factory() as session:
        try:
            role_exists = await session.execute(
                text("SELECT 1 FROM pg_roles WHERE rolname = 'llm_user'"),
            )
            if role_exists.scalar_one_or_none() is None:
                # The usual case: installs no longer have it (shared/initdb), and the gateway reads as POSTGRES_USER.
                log.debug("Role 'llm_user' not found; skipping API secret-read grants.")
                await session.rollback()
                return
            await session.execute(text("GRANT USAGE ON SCHEMA public TO llm_user"))
            await session.execute(text("GRANT SELECT ON TABLE system_setting_secret TO llm_user"))
            await session.execute(
                text(
                    "ALTER DEFAULT PRIVILEGES FOR ROLE faden_backend IN SCHEMA public "
                    "GRANT SELECT ON TABLES TO llm_user",
                ),
            )
            await session.commit()
        except Exception:
            await session.rollback()
            log.exception("Failed to ensure llm_user secret-read grants.")


def setup_opentelemetry(app: FastAPI) -> None:  # pragma: no cover
    """
    Enables opentelemetry instrumentation.

    :param app: current application.
    """
    if not settings.opentelemetry_endpoint:
        return
    # Encrypted unless on this machine or allowed in plain; no queries (web/otlp.py).
    insecure = otlp.plain(
        settings.opentelemetry_endpoint, insecure=settings.opentelemetry_insecure,
    )

    otlp_resource = Resource(
        attributes={
            SERVICE_NAME: "faden-backend",
            TELEMETRY_SDK_LANGUAGE: "python",
            DEPLOYMENT_ENVIRONMENT: settings.environment,
        }
    )

    tracer_provider = TracerProvider(resource=otlp_resource)

    tracer_provider.add_span_processor(
        BatchSpanProcessor(
            otlp.WithoutQueries(
                OTLPSpanExporter(endpoint=settings.opentelemetry_endpoint, insecure=insecure),
            ),
        )
    )
    trace.set_tracer_provider(tracer_provider=tracer_provider)

    meter_provider = MeterProvider(
        resource=otlp_resource,
        metric_readers=[
            (
                PeriodicExportingMetricReader(
                    OTLPMetricExporter(
                        endpoint=settings.opentelemetry_endpoint,
                        insecure=insecure,
                    ),
                )
            ),
        ],
    )
    metrics.set_meter_provider(meter_provider)

    logger_provider = LoggerProvider(resource=otlp_resource)
    logger_provider.add_log_record_processor(
        otlp.LogsWithoutQueries(
            BatchLogRecordProcessor(
                OTLPLogExporter(endpoint=settings.opentelemetry_endpoint, insecure=insecure),
            ),
        ),
    )
    logging.getLogger().addHandler(
        LoggingHandler(
            # As the service's own log, not every debug line.
            level=logging.getLevelNamesMapping()[settings.log_level.value],
            logger_provider=logger_provider,
        ),
    )

    excluded_endpoints = [
        app.url_path_for("health_check"),
        app.url_path_for("openapi"),
        app.url_path_for("swagger_ui_html"),
        app.url_path_for("swagger_ui_redirect"),
        app.url_path_for("redoc_html"),
        "/metrics",
    ]

    FastAPIInstrumentor().instrument_app(
        app,
        tracer_provider=tracer_provider,
        excluded_urls=",".join(excluded_endpoints),
    )
    SQLAlchemyInstrumentor().instrument(
        tracer_provider=tracer_provider,
        engine=app.state.db_engine.sync_engine,
    )
    AioPikaInstrumentor().instrument(
        tracer_provider=tracer_provider,
    )
    TaskiqInstrumentor().instrument_broker(
        broker,
        tracer_provider=tracer_provider,
    )


def stop_opentelemetry(app: FastAPI) -> None:  # pragma: no cover
    """
    Disables opentelemetry instrumentation.

    :param app: current application.
    """
    if not settings.opentelemetry_endpoint:
        return

    FastAPIInstrumentor().uninstrument_app(app)
    SQLAlchemyInstrumentor().uninstrument()
    AioPikaInstrumentor().uninstrument()
    TaskiqInstrumentor().uninstrument_broker(broker)


def setup_prometheus(app: FastAPI) -> None:  # pragma: no cover
    """
    Enables prometheus integration.

    :param app: current application.
    """
    PrometheusFastApiInstrumentator(should_group_status_codes=False).instrument(
        app,
    ).expose(app, should_gzip=True, name="prometheus_metrics")


async def _load_runtime_settings_from_db(app: FastAPI) -> None:  # pragma: no cover
    """Load runtime settings from DB-backed system_setting tables."""
    from faden_backend.services.system_settings.crypto import SettingsCrypto  # noqa: PLC0415

    async with app.state.db_session_factory() as session:
        from sqlalchemy import text  # noqa: PLC0415

        try:
            runtime_value_keys = get_runtime_value_key_map()
            rows = await session.execute(
                text("SELECT key, value_json FROM system_setting_value"),
            )
            for row in rows.mappings():
                db_key = str(row["key"])
                attr_name = runtime_value_keys.get(db_key)
                if attr_name is None:
                    continue
                value = _extract_setting_value(row["value_json"])
                # Skip empty/blank strings so the code-level default is preserved.
                if isinstance(value, str) and not value.strip():
                    continue
                log.debug("DB hydration: %s -> %s = %r", db_key, attr_name, value)
                object.__setattr__(runtime_target(db_key), attr_name, value)
        except Exception:
            log.exception("Failed to load runtime value settings from DB.")

        if not settings.settings_master_key:
            log.warning("SETTINGS_MASTER_KEY is empty – cannot load secret runtime settings from DB.")
            return

        crypto = SettingsCrypto.from_settings()
        try:
            runtime_secret_keys = get_runtime_secret_key_map()
            rows = await session.execute(
                text("SELECT key, ciphertext FROM system_setting_secret"),
            )
            for row in rows.mappings():
                db_key = str(row["key"])
                attr_name = runtime_secret_keys.get(db_key)
                if attr_name is None:
                    continue
                try:
                    plaintext = crypto.decrypt(str(row["ciphertext"]))
                except Exception:
                    log.exception("Failed to decrypt secret '%s'.", db_key)
                    continue
                object.__setattr__(runtime_target(db_key), attr_name, plaintext)
        except Exception:
            log.exception("Failed to load runtime secret settings from DB.")


def _extract_setting_value(value_json: object) -> object:
    """Unwrap {'value': ...} payloads stored in system_setting_value."""
    if isinstance(value_json, dict):
        return value_json.get("value", value_json)
    return value_json


async def _start_notification_runtime(app: FastAPI) -> None:
    """Start background notification dispatcher and gateway alert monitor.

    The dispatcher hands mail to ``registry.mail_sender``; without one (core) it only deletes what expired.
    """
    try:
        dispatcher = NotificationDispatcher(session_factory=app.state.db_session_factory)
        dispatcher.start()
        app.state.notification_dispatcher = dispatcher

        gateway_session_factory = getattr(app.state, "llm_graph_trace_session_factory", None)
        if gateway_session_factory is None:
            return
        monitor = GatewayAlertMonitor(
            backend_session_factory=app.state.db_session_factory,
            gateway_session_factory=gateway_session_factory,
        )
        monitor.start()
        app.state.gateway_alert_monitor = monitor
    except Exception:
        log.exception("Failed to start notification runtime.")


async def _node_command_reaper_loop(app: FastAPI) -> None:
    """Periodically retire work that can no longer finish.

    Two things rot without this: in-flight commands whose agent will never
    answer, and stream sessions whose agent is gone. Neither reports an error
    anywhere -- they simply stay, and whatever waits on them waits forever.

    A command that is in flight (DISPATCHED/ACKED/RUNNING) with no live node
    connection cannot complete — the result frame is lost forever.  Without a
    reaper the command and any runtime it drives stay stuck "in flight"
    indefinitely.  Runs on a dedicated background task so the API stays
    responsive; skips the worker process which has no node connections.
    """
    interval_sec = 60
    # History is pruned hourly, not every pass: nothing about it is urgent.
    prune_every_sec = 3600
    last_prune = 0.0
    while True:
        session = None
        try:
            await asyncio.sleep(interval_sec)
            if broker.is_worker_process:
                return
            from faden_backend.db.dao.node_control_dao import (  # noqa: PLC0415
                NodeControlDAO,
            )
            from faden_backend.services.nodes.service import (  # noqa: PLC0415
                NodeControlService,
            )

            session = app.state.db_session_factory()
            async with session:
                dao = NodeControlDAO(session)
                llm_service = getattr(app.state, "llm_service", None)
                gateway_sync = getattr(llm_service, "gateway_sync", None)
                service = NodeControlService(
                    dao=dao,
                    pepper=settings.machine_pepper,
                    enrollment_ttl_minutes=settings.node_enrollment_ttl_minutes,
                    default_command_timeout_sec=settings.node_command_default_timeout_sec,
                    gateway_sync=gateway_sync,
                )
                reaped = await service.reap_stale_commands()
                # Sessions that stopped heartbeating are closed in the same
                # pass: a row that still says "connected" makes a node look
                # like it has more agents attached than it does, which is
                # precisely what hides a duplicate agent.
                closed = await service.close_stale_sessions()
                # Downloads whose worker went away, found the same way: by
                # a heartbeat that stopped. A deployment waiting for one
                # starts it again, and it resumes.
                from faden_backend.services.llm.downloads import (  # noqa: PLC0415
                    interrupt_stale_downloads,
                )

                interrupted = await interrupt_stale_downloads(session)
                if reaped or closed or interrupted:
                    await session.commit()
                if time.monotonic() - last_prune >= prune_every_sec:
                    last_prune = time.monotonic()
                    pruned = await service.prune_history(
                        inventory_hours=settings.node_inventory_retention_hours,
                        command_days=settings.node_command_retention_days,
                        event_days=settings.node_event_retention_days,
                    )
                    if any(pruned.values()):
                        log.info("Pruned machine history: %s", pruned)
                    # Sent notifications hold live password-reset links: kept a week, then gone.
                    from faden_backend.services.notifications.retention import (  # noqa: PLC0415
                        prune_sent_notifications,
                    )

                    if dropped := await prune_sent_notifications(session):
                        log.info("Deleted %d sent notification(s) older than a week", dropped)
                    # Each use of an API token: kept for the retention period (GDPR Art. 5(1)(e)).
                    from faden_backend.services import api_token_uses  # noqa: PLC0415

                    days = settings.api_token_use_retention_days
                    if dropped := await api_token_uses.delete_older_than(session, days):
                        await session.commit()
                        log.info("Deleted %d API token use(s) past their retention period", dropped)
        except asyncio.CancelledError:
            raise
        except Exception:
            if session is not None:
                try:
                    await session.rollback()
                except Exception:
                    pass
            log.exception("Node command reaper pass failed.")


def _start_command_notify_listener(app: FastAPI) -> None:
    """Hold a Postgres LISTEN open so queued commands dispatch immediately."""
    from faden_backend.services.nodes.wakeup import (  # noqa: PLC0415
        dsn_for_asyncpg,
        get_command_notifier,
    )

    if broker.is_worker_process:
        return
    notifier = get_command_notifier()
    try:
        notifier.start_listener(dsn_for_asyncpg(settings.db_url))
    except Exception:  # noqa: BLE001 - dispatch still works, just pull-paced
        log.warning("Could not start the node-command listener", exc_info=True)
        return
    app.state.command_notifier = notifier


def _start_node_command_reaper(app: FastAPI) -> None:
    """Launch the reaper background task (no-op for the worker process)."""
    if broker.is_worker_process:
        return
    task = asyncio.create_task(_node_command_reaper_loop(app), name="node_command_reaper")
    app.state.node_command_reaper = task


async def _inference_reconciler_loop(app: FastAPI) -> None:
    """Periodically reconcile inference environments and deployments.

    Each pass loads only the environments and deployments whose ``observed_generation`` lags
    ``generation`` (or in active transition phases), so the loop is driven by change -- plus a
    health check every ``inference_health_check_sec`` that queues the stable ones for a look.
    Protected by PostgreSQL advisory lock across multi-replica backends.
    """
    from sqlalchemy import text  # noqa: PLC0415

    from faden_backend.services.inference.wakeup import wait_for_work  # noqa: PLC0415

    interval_sec = 30
    lock_sql = "hashtext('faden.inference_reconciler')"
    while True:
        try:
            # Sleeps the interval, or less when a change commits: a scale
            # request waited out the whole tick before anything happened.
            await wait_for_work(interval_sec)
            if broker.is_worker_process:
                return

            engine = app.state.db_engine
            if engine.dialect.name != "postgresql":
                await _run_inference_reconcile_pass(app)
                continue

            # Every uvicorn worker runs this loop; only the lock holder acts.
            # Session-level advisory locks belong to the *connection*, so hold
            # one dedicated connection for the whole pass and unlock on it —
            # through a pooled session the lock would leak with the connection.
            async with engine.connect() as lock_conn:
                acquired = (
                    await lock_conn.execute(text(f"SELECT pg_try_advisory_lock({lock_sql})"))
                ).scalar()
                # End the implicit transaction; the session-level lock persists.
                await lock_conn.commit()
                if not acquired:
                    continue
                try:
                    await _run_inference_reconcile_pass(app)
                finally:
                    await lock_conn.execute(text(f"SELECT pg_advisory_unlock({lock_sql})"))
                    await lock_conn.commit()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Inference reconciler pass failed.")


#: When the reconciler last queued its health checks (monotonic seconds).
_last_health_check: float | None = None
#: Whether this process has looked at the routes of failed deployments yet.
_failed_routes_looked_at = False


def _health_check_due() -> bool:
    """Whether it is time to look at the clusters and models that are up.

    Due on the first pass after startup, too: a backend that restarts has
    not seen its clusters since before it went down.
    """
    global _last_health_check  # noqa: PLW0603
    interval = settings.inference_health_check_sec
    if interval <= 0:
        return False
    now = time.monotonic()
    if _last_health_check is not None and now - _last_health_check < interval:
        return False
    _last_health_check = now
    return True


async def _queue_health_checks(session: Any) -> None:
    """Queue every cluster that is up and every model that is serving.

    Neither was ever looked at again once it got there: a stable row does
    not re-enter the queue, which is right for work and wrong for health. A
    Ray head that died left its cluster "ready" and its models "running"
    for as long as nobody touched them, with every request failing. The
    passes these trigger are observations -- a cluster that came up at its
    generation is probed rather than started again, and a deployment whose
    config is applied is observed rather than re-applied.
    """
    from sqlalchemy import select  # noqa: PLC0415

    from faden_backend.db.models.inference import (  # noqa: PLC0415
        DeploymentDesiredState,
        DeploymentPhase,
        EnvironmentStatus,
        InferenceDeployment,
        InferenceEnvironment,
    )
    from faden_backend.services.inference.service import (  # noqa: PLC0415
        _queue_for_reconcile,
    )

    environments = await session.execute(
        select(InferenceEnvironment).where(
            InferenceEnvironment.desired_state == "running",
            InferenceEnvironment.status == EnvironmentStatus.READY.value,
            InferenceEnvironment.observed_generation >= InferenceEnvironment.generation,
        )
    )
    deployments = await session.execute(
        select(InferenceDeployment).where(
            InferenceDeployment.desired_state == DeploymentDesiredState.ACTIVE.value,
            # A degraded model serves too: some of its copies, or with settings
            # an administrator has yet to approve.
            InferenceDeployment.phase.in_((DeploymentPhase.RUNNING.value, DeploymentPhase.DEGRADED.value)),
            InferenceDeployment.observed_generation >= InferenceDeployment.generation,
        )
    )
    for row in [*environments.scalars(), *deployments.scalars()]:
        _queue_for_reconcile(row)


async def _run_inference_reconcile_pass(app: FastAPI) -> None:
    """One reconcile pass: environments first, then deployments.

    On the health interval, remote runtimes are probed too; found containers
    are followed on every pass.

    The context gets the session *factory* so node commands are issued and
    polled in their own short transactions (visible to the node stream
    handler immediately); the pass session only carries the rows' observed
    state and is committed after each resource.
    """
    from faden_backend.db.dao.inference_dao import (  # noqa: PLC0415
        DeploymentDAO,
        EnvironmentDAO,
    )

    factory = app.state.db_session_factory
    gateway_sync = getattr(getattr(app.state, "llm_service", None), "gateway_sync", None)
    async with factory() as session:
        due = _health_check_due()
        if due:
            await _queue_health_checks(session)
            await session.commit()
            await _follow_remote_runtimes(session, gateway_sync)
        # On the health interval, and on this process's first pass even with
        # the health checks switched off: an update has to take a deployment
        # an older release left failed and routed out of routing.
        if due or not _failed_routes_looked_at:
            await _unroute_failed_deployments(session, gateway_sync)
        env_ids = [e.id for e in await EnvironmentDAO(session).list_pending_observation()]
        dep_ids = [d.id for d in await DeploymentDAO(session).list_pending_observation()]
        if env_ids or dep_ids:
            await _reconcile_resources(session, factory, gateway_sync, env_ids, dep_ids)
        # Whether or not a cluster had work: this returned early when none
        # had, so on a server whose only routes were found containers, a
        # container that stopped stayed routed.
        await _follow_found_containers(session, gateway_sync)


async def _reconcile_resources(
    session: Any, factory: Any, gateway_sync: Any, env_ids: list[Any], dep_ids: list[Any],
) -> None:
    """Reconcile the environments and deployments that have work, each in its own commit."""
    from faden_backend.db.models.inference import (  # noqa: PLC0415
        InferenceDeployment,
        InferenceEnvironment,
    )
    from faden_backend.services.inference.reconciliation import (  # noqa: PLC0415
        ReconciliationContext,
        reconcile_deployment,
        reconcile_environment,
    )

    context = ReconciliationContext.for_session(session, session_factory=factory)
    if gateway_sync is not None:
        context.gateway_sync = gateway_sync
    # Rows are re-fetched by id: a rollback after one failed resource
    # expires every loaded object, and touching an expired attribute
    # would trigger implicit (non-async) IO.
    for env_id in env_ids:
        try:
            env = await session.get(InferenceEnvironment, env_id)
            if env is not None:
                await reconcile_environment(context, env)
            await session.commit()
        except Exception:
            log.exception("Failed to reconcile environment %s", env_id)
            await session.rollback()
    for dep_id in dep_ids:
        try:
            dep = await session.get(InferenceDeployment, dep_id)
            if dep is not None:
                await reconcile_deployment(context, dep)
            await session.commit()
        except Exception:
            log.exception("Failed to reconcile deployment %s", dep_id)
            await session.rollback()


async def _unroute_failed_deployments(session: Any, gateway_sync: Any) -> None:
    """Take failed deployments that are still routed out of routing; never fails the pass."""
    from faden_backend.services.inference.publication import (  # noqa: PLC0415
        unroute_failed_deployments,
    )

    global _failed_routes_looked_at  # noqa: PLW0603
    try:
        await unroute_failed_deployments(session, gateway_sync)
        await session.commit()
    except Exception:  # a look at routes never fails the pass
        log.exception("Could not look at the routes of failed deployments.")
        await session.rollback()
    _failed_routes_looked_at = True


async def _follow_remote_runtimes(session: Any, gateway_sync: Any) -> None:
    """Hold remote runtimes to whether their endpoints answer (services/llm/remote_health.py)."""
    from faden_backend.services.llm.remote_health import follow_remote_runtimes  # noqa: PLC0415

    try:
        await follow_remote_runtimes(session, gateway_sync)
    except Exception:  # never takes the reconciler down with it
        log.exception("Could not probe the remote runtimes")
        await session.rollback()


async def _follow_found_containers(session: Any, gateway_sync: Any) -> None:
    """Keep the routes of taken-over vLLM containers in line with the containers.

    A routed container that stopped is taken out of routing, and put back when
    it runs again; its state comes from the machine's latest inventory.
    """
    from faden_backend.services.inference.found import follow_containers  # noqa: PLC0415

    try:
        await follow_containers(session, gateway_sync)
        await session.commit()
    except Exception:  # noqa: BLE001 - never takes the reconciler down with it
        log.exception("Could not follow the routed vLLM containers")
        await session.rollback()


async def _prepare_runtime_image_exports(app: FastAPI) -> None:
    """Export the runtime images machines will ask for, and drop superseded exports.

    A node asking for the runtime image is served a file with a length, which
    is what makes the transfer resumable and its progress real. Building that
    file on the first request meant a silent wait of a minute or two before
    the first byte moved; doing it at startup means the first request finds
    it ready. Exports are keyed by image id, so this is a no-op after the
    first run until the image is rebuilt -- and the rebuild's predecessor,
    twelve gigabytes of it, is removed here rather than left to accumulate.

    Only what clusters run and each flavor's default is exported up front:
    a preview or an older runtime nobody chose is exported when a machine
    first asks for it, rather than costing twelve gigabytes each at every
    install. Their exports are kept all the same.
    """
    from sqlalchemy import select  # noqa: PLC0415

    from faden_backend.db.models.inference import InferenceEnvironment  # noqa: PLC0415
    from faden_backend.services.inference import bundles, image_cache  # noqa: PLC0415

    registry = bundles.default_bundle_registry
    try:
        async with app.state.db_session_factory() as session:
            clusters = (await session.execute(select(InferenceEnvironment))).scalars().all()
    except Exception:  # noqa: BLE001 - the defaults are still worth having ready
        log.exception("Could not read which runtimes the clusters run; exporting the defaults only")
        clusters = []
    wanted = [
        runtime
        for env in clusters
        for runtime in ((env.config_json or {}).get(bundles.RUNTIME_KEY), *bundles.started_runtimes(env).values())
        if runtime
    ] + sorted(registry.defaults())
    docker = getattr(app.state, "docker", None)
    held: dict[str, tuple[str, str, int]] = {}  # runtime id -> (ref, image id, size)
    for bundle in registry.list_bundles():
        ref = bundle.artifact_ref
        try:
            info = await docker.client.images.inspect(ref)
        except Exception:  # noqa: BLE001 - not held here; nodes get a 404 as before
            log.info("Runtime image %s is not on this server; nothing to export", ref)
            continue
        image_id = str(info.get("Id") or "")
        pinned = image_id == bundle.artifact_digest
        if not pinned and bundle.native is not None:
            # A native carrier is pinned by content: Docker's containerd store
            # reports the manifest digest as its Id, the classic store the config.
            layers = [str(x) for x in ((info.get("RootFS") or {}).get("Layers") or [])]
            pinned = bool(layers) and bundles.compute_rootfs_digest(layers) == bundle.native.rootfs_digest
        if not pinned:
            # The catalogue pins another build. Serving this one would only be
            # refused by every node, so do not spend the disk on exporting it.
            log.warning(
                "Runtime image %s here is %s but the catalogue pins %s; not exporting",
                ref, image_id, bundle.artifact_digest,
            )
            continue
        held[bundle.bundle_id] = (ref, image_id, int(info.get("Size") or 0))
    removed = image_cache.prune({image_id for _, image_id, _ in held.values()})
    if removed:
        log.info("Removed %d superseded runtime image export(s)", removed)
    for runtime_id in dict.fromkeys(wanted):
        if runtime_id not in held:
            continue
        ref, image_id, size = held[runtime_id]
        try:
            await image_cache.ensure_export(docker, ref, image_id, size)
        except Exception:  # noqa: BLE001 - served live instead, as before
            log.exception("Could not export runtime image %s", ref)


def _start_runtime_image_exports(app: FastAPI) -> None:
    if broker.is_worker_process:
        return
    app.state.runtime_image_exports = asyncio.create_task(
        _prepare_runtime_image_exports(app), name="runtime_image_exports"
    )


async def _move_runtime_ports(app: FastAPI) -> None:
    """Make Local Docker runtimes published on the network again, on 127.0.0.1 (services/llm/port_move.py).

    Then bring them onto the runtimes network, so the gateway reaches them by
    name (services/llm/runtime_network.py).

    Every uvicorn worker starts this; the one that holds the lock does it, and
    a worker that finds nothing left to move does nothing.
    """
    from sqlalchemy import text  # noqa: PLC0415

    from faden_backend.services.llm import port_move, runtime_network  # noqa: PLC0415

    docker = getattr(app.state, "docker", None)
    if docker is None:
        return
    gateway_sync = getattr(getattr(app.state, "llm_service", None), "gateway_sync", None)

    async def join(session: Any) -> None:
        if gateway_sync is None:
            return
        joined = await runtime_network.join_existing(session, docker, gateway_sync)
        if joined:
            log.info("Runtimes on the runtimes network: %d", len(joined))

    lock_sql = "hashtext('faden.runtime_port_move')"
    try:
        engine = app.state.db_engine
        if engine.dialect.name != "postgresql":
            async with app.state.db_session_factory() as session:
                await port_move.move_runtime_ports(session, docker)
                await join(session)
            return
        async with engine.connect() as lock_conn:
            acquired = (await lock_conn.execute(text(f"SELECT pg_try_advisory_lock({lock_sql})"))).scalar()
            await lock_conn.commit()
            if not acquired:
                return
            try:
                async with app.state.db_session_factory() as session:
                    moved = await port_move.move_runtime_ports(session, docker)
                if moved:
                    log.info("Runtime ports moved to 127.0.0.1: %d, failed: %d",
                             sum(1 for m in moved if not m.error), sum(1 for m in moved if m.error))
                async with app.state.db_session_factory() as session:
                    await join(session)
            finally:
                await lock_conn.execute(text(f"SELECT pg_advisory_unlock({lock_sql})"))
                await lock_conn.commit()
    except Exception:  # the backend serves on; a runtime's start still refuses such a container
        log.exception("Could not move the Local Docker runtimes' ports to 127.0.0.1 or onto their network")


def _start_runtime_port_move(app: FastAPI) -> None:
    if broker.is_worker_process:
        return
    app.state.runtime_port_move = asyncio.create_task(_move_runtime_ports(app), name="runtime_port_move")


def _start_inference_reconciler(app: FastAPI) -> None:
    """Launch the inference reconciler background task."""
    if broker.is_worker_process:
        return
    task = asyncio.create_task(_inference_reconciler_loop(app), name="inference_reconciler")
    app.state.inference_reconciler = task


async def _machine_tls_loop(app: FastAPI) -> None:
    """Keep the machine CA and the gateway's client certificate current.

    At startup, then hourly. ``store.maintain`` takes a transaction-scoped
    advisory lock, so every uvicorn worker may run this and only one acts at
    a time; it is idempotent.
    """
    from faden_backend.services.machine_tls import store  # noqa: PLC0415

    interval_sec = 3600
    while True:
        try:
            if broker.is_worker_process:
                return
            if settings.machine_tls_enabled:
                async with app.state.db_session_factory() as session:
                    done = await store.maintain(session, settings.settings_master_key)
                    await session.commit()
                for note in done.notes:
                    log.info("Machine CA: %s", note)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Machine CA maintenance failed.")
        await asyncio.sleep(interval_sec)


def _start_machine_tls(app: FastAPI) -> None:
    if broker.is_worker_process:
        return
    app.state.machine_tls = asyncio.create_task(_machine_tls_loop(app), name="machine_tls")


async def _update_check_loop(app: FastAPI) -> None:
    """Read the release feed once a day (services/updates/check.py).

    The first look a few minutes after startup, then hourly; ``run_pass``
    reads the feed only when it is due and lets one worker do it. Off with
    the setting updates.check_enabled.
    """
    import random  # noqa: PLC0415

    from faden_backend.services.updates import check  # noqa: PLC0415

    # Not all at once after a restart of many installs, nor on the backend's busiest minute.
    await asyncio.sleep(120 + random.uniform(0, 300))  # noqa: S311
    while True:
        try:
            if broker.is_worker_process:
                return
            await check.run_pass(
                app.state.db_session_factory,
                gateway_factory=getattr(app.state, "llm_graph_trace_session_factory", None),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Update check failed.")
        await asyncio.sleep(3600)


def _start_update_check(app: FastAPI) -> None:
    if broker.is_worker_process:
        return
    app.state.update_check = asyncio.create_task(_update_check_loop(app), name="update_check")


async def _sign_in_upkeep_loop(app: FastAPI) -> None:
    """Hourly: suspend inactive accounts and those a directory no longer has (services/sign_in/upkeep.py).

    Only with a sign-in module; ``run_pass`` lets one worker act at a time.
    """
    import random  # noqa: PLC0415

    from faden_backend.services.sign_in import upkeep  # noqa: PLC0415

    await asyncio.sleep(300 + random.uniform(0, 300))  # noqa: S311
    while True:
        try:
            await runtime_sync.current()
            report = await upkeep.run_pass(app.state.db_session_factory)
            if report is not None and (report.suspended or report.groups_changed):
                log.info("Sign-in upkeep: %d suspended, %d group changes", len(report.suspended),
                         report.groups_changed)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Sign-in upkeep failed.")
        await asyncio.sleep(3600)


def _start_sign_in_upkeep(app: FastAPI) -> None:
    if broker.is_worker_process or not settings.auth_enabled:
        return
    app.state.sign_in_upkeep = asyncio.create_task(_sign_in_upkeep_loop(app), name="sign_in_upkeep")


#: How often a worker looks for usage days to close (services/usage/closed.py).
USAGE_CLOSE_INTERVAL_SEC = 600


async def _usage_close_loop(app: FastAPI) -> None:
    """Every ten minutes, one worker: a turn of :func:`_usage_close_turn`."""
    import random  # noqa: PLC0415

    await asyncio.sleep(60 + random.uniform(0, 120))  # noqa: S311
    while True:
        await asyncio.sleep(await _usage_close_turn(app))


async def _usage_close_turn(app: FastAPI) -> int:
    """Freeze the usage days whose rollups are final, a batch at a time; the seconds to the next turn.

    Then audit the apps' plain-http switches (``_audit_plain_http``) and, once after the upgrade, the allow
    rules it switched off (``_audit_legacy_allows``). The latter runs whether the usage steps worked or not.
    """
    from datetime import UTC, datetime  # noqa: PLC0415

    from faden_backend.services.usage import closed  # noqa: PLC0415
    from faden_backend.services.usage import config as usage_config  # noqa: PLC0415

    pause = USAGE_CLOSE_INTERVAL_SEC
    gateway_factory = getattr(app.state, "llm_graph_trace_session_factory", None)
    if gateway_factory is None:
        return pause
    try:
        async with app.state.db_session_factory() as session, gateway_factory() as gw:
            config = await usage_config.read(session)
            frozen = await closed.run_pass(session, gw, config, datetime.now(UTC))
            await session.commit()
            if len(frozen) == closed.BATCH:
                pause = 5  # more to catch up on
            if frozen:
                log.info("Usage days closed: %s to %s", frozen[0], frozen[-1])
            await _audit_plain_http(session, gw)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Closing usage days failed.")
    await _audit_legacy_allows(app, gateway_factory)
    return pause


async def _audit_plain_http(session: Any, gw: Any) -> None:
    """Plain http switched on or off for a local MCP server: to the audit log (``closed_events``).

    On its own, after the pass's days are committed: a failure here neither undoes them nor slows the
    closing of a backlog.
    """
    from datetime import UTC, datetime  # noqa: PLC0415

    from faden_backend.services.usage import closed_events  # noqa: PLC0415

    try:
        await closed_events.audit_pass(session, gw, datetime.now(UTC))
        await session.commit()
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Auditing plain-http events failed.")
        await session.rollback()


async def _audit_legacy_allows(app: FastAPI, gateway_factory: Any) -> None:
    """The allow rules the upgrade to 0.7.5 switched off, to the audit log once each (``legacy_allow_audit``).

    On sessions of its own, apart from the usage steps: when they fail on every turn, the entries are still
    written. A failure here is logged and tried again on the next turn.
    """
    from faden_backend.services import legacy_allow_audit  # noqa: PLC0415

    try:
        async with app.state.db_session_factory() as session, gateway_factory() as gw:
            await legacy_allow_audit.audit_pass(session, gw)
            await session.commit()
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Auditing the allow rules the upgrade switched off failed.")


def _start_usage_close(app: FastAPI) -> None:
    if broker.is_worker_process:
        return
    app.state.usage_close = asyncio.create_task(_usage_close_loop(app), name="usage_close")


async def _stop_notification_runtime(app: FastAPI) -> None:
    """Stop notification background workers and close shared HTTP client."""
    monitor: GatewayAlertMonitor | None = getattr(app.state, "gateway_alert_monitor", None)
    if monitor is not None:
        await monitor.stop()

    dispatcher: NotificationDispatcher | None = getattr(app.state, "notification_dispatcher", None)
    if dispatcher is not None:
        await dispatcher.stop()


def _init_rag_lite(app: FastAPI) -> None:
    """Set up RAG Lite services on ``app.state`` when enabled."""
    if not settings.rag_lite_enabled:
        return

    from faden_backend.services.rag_lite.service import service_for  # noqa: PLC0415

    service_for(app)
    log.info(
        "RAG Lite initialised — file_store=%s, chunk_max=%d, overlap=%d",
        settings.rag_lite_file_store_root,
        settings.rag_lite_chunk_max_tokens,
        settings.rag_lite_chunk_overlap_tokens,
    )


async def _reconcile_monitoring_on_startup(app: FastAPI) -> None:
    """Re-provision runtime monitoring targets + dashboards after boot.

    No-op when the feature is disabled.  Safe to fail — monitoring
    must never block startup; lifecycle hooks keep things in sync
    afterwards.
    """
    from faden_backend.services.llm.monitoring import (  # noqa: PLC0415
        provision_all_on_startup,
    )
    from faden_backend.settings import settings as _settings  # noqa: PLC0415

    if not _settings.llm_monitoring_enabled:
        return
    try:
        async with app.state.db_session_factory() as session:
            count = await provision_all_on_startup(session)
            log.info("Monitoring reconciliation: %d runtime(s).", count)
    except Exception:
        log.exception("Monitoring startup reconciliation failed.")


async def _recover_orphaned_downloads(app: FastAPI) -> None:
    """Mark downloads no process is doing any more as interrupted.

    Told apart by their heartbeat, not by this process starting: the
    download runs in the task worker, which a restart of the web backend
    leaves running (``services/llm/downloads.py``).
    """
    from faden_backend.services.llm.downloads import interrupt_stale_downloads  # noqa: PLC0415

    async with app.state.db_session_factory() as session:
        try:
            await interrupt_stale_downloads(session, orphaned_models=True)
            await session.commit()
        except Exception:
            await session.rollback()
            log.exception("Failed to recover orphaned downloads.")


@asynccontextmanager
def _live_traces() -> LiveTraces:
    """The live trace's Redis connection (it connects on first use); without a Redis host, none."""
    if not settings.redis_enabled:
        return LiveTraces(None)
    from redis.asyncio import Redis  # noqa: PLC0415

    ssl_kwargs = build_redis_ssl_kwargs(settings.redis_ssl, settings.redis_ssl_ca_bundle)
    return LiveTraces(Redis.from_url(str(settings.redis_url), **ssl_kwargs))


async def lifespan_setup(
    app: FastAPI,
) -> AsyncGenerator[None]:  # pragma: no cover
    """
    Actions to run on application startup.

    This function uses fastAPI app to store data
    in the state, such as db_engine.

    :param app: the fastAPI application.
    :return: function that actually performs actions.
    """

    app.middleware_stack = None

    # Register built-in optional modules before any request is served.
    from faden_backend.services.core_modules import register_core_modules  # noqa: PLC0415

    register_core_modules()

    # Let EE register runtime keys *before* DB hydration so persisted
    # values for EE modules are loaded into settings on startup.
    if _EE_AVAILABLE:
        try:
            backend_plugin.register_runtime_keys()
        except Exception:
            log.debug("EE runtime key registration skipped.", exc_info=True)

    # Connect to RabbitMQ, for as long as it takes to come up (after a reboot: minutes).
    if not broker.is_worker_process:
        from faden_backend.services.rabbit.lifespan import wait_for_broker  # noqa: PLC0415

        await wait_for_broker(broker.startup)

    _setup_db(app)
    if not broker.is_worker_process:
        # The web workers' pools; the taskiq worker is its own process count.
        await check_connection_budget(
            app.state.db_engine,
            service="the backend",
            env_prefix="FADEN_BACKEND_",
            workers=settings.workers_count,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
        )
    await _ensure_api_secret_read_grants(app)

    # The audit trail: events committed on their own, chained, copied to the audit folder; the chain begins
    # once, covering the events written before it.
    from faden_backend.services.audit import chain as audit_chain  # noqa: PLC0415

    audit_chain.configure(app.state.db_session_factory, settings.audit_dir or None)
    try:
        await audit_chain.start_chain(app.state.db_session_factory)
    except Exception:  # never keep the console from starting over it
        log.exception("The audit chain could not be started; events are written, the chain begins later.")

    # Load DB-backed runtime settings before services that need them; from then on, each request, task and
    # background pass first takes up what was changed since, in any process.
    await runtime_sync.start(app.state.db_engine, lambda: _load_runtime_settings_from_db(app))

    # Auto-seed required secrets (JWT signing/verification) if the DB table is
    # empty.  The function is idempotent — it only generates a new secret when
    # no row exists yet; existing secrets are preserved.
    await _seed_secrets(app)

    setup_opentelemetry(app)
    init_rabbit(app)
    setup_prometheus(app)
    app.state.docker = DockerService()
    # Before serving: which requests came over the runtimes network (services/llm/runtime_network.py).
    await runtime_network.load_subnets(app.state.docker)
    app.state.live_traces = _live_traces()
    app.state.http_client = httpx.AsyncClient(
        verify=default_httpx_verify(),
        timeout=httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=10.0),
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
    )
    gateway_session_factory = getattr(app.state, "llm_graph_trace_session_factory", None)
    gateway_sync = GatewaySyncService(gateway_session_factory)
    app.state._resource_capacity = {}  # no limits, unless a plugin sets some
    app.state.llm_service = LLMService(
        app.state.docker,
        gateway_sync=gateway_sync,
        _caps=app.state._resource_capacity,
    )
    if not broker.is_worker_process:
        await _start_notification_runtime(app)

    # ── RAG Lite bootstrap ───────────────────────────────────
    _init_rag_lite(app)

    # ── Recover orphaned download jobs from prior crash ──────
    await _recover_orphaned_downloads(app)

    # ── Reconcile runtime monitoring (targets + dashboards) ──
    await _reconcile_monitoring_on_startup(app)

    # ── Listen for queued node commands ───────────────────────
    # Every worker listens: the one holding a node's socket has to hear about
    # a command issued by any of the others, and which worker that is changes
    # with every reconnect.
    _start_command_notify_listener(app)

    # ── Start node-command reaper background task ─────────────
    _start_node_command_reaper(app)

    # ── Start inference reconciler background task ────────────
    _start_inference_reconciler(app)

    # ── Machine CA: model traffic TLS (background) ────────────
    _start_machine_tls(app)

    # ── Update check: the release feed, once a day (background) ──
    _start_update_check(app)

    # ── Accounts from outside sign-ins: inactive, or gone from the directory (background) ──
    _start_sign_in_upkeep(app)

    # ── Usage days whose rollups are final: frozen for the usage page (background) ──
    _start_usage_close(app)

    # ── Export catalogued runtime images for nodes (background) ──
    _start_runtime_image_exports(app)

    # ── Local Docker runtimes published on the network: made again on 127.0.0.1 (background) ──
    _start_runtime_port_move(app)

    # ── Optional EE plugin bootstrap ─────────────────────────
    if _EE_AVAILABLE:
        try:
            await setup_ee(
                app,
                module_name="observability-pro",
                mount_health=False,
                mount_middleware=False,
            )
            await backend_plugin.startup(app)
            log.info("Backend Enterprise plugin loaded successfully.")
        except SystemExit:
            log.warning(
                "EE license validation failed for observability-pro; "
                "running in Core-only mode.",
            )
        except Exception:
            log.exception("Failed to load Backend Enterprise plugin.")
    # ──────────────────────────────────────────────────────────

    # Over the runtimes network only the gateway's calls are answered, before any other middleware runs.
    keep_runtimes_network_outermost(app.user_middleware)
    app.middleware_stack = app.build_middleware_stack()

    # Seed built-in RBAC roles and permissions on every startup (idempotent).
    await _seed_rbac(app)

    # Seed default system settings (e.g. PII policy) if not already set.
    await _seed_default_settings(app)
    # Noted while PII is on: once it is off, administrators are told that cloud requests go out unmasked.
    await _note_pii_module(app)

    # Seed a default admin user in dev mode so the UI is usable immediately
    if settings.environment == "dev":
        log.warning(
            "Dev mode: seeding admin@localhost / admin and enabling POST /auth/dev-login. "
            "Never expose this instance beyond localhost.",
        )
        await _seed_dev_user(app)
        await _assign_dev_admin_role(app)

    yield

    await app.state.live_traces.close()

    # ── EE teardown ──────────────────────────────────────────
    if _EE_AVAILABLE and getattr(app.state, "license", None) is not None:
        try:
            await backend_plugin.shutdown(app)
            await teardown_ee(app)
        except Exception:
            log.exception("Error during Backend Enterprise plugin teardown.")
    # ──────────────────────────────────────────────────────────

    # Stop the command listener before closing the DB engine; it holds a
    # connection of its own that the engine knows nothing about.
    notifier = getattr(app.state, "command_notifier", None)
    if notifier is not None:
        try:
            await notifier.stop_listener()
        except Exception:  # noqa: BLE001 - shutdown is best effort
            pass

    # Stop the node-command reaper before closing the DB engine.
    reaper_task = getattr(app.state, "node_command_reaper", None)
    if reaper_task is not None:
        reaper_task.cancel()
        try:
            await reaper_task
        except (asyncio.CancelledError, Exception):
            pass

    # Stop the inference reconciler before closing the DB engine.
    reconciler_task = getattr(app.state, "inference_reconciler", None)
    if reconciler_task is not None:
        reconciler_task.cancel()
        try:
            await reconciler_task
        except (asyncio.CancelledError, Exception):
            pass

    machine_tls_task = getattr(app.state, "machine_tls", None)
    if machine_tls_task is not None:
        machine_tls_task.cancel()
        try:
            await machine_tls_task
        except (asyncio.CancelledError, Exception):
            pass

    update_check_task = getattr(app.state, "update_check", None)
    if update_check_task is not None:
        update_check_task.cancel()
        try:
            await update_check_task
        except (asyncio.CancelledError, Exception):
            pass

    sign_in_upkeep_task = getattr(app.state, "sign_in_upkeep", None)
    if sign_in_upkeep_task is not None:
        sign_in_upkeep_task.cancel()
        try:
            await sign_in_upkeep_task
        except (asyncio.CancelledError, Exception):
            pass

    usage_close_task = getattr(app.state, "usage_close", None)
    if usage_close_task is not None:
        usage_close_task.cancel()
        try:
            await usage_close_task
        except (asyncio.CancelledError, Exception):
            pass

    await _stop_notification_runtime(app)
    runtime_sync.stop()

    # Flush/cancel any pending debounced Prometheus reloads.
    try:
        from faden_backend.services.llm.monitoring import (  # noqa: PLC0415
            get_monitoring_provisioner,
        )

        monitor_prov = get_monitoring_provisioner()
        if monitor_prov is not None:
            await monitor_prov.close()
    except Exception:
        log.exception("Monitoring provisioner teardown failed.")

    http_client: httpx.AsyncClient | None = getattr(app.state, "http_client", None)
    if http_client is not None:
        await http_client.aclose()

    from faden_backend.services.chat.gateway_client import (  # noqa: PLC0415
        close_shared_client,
    )

    await close_shared_client()

    if not broker.is_worker_process:
        await broker.shutdown()
    await app.state.db_engine.dispose()
    if hasattr(app.state, "llm_graph_trace_engine"):
        await app.state.llm_graph_trace_engine.dispose()

    await shutdown_rabbit(app)
    stop_opentelemetry(app)
    await app.state.docker.close()


async def _seed_secrets(app: FastAPI) -> None:  # pragma: no cover
    """Auto-generate and store JWT / auth secrets if they are missing (dev mode).

    ``faden_backend.users_secret`` and ``faden_gateway.jwt_secret`` are
    seeded with the **same** random value so that tokens signed by the
    backend can be verified by the API gateway.

    After seeding, the values are also pushed into ``settings`` so the
    current process can use them immediately (the same way
    ``_load_secrets_from_db`` would do on the next restart).
    """
    import secrets as _secrets  # noqa: PLC0415

    from sqlalchemy import text  # noqa: PLC0415

    from faden_backend.services.system_settings.crypto import SettingsCrypto  # noqa: PLC0415

    if not settings.settings_master_key:
        log.warning("Cannot seed secrets: SETTINGS_MASTER_KEY is empty.")
        return

    crypto = SettingsCrypto.from_settings()

    # Both keys share the same value so the backend can sign and the API can verify.
    jwt_keys = ("faden_backend.users_secret", "faden_gateway.jwt_secret")

    async with app.state.db_session_factory() as session:
        # Serialize secret seeding across concurrent startup processes.
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext('faden_backend_seed_secrets'))"),
        )

        # Prefer existing backend secret if present; otherwise generate a new shared secret.
        current_row = await session.execute(
            text("SELECT ciphertext FROM system_setting_secret WHERE key = :k"),
            {"k": "faden_backend.users_secret"},
        )
        current_ciphertext = current_row.scalar_one_or_none()

        if current_ciphertext is None:
            shared_secret = _secrets.token_urlsafe(32)
        else:
            try:
                shared_secret = crypto.decrypt(current_ciphertext)
            except Exception as exc:
                # A new secret would sign everyone out and hide that the key is not the one the data was
                # sealed with. Nothing is written: leaving the block rolls the session back.
                # The main process checks this before any worker starts (startup_check.py); a worker still
                # stops here when the key changed between that check and its start.
                from faden_backend.startup_check import MESSAGE  # noqa: PLC0415

                raise RuntimeError(MESSAGE) from exc

        ciphertext = crypto.encrypt(shared_secret)
        for db_key in jwt_keys:
            await session.execute(
                text(
                    "INSERT INTO system_setting_secret "
                    "(key, ciphertext, nonce, kek_version, updated_by) "
                    "VALUES (:k, :c, '', 1, NULL) "
                    "ON CONFLICT (key) DO UPDATE SET "
                    "ciphertext = EXCLUDED.ciphertext, "
                    "nonce = EXCLUDED.nonce, "
                    "kek_version = EXCLUDED.kek_version, "
                    "updated_by = EXCLUDED.updated_by",
                ),
                {"k": db_key, "c": ciphertext},
            )
            log.info("Seeded secret '%s' into DB.", db_key)

        await session.commit()
        object.__setattr__(settings, "users_secret", shared_secret)


async def _seed_dev_user(app: FastAPI) -> None:
    """Create admin@localhost / admin superuser if it doesn't exist (dev only)."""
    from fastapi_users.password import PasswordHelper  # noqa: PLC0415
    from sqlalchemy import select  # noqa: PLC0415
    from sqlalchemy.exc import IntegrityError  # noqa: PLC0415

    from faden_backend.db.models.users import User  # noqa: PLC0415

    async with app.state.db_session_factory() as session:
        result = await session.execute(
            select(User).where(User.email == "admin@localhost"),  # type: ignore[arg-type]
        )
        existing = result.scalars().first()
        if existing:
            log.info("Dev admin user already exists (id=%s)", existing.id)
            return

        ph = PasswordHelper()
        user = User(
            email="admin@localhost",
            hashed_password=ph.hash("admin"),
            is_active=True,
            is_superuser=True,
            is_verified=True,
        )
        session.add(user)
        try:
            await session.commit()
            log.info("Seeded dev admin user admin@localhost (password: admin)")
        except IntegrityError:
            # Another startup process may insert the same dev user concurrently.
            # Treat duplicate-email conflicts as a successful seed.
            await session.rollback()
            result = await session.execute(
                select(User).where(User.email == "admin@localhost"),  # type: ignore[arg-type]
            )
            existing = result.scalars().first()
            if existing:
                log.info("Dev admin user already exists (id=%s)", existing.id)
                return
            raise


async def _seed_rbac(app: FastAPI) -> None:
    """Seed built-in RBAC roles and permissions (idempotent)."""
    from faden_backend.db.dao.rbac_dao import RbacDAO  # noqa: PLC0415

    async with app.state.db_session_factory() as session:
        rbac_dao = RbacDAO(session)
        await rbac_dao.seed_defaults()
        await session.commit()
        log.info("Seeded RBAC roles and permissions")


_PII_DEFAULT_KEY = "faden_gateway.pii_default_policy"


async def _seed_default_settings(app: FastAPI) -> None:
    """Seed system-level defaults that should exist out of the box.

    The default PII policy (``services/pii_default_policy.py``) is written when there is none, and replaces an
    earlier default still as it was seeded -- those named types and a threshold the local detectors refuse.
    The row is locked first, so of several workers starting at once one replaces it and records it.
    """
    from sqlalchemy import select  # noqa: PLC0415

    from faden_backend.db.dao.audit_dao import AuditDAO  # noqa: PLC0415
    from faden_backend.db.dao.system_settings_dao import SystemSettingsDAO  # noqa: PLC0415
    from faden_backend.db.models.containers import AuditResult  # noqa: PLC0415
    from faden_backend.db.models.system_settings import SystemSettingValue  # noqa: PLC0415
    from faden_backend.services import pii_default_policy  # noqa: PLC0415

    async with app.state.db_session_factory() as session:
        dao = SystemSettingsDAO(session)
        existing = (
            await session.execute(
                select(SystemSettingValue)
                .where(SystemSettingValue.key == _PII_DEFAULT_KEY)
                .with_for_update(),
            )
        ).scalar_one_or_none()
        if existing is None:
            await dao.upsert_value(
                key=_PII_DEFAULT_KEY,
                value_json={"value": pii_default_policy.default_policy()},
                updated_by=None,
            )
            await session.commit()
            log.info("Seeded the default PII policy: the installed detector's standard types, redacted")
        elif pii_default_policy.is_earlier_default((existing.value_json or {}).get("value")):
            await dao.upsert_value(
                key=_PII_DEFAULT_KEY,
                value_json={"value": pii_default_policy.default_policy()},
                updated_by=None,
            )
            await AuditDAO(session).log(
                action="system.settings.update",
                target_type="system_setting",
                target_id=_PII_DEFAULT_KEY,
                result=AuditResult.ALLOW,
                metadata_json=json.dumps({
                    "reason": "pii_default_follows_detector",
                    "from": "earlier default as seeded",
                    "to": "installed detector's standard types and thresholds",
                }),
                source="system",
            )
            await session.commit()
            log.info("Replaced the earlier default PII policy with one that follows the installed detector")
        else:
            await session.commit()
            log.debug("Default PII policy already configured; skipping seed.")


async def _note_pii_module(app: FastAPI) -> None:
    """Note that the PII module is on (``services/pii_off_notice.py``)."""
    if not settings.pii_enabled:
        return
    from faden_backend.services import pii_off_notice  # noqa: PLC0415

    async with app.state.db_session_factory() as session:
        await pii_off_notice.note_on(session)
        await session.commit()


async def _assign_dev_admin_role(app: FastAPI) -> None:
    """Assign the admin role to the dev user (dev mode only)."""
    from sqlalchemy import select  # noqa: PLC0415

    from faden_backend.db.dao.rbac_dao import RbacDAO  # noqa: PLC0415
    from faden_backend.db.models.users import User  # noqa: PLC0415

    async with app.state.db_session_factory() as session:
        rbac_dao = RbacDAO(session)
        result = await session.execute(
            select(User).where(User.email == "admin@localhost"),  # type: ignore[arg-type]
        )
        dev_user = result.scalars().first()
        if dev_user:
            admin_role = await rbac_dao.get_role_by_name("admin")
            if admin_role:
                await rbac_dao.assign_role(dev_user.id, admin_role.id)
                await session.commit()
