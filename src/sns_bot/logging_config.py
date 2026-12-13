"""Centralized logging setup with secret redaction."""

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

_SECRET_PATTERNS = [
    (re.compile(r"(Authorization:\s*(?:Bot|Bearer)\s+)\S+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"\b(Bot|Bearer)\s+[A-Za-z0-9._-]{16,}"), r"\1 [REDACTED]"),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
        "[REDACTED_JWT]",
    ),
]


class SecretRedactingFilter(logging.Filter):
    """Filter that masks tokens and JWTs from log messages and args."""

    def __init__(self, extra_secrets: list[str] | None = None) -> None:
        super().__init__()
        self._extra_secrets = [s for s in (extra_secrets or []) if s]

    def _redact(self, text: str) -> str:
        for secret in self._extra_secrets:
            if secret in text:
                text = text.replace(secret, "[REDACTED]")
        for pattern, replacement in _SECRET_PATTERNS:
            text = pattern.sub(replacement, text)
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self._redact(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: self._redact(v) if isinstance(v, str) else v for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    self._redact(a) if isinstance(a, str) else a for a in record.args
                )
        return True


def setup_logging(
    log_dir: Path,
    level: str = "INFO",
    secrets: list[str] | None = None,
) -> None:
    """Configure root logger with stdout and rotating file output."""
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "bot.log"

    numeric_level = getattr(logging, level.upper(), logging.INFO)
    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    redactor = SecretRedactingFilter(secrets)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(redactor)

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    file_handler.addFilter(redactor)

    root = logging.getLogger()
    root.setLevel(numeric_level)
    root.handlers.clear()
    root.addHandler(stream_handler)
    root.addHandler(file_handler)

    # Quiet noisy third-party loggers unless warning+
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
