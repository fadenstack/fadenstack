import os
import shutil
import ssl
from pathlib import Path
from typing import Any

import uvicorn

from faden_gateway.settings import settings


def _reset_multiproc_dir(directory: Path) -> None:
    """Leave *directory* existing and empty, or say why it could not be.

    prometheus-client aggregates every ``.db`` file it finds here, so a file
    left behind by a dead worker is counted as if that worker were still
    alive. Clearing it on start is therefore not tidiness, it is correctness.

    The old form was ``rmtree(ignore_errors=True)`` followed by a plain
    ``mkdir``, which had the failure exactly backwards. prometheus-client
    mmaps these files and Windows will not delete a mapped file, so when a
    previous gateway was still holding them the removal failed, the flag
    hid it, and the next line died on ``FileExistsError`` naming the
    directory -- a message about a directory existing, for a problem about a
    process still running.

    So: remove the tree, and if it survives, remove what is in it. Anything
    still there after that is held by something, and the gateway says so
    rather than starting on top of another instance's metrics.
    """
    shutil.rmtree(directory, ignore_errors=True)

    if directory.exists():
        for leftover in directory.iterdir():
            try:
                if leftover.is_dir():
                    shutil.rmtree(leftover)
                else:
                    leftover.unlink()
            except OSError:  # noqa: PERF203 - reported together below
                continue

        held = sorted(child.name for child in directory.iterdir())
        if held:
            raise RuntimeError(
                f"Cannot clear the Prometheus multiprocess directory "
                f"{directory}: {', '.join(held[:5])}"
                f"{' and more' if len(held) > 5 else ''} could not be removed. "
                "Another API gateway is probably still running; stop it and "
                "start again."
            )

    directory.mkdir(parents=True, exist_ok=True)


def set_multiproc_dir() -> None:
    """
    Sets mutiproc_dir env variable.

    This function cleans up the multiprocess directory
    and recreates it. This actions are required by prometheus-client
    to share metrics between processes.

    After cleanup, it sets two variables.
    Uppercase and lowercase because different
    versions of the prometheus-client library
    depend on different environment variables,
    so I've decided to export all needed variables,
    to avoid undefined behaviour.
    """
    _reset_multiproc_dir(Path(settings.prometheus_dir))
    os.environ["prometheus_multiproc_dir"] = str(  # noqa: SIM112
        settings.prometheus_dir.expanduser().absolute(),
    )
    os.environ["PROMETHEUS_MULTIPROC_DIR"] = str(
        settings.prometheus_dir.expanduser().absolute(),
    )


def _ssl_version_for(name: str) -> int | None:
    """Map a settings string like ``"TLSv1_2"`` to ``ssl.PROTOCOL_*``."""
    mapping = {
        "TLSv1_2": ssl.PROTOCOL_TLSv1_2,
        "TLSv1_3": ssl.PROTOCOL_TLS_SERVER,  # 1.3 is negotiated; use TLS_SERVER
    }
    return mapping.get(name)


def _build_uvicorn_ssl_kwargs() -> dict[str, Any]:
    """Build uvicorn SSL kwargs from edge-TLS settings.

    Returns an empty dict when ``tls_edge_mode == "off"`` so the server
    binds plain HTTP.  ACME mode is reserved for a follow-up PR; for
    now it falls back to ``upload`` semantics when cert/key paths are set.
    """
    mode = (settings.tls_edge_mode or "off").lower()
    if mode == "off":
        return {}
    if not (settings.tls_edge_cert_file and settings.tls_edge_key_file):
        # Misconfiguration: TLS requested but no materials supplied.
        # Fall back to plaintext rather than crash; warn loudly.
        import logging  # noqa: PLC0415

        logging.getLogger(__name__).warning(
            "tls_edge_mode=%s but tls_edge_cert_file/tls_edge_key_file are unset; "
            "starting plaintext.",
            mode,
        )
        return {}

    kwargs: dict[str, Any] = {
        "ssl_keyfile": settings.tls_edge_key_file,
        "ssl_certfile": settings.tls_edge_cert_file,
    }
    if settings.tls_edge_ca_file:
        kwargs["ssl_ca_certs"] = settings.tls_edge_ca_file
    version = _ssl_version_for(settings.tls_edge_min_version)
    if version is not None:
        kwargs["ssl_version"] = version
    if settings.tls_edge_ciphers:
        kwargs["ssl_ciphers"] = settings.tls_edge_ciphers
    return kwargs


#: Seconds a worker may not answer uvicorn's supervisor before it is killed as hung (see main()).
WORKER_HEALTHCHECK_SEC = 30


def main() -> None:
    """Entrypoint of the application."""
    # LiteLLM fetches its model price list from GitHub when it is imported,
    # and its list of Anthropic beta headers on the first request to a Claude
    # model, unless told to use the copies it ships. The image sets both; a
    # gateway run from a checkout (faden dev up) gets them here, before any
    # worker imports LiteLLM.
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    os.environ.setdefault("LITELLM_LOCAL_ANTHROPIC_BETA_HEADERS", "True")
    # Outside development, not on a secret published with the source code.
    from faden_gateway.published_secrets import refuse_published_secrets  # noqa: PLC0415

    refuse_published_secrets(settings)
    set_multiproc_dir()
    ssl_kwargs = _build_uvicorn_ssl_kwargs()
    # When TLS is enabled, bind the configured HTTPS port instead of
    # the plaintext one. Operators that want to serve both can run a
    # second process on settings.port without TLS.
    port = settings.tls_edge_https_port if ssl_kwargs else settings.port
    uvicorn.run(
        "faden_gateway.web.application:get_app",
        workers=settings.workers_count,
        host=settings.host,
        port=port,
        reload=settings.reload,
        log_level=settings.log_level.value.lower(),
        factory=True,
        # Longer than its clients keep an idle connection (httpx: 5 s), so a client always lets go first. With
        # both at 5 s, the backend sometimes reused a connection just as the gateway closed it: "Server
        # disconnected without sending a response", a 502 on the chat list (0.5.0, release server).
        timeout_keep_alive=30,
        # How long a worker may not answer the supervisor's ping before it is killed as hung (uvicorn's
        # default: 5 s). A worker serving its first chat sometimes stalled that long; it was killed and the
        # reply it was writing was lost (test server, 0.7.0rc3). A really hung worker is still replaced.
        timeout_worker_healthcheck=WORKER_HEALTHCHECK_SEC,
        **ssl_kwargs,
    )


if __name__ == "__main__":
    main()
