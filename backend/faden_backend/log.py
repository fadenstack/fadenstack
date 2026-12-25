import logging
import sys
from typing import Any

from loguru import logger
from opentelemetry.trace import INVALID_SPAN, INVALID_SPAN_CONTEXT, get_current_span

from faden_backend.settings import settings


class InterceptHandler(logging.Handler):
    """
    Default handler from examples in loguru documentation.

    This handler intercepts all log requests and
    passes them to loguru.

    For more info see:
    https://loguru.readthedocs.io/en/stable/overview.html#entirely-compatible-with-standard-logging
    """

    def emit(self, record: logging.LogRecord) -> None:  # pragma: no cover
        """
        Propagates logs to loguru.

        :param record: record to log.
        """
        try:
            level: str | int = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno

        # Find caller from where originated the logged message
        frame, depth = logging.currentframe(), 2
        while frame.f_code.co_filename == logging.__file__:
            frame = frame.f_back  # type: ignore
            depth += 1

        logger.opt(depth=depth, exception=record.exc_info).log(
            level,
            record.getMessage(),
        )


def record_formatter(record: dict[str, Any]) -> str:  # pragma: no cover
    """
    Formats the record.

    This function formats message
    by adding extra trace information to the record.

    :param record: record information.
    :return: format string.
    """
    log_format = (
        "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> "
        "| <level>{level: <8}</level> "
        "| <magenta>trace_id={extra[trace_id]}</magenta> "
        "| <blue>span_id={extra[span_id]}</blue> "
        "| <cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> "
        "- <level>{message}</level>\n"
    )

    span = get_current_span()
    record["extra"]["span_id"] = 0
    record["extra"]["trace_id"] = 0
    if span != INVALID_SPAN:
        span_context = span.get_span_context()
        if span_context != INVALID_SPAN_CONTEXT:
            record["extra"]["span_id"] = format(span_context.span_id, "016x")
            record["extra"]["trace_id"] = format(span_context.trace_id, "032x")

    if record["exception"]:
        log_format = f"{log_format}{{exception}}"

    return log_format


def configure_logging() -> None:  # pragma: no cover
    """Configures logging."""
    intercept_handler = InterceptHandler()

    logging.basicConfig(handlers=[intercept_handler], level=logging.NOTSET)

    for logger_name in logging.root.manager.loggerDict:
        if logger_name.startswith("uvicorn."):
            logging.getLogger(logger_name).handlers = []
        if logger_name.startswith("taskiq."):
            logging.getLogger(logger_name).root.handlers = [intercept_handler]

    # change handler for default uvicorn logger
    logging.getLogger("uvicorn").handlers = [intercept_handler]
    logging.getLogger("uvicorn.access").handlers = [intercept_handler]
    quiet_handshake_loggers()

    # set logs output, level and format
    logger.remove()
    _use_utf8_stdout()
    logger.add(
        sys.stdout,
        level=settings.log_level.value,
        format=record_formatter,  # type: ignore
        # Tracebacks keep their frames, not the values of the variables in them
        # (prompts, provider keys, tokens).
        diagnose=False,
    )


#: How websockets starts each line it logs at DEBUG for a connection: "<" received, ">" sent ("! " a refused
#: handshake). They carry the request line, every header (the cookie, the Authorization header) and a preview
#: of each frame.
_CONNECTION_LINE = ("<", ">", "! ")


class _DropHandshakeLines(logging.Filter):
    """Drops what websockets logs at DEBUG for a connection, from a logger it was handed (uvicorn's).

    The legacy implementation logs through an adapter that marks each record with ``websocket``; the Sans-I/O
    one logs to the logger itself, so its lines are known by how they start.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno > logging.DEBUG:
            return True
        if hasattr(record, "websocket"):
            return False
        return not (isinstance(record.msg, str) and record.msg.startswith(_CONNECTION_LINE))


def quiet_handshake_loggers() -> None:
    """Keep websockets' handshake headers out of the log, whatever the service's level.

    At DEBUG the library logs each handshake's headers: the client's "Authorization: Bearer <token>" for the
    live log tail's connection to Loki's gate, and for the connections uvicorn serves, the headers they came
    with, the session cookie among them. uvicorn hands it the "uvicorn.error" logger for those. Alloy collects
    this output into Loki, so the values would end up in the logs they guard.
    """
    logging.getLogger("websockets").setLevel(logging.INFO)
    served = logging.getLogger("uvicorn.error")
    if not any(isinstance(item, _DropHandshakeLines) for item in served.filters):
        served.addFilter(_DropHandshakeLines())


def _use_utf8_stdout() -> None:
    """Let stdout carry the characters this service actually logs.

    Windows gives a redirected stdout the cp1252 codec, and plenty of log
    lines here contain an arrow or a box rule. Each one raised
    UnicodeEncodeError inside loguru's sink, which swallowed it as
    "--- End of logging error ---" and dropped the line -- so the log was
    missing exactly the messages that described what was happening, and only
    when running headless, which is when the log is the only thing there is.

    ``errors="replace"`` because a degraded character beats a lost line.
    """
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is None:  # pragma: no cover - a wrapper without it
        return
    try:
        reconfigure(encoding="utf-8", errors="replace")
    except (OSError, ValueError):  # pragma: no cover - already detached
        pass
