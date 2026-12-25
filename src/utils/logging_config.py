"""Configure application outputs without formatting untrusted log messages."""
import logging
import os
import sys
from typing import Any

_DEBUG_LOG = "data/logs/debug.log"
_COMPONENTS = {"src", "server", "uvicorn", "openai", "httpx", "httpcore", "google",
               "urllib3", "requests", "aiohttp", "asyncio", "fastapi", "starlette"}
_LEVELS = {10: "DEBUG", 20: "INFO", 30: "WARNING", 40: "ERROR", 50: "CRITICAL"}
_APP_LOGGERS = {"src.core.user_portrait", "src.core.persona_evolution", "src.api.chat",
                "src.llm.openai_compat", "src.llm.gemini_native", "src.memory.memory_manager"}


class _MetadataFormatter(logging.Formatter):
    """Never invoke getMessage(), formatException() or the access URL formatter."""

    def format(self, record: logging.LogRecord) -> str:
        component = record.name.partition(".")[0]
        if record.name in _APP_LOGGERS:
            component = record.name
        elif component not in _COMPONENTS:
            component = "app"
        # Keep an actionable site without disclosing arguments, URL or local paths.
        line = record.lineno if type(record.lineno) is int else 0
        if component == "src" and record.name.startswith("src."):
            module = record.name.replace(".", "/") + ".py"
            if (module.isascii() and all(part.isidentifier() for part in record.name.split("."))
                    and os.path.isfile(os.path.join(os.path.dirname(__file__), "../..", module))):
                component = record.name
        # Never render dynamic messages or tracebacks. Keep a useful symbolic
        # location and exception category even for logs with no structured event.
        detail = ""
        if component.startswith("src.") and type(record.funcName) is str and record.funcName.isidentifier():
            detail += " " + record.funcName
        exc = (record.exc_info[1] if isinstance(record.exc_info, tuple) and len(record.exc_info) == 3
               else sys.exc_info()[1] if record.levelno >= logging.WARNING else None)
        if exc is not None:
            detail += " " + error_category(exc)
        return f"{self.formatTime(record)} [{_LEVELS.get(record.levelno, 'LOG')}] {component}:{line}{detail}"


def setup_app_logging(config: Any) -> None:
    """Protect console and file sinks, including non-propagating server handlers."""
    level = getattr(logging, (getattr(config, "log_level", "info") or "info").upper(), logging.INFO)
    logging.basicConfig(level=level)
    root = logging.getLogger()
    formatter = _MetadataFormatter()
    # Uvicorn installs separate error/access handlers before lifespan startup.
    # Ancestor logger filters would miss both those and propagated SDK messages.
    for handler in root.handlers:
        handler.setFormatter(formatter)
    for name, logger in logging.Logger.manager.loggerDict.copy().items():
        if name.partition(".")[0] in _COMPONENTS and isinstance(logger, logging.Logger):
            for handler in logger.handlers:
                handler.setFormatter(formatter)
    for name in ("openai", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)

    try:
        path = os.path.abspath(_DEBUG_LOG)
        if not any(getattr(h, "baseFilename", None) == path for h in root.handlers):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            file_handler = logging.FileHandler(path, mode="a", encoding="utf-8")
            file_handler.setLevel(level)
            file_handler.setFormatter(formatter)
            root.addHandler(file_handler)
    except OSError:
        pass


def error_category(exc):
    # Only stable classes and numeric statuses leave the process.
    try:
        code = getattr(exc, 'status_code', None)
        if type(code) is int and 100 <= code < 600:
            return f'HTTP {code}'
        for kind in (TimeoutError, ConnectionError, PermissionError, FileNotFoundError,
                     OSError, ValueError, KeyError, TypeError, RuntimeError):
            if isinstance(exc, kind):
                return kind.__name__
        name = type(exc).__name__
        if name in {'TimeoutException', 'ReadTimeout', 'ConnectTimeout', 'APITimeoutError',
                    'ConnectError', 'APIConnectionError', 'ValidationError', 'OperationalError',
                    'IntegrityError', 'CancelledError', 'BudgetDenied'}:
            return name
    except Exception:
        pass
    return "Error"
