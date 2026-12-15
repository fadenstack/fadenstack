import logging
import re
from importlib import metadata
from pathlib import Path

import sentry_sdk
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.types import Event, Hint
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from faden_gateway.log import configure_logging
from faden_gateway.services.gateway.errors import GatewayError, error_from, error_response, unreadable_request
from faden_gateway.settings import settings
from faden_gateway.web.api.router import api_router, public_router
from faden_gateway.web.lifespan import lifespan_setup

APP_ROOT = Path(__file__).parent.parent


#: The query of an address in a line of text, such as the server's access line.
_QUERY = re.compile(r"\?\S+")


def _without_query(value: object) -> object:
    """*value* with the query of each address in its texts cut off."""
    if isinstance(value, str):
        return _QUERY.sub("", value)
    if isinstance(value, list):
        return [_without_query(item) for item in value]
    if isinstance(value, dict):
        return {key: _without_query(item) for key, item in value.items()}
    return value


def _request_method_and_url(event: Event, _hint: Hint) -> Event:
    """Keep only the method and the address of the request in what goes to Sentry.

    Breadcrumbs, spans, error texts and log messages keep no query of an address,
    such as that of a call the service makes or of the server's access line.
    """
    request = event.get("request")
    if isinstance(request, dict):
        event["request"] = {key: request[key] for key in ("method", "url") if key in request}
    breadcrumbs = event.get("breadcrumbs")
    crumbs = breadcrumbs.get("values", []) if isinstance(breadcrumbs, dict) else []
    for item in [*crumbs, *event.get("spans", [])]:
        data = item.get("data") if isinstance(item, dict) else None
        if isinstance(data, dict):
            for key in ("http.query", "http.fragment", "url.query", "url.fragment"):
                data.pop(key, None)
        if isinstance(item, dict) and isinstance(item.get("message"), str):
            item["message"] = _QUERY.sub("", item["message"])
    if "logentry" in event:
        event["logentry"] = _without_query(event["logentry"])
    exception = event.get("exception")
    for error in exception.get("values", []) if isinstance(exception, dict) else []:
        if isinstance(error, dict) and isinstance(error.get("value"), str):
            error["value"] = _QUERY.sub("", error["value"])
    return event


def get_app() -> FastAPI:
    """
    Get FastAPI application.

    This is the main constructor of an application.

    :return: application.
    """
    configure_logging()
    if settings.sentry_dsn:
        # httpx logs each call with its query; Sentry keeps the call without it.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        # Enables sentry integration.
        sentry_sdk.init(
            dsn=settings.sentry_dsn,
            traces_sample_rate=settings.sentry_sample_rate,
            environment=settings.environment,
            send_default_pii=False,
            max_request_body_size="never",
            include_local_variables=False,
            before_send=_request_method_and_url,
            before_send_transaction=_request_method_and_url,
            integrations=[
                FastApiIntegration(transaction_style="endpoint"),
                LoggingIntegration(
                    level=logging.getLevelName(
                        settings.log_level.value,
                    ),
                    event_level=logging.ERROR,
                ),
            ],
        )
    app = FastAPI(
        title="faden_gateway",
        version=metadata.version("faden_gateway"),
        lifespan=lifespan_setup,
        docs_url=None,
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )

    @app.exception_handler(GatewayError)
    async def gateway_error_handler(request: Request, exc: GatewayError) -> Response:
        del request
        return error_from(exc)

    @app.exception_handler(PoolTimeoutError)
    async def database_busy_handler(request: Request, exc: PoolTimeoutError) -> Response:
        # Every database connection stayed taken for the pool's whole timeout: the gateway is over
        # capacity (a burst of long streamed requests, 2026-11-28), not broken. Say so, as 503.
        del request
        logging.getLogger(__name__).warning("Database pool exhausted: %s", exc)
        return error_response(
            status_code=503,
            message="The gateway is at capacity right now. Try again in a moment.",
            error_type="server_error",
            code="gateway_overloaded",
            headers={"Retry-After": "5"},
        )

    @app.exception_handler(RequestValidationError)
    async def unreadable_request_handler(request: Request, exc: RequestValidationError) -> Response:
        del request
        return unreadable_request(exc)

    # Main router for the API.
    app.include_router(router=api_router, prefix="/api")
    # Public OpenAI-compatible gateway routes.
    app.include_router(router=public_router)
    # Adds static directory.
    # This directory is used to access swagger files.
    app.mount("/static", StaticFiles(directory=APP_ROOT / "static"), name="static")

    return app
