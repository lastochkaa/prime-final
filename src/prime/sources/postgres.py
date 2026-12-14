"""Bounded aggregates and historical subscription stocks, never full tables."""

import logging
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import (
    Column,
    Date,
    DateTime,
    MetaData,
    Numeric,
    String,
    Table,
    bindparam,
    cast,
    create_engine,
    func,
    or_,
    select,
    text,
)
from sqlalchemy.exc import OperationalError

from prime.config import ConfigurationError, Settings
from prime.models import PAYMENT_FIELDS, SOURCES, Observation, SubscriptionDay
from prime.periods import DateWindow
from prime.sources.subscriptions import (
    reconstruct_subscription_days,
    subscription_statements,
)

logger = logging.getLogger(__name__)

EVENT_COLUMNS = {
    "payments": "paid_at",
    "transactions": "occurred_at",
    "service_usage": "started_at",
    "support_tickets": "created_at",
}


def aggregate_statement(source: str, schema: str):
    """Schema is a quoted SQL identifier; time limits are bound values."""
    event_column = EVENT_COLUMNS[source]
    columns = [Column(event_column, DateTime(timezone=True))]
    if source == "payments":
        columns.extend((Column("amount", Numeric()), Column("status", String())))
    table = Table(source, MetaData(), *columns, schema=schema)
    event = table.c[event_column]
    utc_day = cast(func.timezone("UTC", event), Date)
    aggregates = [
        utc_day.label("day"),
        func.count().label("event_count"),
        func.min(event).label("first_event"),
        func.max(event).label("last_event"),
    ]
    if source == "payments":
        amount, status = table.c.amount, table.c.status
        aggregates.extend(
            [
                func.count().filter(status == "success").label("successful"),
                func.count().filter(status == "failed").label("failed"),
                func.count().filter(status == "refunded").label("refunded"),
                (
                    func.coalesce(func.sum(amount).filter(status == "success"), 0) * 100
                ).label("revenue_kopecks"),
                func.count()
                .filter(or_(amount.is_(None), amount <= 0))
                .label("invalid_amounts"),
                func.count()
                .filter(
                    or_(
                        status.is_(None),
                        status.not_in(("success", "failed", "refunded")),
                    )
                )
                .label("invalid_statuses"),
            ]
        )
    return (
        select(*aggregates)
        .where(
            event >= bindparam("start", type_=DateTime(timezone=True)),
            event < bindparam("end", type_=DateTime(timezone=True)),
        )
        .group_by(utc_day)
        .order_by(utc_day)
    )


def normalize_result(
    source: str,
    rows,
    window: DateWindow,
    retrieved_at: datetime,
) -> list[Observation]:
    """An empty aggregate means no observed events, NOT a valid zero metric."""
    by_day = {}
    for row in rows:
        day = row["day"]
        if not window.start.date() <= day < window.end.date() or day in by_day:
            raise ValueError("Unexpected or duplicate source aggregate date")
        by_day[day] = row

    observations = []
    for offset in range(window.days):
        day = window.start.date() + timedelta(days=offset)
        row = by_day.get(day)
        fields = {}
        if source == "payments":
            fields = {
                name: exact_integer(row[name]) if row else 0 for name in PAYMENT_FIELDS
            }
        observations.append(
            Observation(
                source=source,
                day=day,
                event_count=exact_integer(row["event_count"]) if row else 0,
                first_event=row["first_event"] if row else None,
                last_event=row["last_event"] if row else None,
                retrieved_at=retrieved_at,
                fields=fields,
            )
        )
    return observations


def exact_integer(value) -> int:
    """Never silently truncate a fractional kopeck or count."""
    number = Decimal(value)
    if not number.is_finite() or number != number.to_integral_value():
        raise ValueError("Source aggregate is not an exact integer")
    return int(number)


def is_transient_connection_error(error: OperationalError) -> bool:
    """Do not retry invalid credentials, SQL errors or statement timeouts."""
    state = getattr(error.orig, "sqlstate", None)
    if state:
        return state.startswith("08") or state in {"57P01", "57P02", "57P03"}
    # libpq connection/SSL failures often have no PostgreSQL SQLSTATE.
    # Inspect the message internally, but never include it in retry warnings.
    message = str(error.orig).lower()
    if any(
        marker in message
        for marker in ("authentication failed", "password", "permission denied")
    ):
        return False
    return error.connection_invalidated or any(
        marker in message
        for marker in (
            "unexpected eof",
            "server closed the connection",
            "connection is closed",
            "connection reset",
            "connection refused",
            "connection timeout",
            "timeout expired",
            "timed out",
            "network is unreachable",
        )
    )


class PostgresSource:
    def __init__(self, settings: Settings):
        self.settings = settings

    def fetch(self, window: DateWindow) -> list[Observation]:
        return self._with_retries(window, self._fetch_once)

    def fetch_subscriptions(self, window: DateWindow) -> list[SubscriptionDay]:
        return self._with_retries(window, self._fetch_subscriptions_once)

    def _with_retries(self, window, fetch_once):
        if not self.settings.postgres_dsn:
            raise ConfigurationError("PRIME_DSN is required for uncached source dates")

        for attempt in range(1, 4):
            try:
                return fetch_once(window)
            except OperationalError as exc:
                if attempt == 3 or not is_transient_connection_error(exc):
                    raise
                logger.warning(
                    "Temporary source connection failure start=%s "
                    "end_exclusive=%s attempt=%s next_attempt=%s error_type=%s",
                    window.start.date(),
                    window.end.date(),
                    attempt,
                    attempt + 1,
                    type(exc.orig).__name__,
                )
                time.sleep(attempt)
        raise AssertionError("Unreachable retry state")

    def _fetch_once(self, window: DateWindow) -> list[Observation]:
        """A retry gets a fresh connection and reruns the whole read-only snapshot."""
        engine = create_engine(
            self.settings.postgres_dsn,
            connect_args={"connect_timeout": 10},
            hide_parameters=True,
        )
        retrieved_at = datetime.now(UTC)
        observations = []
        try:
            with engine.connect() as connection:
                connection = connection.execution_options(
                    isolation_level="REPEATABLE READ"
                )
                with connection.begin():
                    connection.execute(text("SET TRANSACTION READ ONLY"))
                    for source in SOURCES:
                        rows = (
                            connection.execute(
                                aggregate_statement(source, self.settings.schema),
                                {"start": window.start, "end": window.end},
                            )
                            .mappings()
                            .all()
                        )
                        normalized = normalize_result(
                            source, rows, window, retrieved_at
                        )
                        observations.extend(normalized)
                        logger.info(
                            "Source loaded source=%s start=%s end_exclusive=%s "
                            "events=%s aggregate_days=%s",
                            source,
                            window.start.date(),
                            window.end.date(),
                            sum(item.event_count for item in normalized),
                            len(rows),
                        )
        finally:
            engine.dispose()
        return observations

    def _fetch_subscriptions_once(self, window: DateWindow) -> list[SubscriptionDay]:
        engine = create_engine(
            self.settings.postgres_dsn,
            connect_args={"connect_timeout": 10},
            hide_parameters=True,
        )
        retrieved_at = datetime.now(UTC)
        opening, events = subscription_statements(self.settings.schema)
        parameters = {"start": window.start, "end": window.end}
        try:
            with engine.connect() as connection:
                connection = connection.execution_options(
                    isolation_level="REPEATABLE READ"
                )
                with connection.begin():
                    connection.execute(text("SET TRANSACTION READ ONLY"))
                    opening_rows = (
                        connection.execute(opening, parameters).mappings().all()
                    )
                    event_rows = connection.execute(events, parameters).mappings().all()
            days = reconstruct_subscription_days(
                opening_rows, event_rows, window, retrieved_at
            )
            logger.info(
                "Subscriptions loaded start=%s end_exclusive=%s days=%s "
                "new=%s cancelled=%s",
                window.start.date(),
                window.end.date(),
                len(days),
                sum(item.total("new_subscriptions") for item in days),
                sum(item.total("cancelled_subscriptions") for item in days),
            )
            return days
        finally:
            engine.dispose()
