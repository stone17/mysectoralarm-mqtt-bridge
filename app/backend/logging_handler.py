import collections
import logging
import re

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"

_SENSITIVE_PATTERNS = [
    re.compile(
        r'("?(?:mqtt_password|password|PanelCode|panel_code|AuthorizationToken|authorizationToken|token)"?\s*[:=]\s*"?)([^",\s}]+)',
        re.IGNORECASE,
    ),
    re.compile(r'("Code"\s*:\s*"?)([^",\s}]+)', re.IGNORECASE),
    re.compile(r"(Bearer\s+)([A-Za-z0-9._\-]+)", re.IGNORECASE),
]


def redact_sensitive(text: str) -> str:
    """Redacts credentials, bearer tokens, and 2FA codes if accidentally formatted into logs."""
    result = text
    for pattern in _SENSITIVE_PATTERNS:
        result = pattern.sub(r"\1***REDACTED***", result)
    return result


class MemoryLogHandler(logging.Handler):
    """In-memory ring buffer log handler for the Live Logs dashboard view."""

    def __init__(self, capacity: int = 500):
        super().__init__()
        self.logs: collections.deque[str] = collections.deque(maxlen=capacity)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            formatted = self.format(record)
            self.logs.append(redact_sensitive(formatted))
        except Exception as exc:
            # Avoid recursive logging inside a handler; print error explicitly
            print(f"MemoryLogHandler emit error: {exc}")


memory_handler = MemoryLogHandler()
memory_handler.setFormatter(logging.Formatter(LOG_FORMAT))


def configure_logging() -> logging.Logger:
    """Configures root and application loggers idempotently."""
    root_logger = logging.getLogger()
    if not root_logger.handlers:
        logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)

    bridge_logger = logging.getLogger("SectorBridge")
    bridge_logger.setLevel(logging.DEBUG)
    if memory_handler not in bridge_logger.handlers:
        bridge_logger.addHandler(memory_handler)

    for logger_name in ("app", "app.sector", "app.security", "app.backend"):
        mod_logger = logging.getLogger(logger_name)
        mod_logger.setLevel(logging.DEBUG)
        if memory_handler not in mod_logger.handlers:
            mod_logger.addHandler(memory_handler)

    return bridge_logger


logger = configure_logging()
