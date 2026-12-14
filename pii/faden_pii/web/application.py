import logging
import re
from importlib import metadata
from pathlib import Path

import sentry_sdk
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.sqlalchemy import SqlalchemyIntegration
from sentry_sdk.types import Event, Hint

from faden_pii.log import configure_logging
from faden_pii.settings import settings
from faden_pii.web.api.auth import verify_service_token
from faden_pii.web.api.router import api_router
from faden_pii.web.lifespan import lifespan_setup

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
        event["request"] = {
            key: request[key] for key in ("method", "url") if key in request
        }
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


# ── Optional EE plugin ────────────────────────────────────────────
try:
    from faden_ee.plugins.pii import pii_plugin  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover
    pii_plugin = None
# ──────────────────────────────────────────────────────────────────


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
                SqlalchemyIntegration(),
            ],
        )
    app = FastAPI(
        title="faden_pii",
        version=metadata.version("faden_pii"),
        lifespan=lifespan_setup,
        docs_url=None,
        redoc_url=None,
        openapi_url="/api/openapi.json",
        # FastAPI's own JSON: it serializes a declared response model
        # directly, and warns that UJSONResponse is deprecated -- a warning
        # the tests turn into a failure.
    )
    from faden_pii.services.pii.errors import PIIError
    from faden_pii.services.pii.limits import IngressLimits

    async def pii_error_handler(request, error):
        return JSONResponse(
            {"detail": {"code": error.code}},
            status_code=error.status,
            headers={"Retry-After": "1"} if error.status == 503 else None,
        )

    app.add_exception_handler(PIIError, pii_error_handler)
    app.add_exception_handler(RequestValidationError, _unreadable_request)
    app.add_middleware(IngressLimits, settings=settings)

    # EE plugin routes are included FIRST so they shadow Core 402-gated
    # endpoints with enterprise implementations.
    if pii_plugin is not None:
        app.include_router(
            router=pii_plugin.router(), dependencies=[Depends(verify_service_token)]
        )

    # Main router for the API.
    app.include_router(router=api_router, prefix="/api")
    # Adds static directory.
    # This directory is used to access swagger files.
    app.mount("/static", StaticFiles(directory=APP_ROOT / "static"), name="static")

    return app


#: What a 422 keeps of each problem: where, what was wrong, and its kind.
#: Not ``input``, the value sent (the very text to be scanned),
#: nor ``ctx``, which may quote it.
_PROBLEM_KEYS = ("type", "loc", "msg")


async def _unreadable_request(
    _request: Request, exc: RequestValidationError,
) -> JSONResponse:
    """FastAPI's 422 (``{"detail": [...]}``) without the values sent."""
    problems = [
        {key: error[key] for key in _PROBLEM_KEYS if key in error}
        for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": problems})
