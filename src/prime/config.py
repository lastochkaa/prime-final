"""Explicit project-relative configuration without exposing credentials."""

import os
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from urllib.parse import unquote, urlsplit

from dotenv import dotenv_values

from prime.periods import HISTORY_END, HISTORY_START, report_periods


class ConfigurationError(ValueError):
    """Invalid configuration; messages must not contain secret values."""


@dataclass(frozen=True)
class Settings:
    project_dir: Path
    data_dir: Path
    log_dir: Path
    db_path: Path
    history_start: date
    history_end: date
    replay_start: date
    schema: str = "prime"
    timezone: str = "UTC"
    fx_currency: str = "CNY"
    volume_min_ratio: float = 0.5
    volume_min_samples: int = 3
    expected_last_hour: int = 18
    coverage_min_events: int = 50
    alert_cancel_increase: int = 150
    alert_failure_increase_bps: int = 200
    alert_revenue_drop_percent: int = 10
    postgres_dsn: str = field(default="", repr=False)
    telegram_token: str = field(default="", repr=False)
    telegram_chat_id: str = field(default="", repr=False)

    def secrets(self) -> tuple[str, ...]:
        values = [self.postgres_dsn, self.telegram_token]
        if self.postgres_dsn:
            try:
                password = urlsplit(self.postgres_dsn).password
                if password:
                    values.extend((password, unquote(password)))
            except ValueError:
                pass
        return tuple(
            sorted({value for value in values if value}, key=len, reverse=True)
        )

    def public_summary(self) -> dict:
        return {
            "project_dir": str(self.project_dir),
            "data_dir": str(self.data_dir),
            "log_dir": str(self.log_dir),
            "db_path": str(self.db_path),
            "timezone": self.timezone,
            "schema": self.schema,
            "fx_currency": self.fx_currency,
            "history_start": self.history_start.isoformat(),
            "history_end": self.history_end.isoformat(),
            "replay_start": self.replay_start.isoformat(),
            "volume_min_ratio": self.volume_min_ratio,
            "volume_min_samples": self.volume_min_samples,
            "expected_last_hour": self.expected_last_hour,
            "coverage_min_events": self.coverage_min_events,
            "alert_cancel_increase": self.alert_cancel_increase,
            "alert_failure_increase_bps": self.alert_failure_increase_bps,
            "alert_revenue_drop_percent": self.alert_revenue_drop_percent,
            "postgres_configured": bool(self.postgres_dsn),
            "telegram_configured": bool(self.telegram_token and self.telegram_chat_id),
        }


def load_settings(project_dir: Path | None = None) -> Settings:
    """Read only this project's .env; process environment takes precedence."""
    root = (project_dir or Path.cwd()).resolve()
    values = {**dotenv_values(root / ".env"), **os.environ}

    def value(name: str, default: str = "") -> str:
        return str(values.get(name) or default).strip()

    def path(name: str, default: str) -> Path:
        candidate = Path(value(name, default)).expanduser()
        return (root / candidate).resolve()

    def day(name: str, default: date) -> date:
        try:
            return date.fromisoformat(value(name, default.isoformat()))
        except ValueError:
            raise ConfigurationError(
                f"{name} must be a date in YYYY-MM-DD format"
            ) from None

    def number(name: str, default, cast, minimum, maximum):
        try:
            result = cast(value(name, str(default)))
        except ValueError:
            raise ConfigurationError(f"{name} must be a valid number") from None
        if not minimum <= result <= maximum:
            raise ConfigurationError(f"{name} is outside its supported range")
        return result

    history_start = day("PRIME_HISTORY_START", HISTORY_START)
    history_end = day("PRIME_HISTORY_END", HISTORY_END)
    replay_start = day("PRIME_REPLAY_START", date(2026, 2, 1))

    if value("PRIME_TIMEZONE", "UTC") != "UTC":
        raise ConfigurationError("Only PRIME_TIMEZONE=UTC is supported")

    schema = value("PRIME_SCHEMA", "prime")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", schema):
        raise ConfigurationError("PRIME_SCHEMA must be a simple SQL identifier")
    fx_currency = value("PRIME_FX_CURRENCY", "CNY").upper()

    if not re.fullmatch(r"[A-Z]{3}", fx_currency):
        raise ConfigurationError(
            "PRIME_FX_CURRENCY must be a three-letter currency code"
        )
    dsn = value("PRIME_DSN")
    if dsn and not dsn.startswith("postgresql+psycopg://"):
        raise ConfigurationError("PRIME_DSN must use postgresql+psycopg://")

    try:
        report_periods(replay_start, history_start, history_end)
    except ValueError:
        raise ConfigurationError(
            "History bounds or PRIME_REPLAY_START are inconsistent"
        ) from None

    return Settings(
        project_dir=root,
        data_dir=path("PRIME_DATA_DIR", "data"),
        log_dir=path("PRIME_LOG_DIR", "logs"),
        db_path=path("PRIME_DB_PATH", "data/monitor.sqlite3"),
        history_start=history_start,
        history_end=history_end,
        replay_start=replay_start,
        schema=schema,
        fx_currency=fx_currency,
        volume_min_ratio=number("PRIME_VOLUME_MIN_RATIO", 0.5, float, 0.01, 1),
        volume_min_samples=number("PRIME_VOLUME_MIN_SAMPLES", 3, int, 2, 4),
        expected_last_hour=number("PRIME_EXPECTED_LAST_HOUR", 18, int, 0, 23),
        coverage_min_events=number("PRIME_COVERAGE_MIN_EVENTS", 50, int, 1, 1000000),
        alert_cancel_increase=number(
            "PRIME_ALERT_CANCEL_INCREASE", 150, int, 1, 1000000
        ),
        alert_failure_increase_bps=number(
            "PRIME_ALERT_FAILURE_INCREASE_BPS", 200, int, 1, 10000
        ),
        alert_revenue_drop_percent=number(
            "PRIME_ALERT_REVENUE_DROP_PERCENT", 10, int, 1, 100
        ),
        postgres_dsn=dsn,
        telegram_token=value("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=value("TELEGRAM_CHAT_ID"),
    )
