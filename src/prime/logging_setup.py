"""UTF-8 file logging with credential redaction, including tracebacks."""

import logging
import re
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from prime.config import Settings


class RedactingFormatter(logging.Formatter):
    converter = time.gmtime

    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        super().__init__(
            "%(asctime)sZ %(levelname)s %(name)s %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
        self.secrets = secrets

    def format(self, record: logging.LogRecord) -> str:
        output = super().format(record)
        output = re.sub(
            r"postgresql(?:\+[A-Za-z0-9_]+)?://[^\s\"'<>]+",
            "[REDACTED_DSN]",
            output,
        )
        output = re.sub(
            r"(https?://api\.telegram\.org/bot)[^/\s?\"'<>]+",
            r"\1[REDACTED]",
            output,
        )
        for secret in self.secrets:
            output = output.replace(secret, "[REDACTED]")
        return output


def configure_logging(settings: Settings) -> Path:
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    path = settings.log_dir / "prime.log"
    handler = RotatingFileHandler(
        path,
        maxBytes=5_000_000,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(RedactingFormatter(settings.secrets()))

    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
        existing.close()
    root.setLevel(logging.INFO)
    root.addHandler(handler)

    for name in ("urllib3", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)

    return path
