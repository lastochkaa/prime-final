from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError

from prime.config import ConfigurationError
from prime.models import Observation
from prime.pipeline import date_window
from prime.sources import postgres
from prime.sources.postgres import (
    PostgresSource,
    aggregate_statement,
    exact_integer,
    is_transient_connection_error,
    normalize_result,
)


def test_queries_are_bounded_aggregate_queries_with_bound_time_parameters():
    statement = aggregate_statement("payments", "prime")
    compiled = statement.compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert "%(start)s" in sql and "%(end)s" in sql
    assert "payments.paid_at >=" in sql
    assert "payments.paid_at <" in sql
    assert "GROUP BY" in sql
    assert "timezone(" in sql
    assert "SELECT *" not in sql
    assert "2026-" not in sql


def test_schema_is_quoted_as_an_identifier_not_interpolated_as_sql():
    sql = str(
        aggregate_statement("payments", 'bad";DROP TABLE x;--').compile(
            dialect=postgresql.dialect()
        )
    )
    assert '"bad"";DROP TABLE x;--".payments' in sql


def test_empty_source_result_preserves_absence_instead_of_claiming_valid_metrics():
    rows = normalize_result(
        "payments",
        [],
        date_window(date(2026, 6, 8), date(2026, 6, 10)),
        datetime(2026, 12, 1, tzinfo=UTC),
    )
    assert len(rows) == 2
    assert rows[0].event_count == 0
    assert rows[0].last_event is None
    assert rows[0].fields["revenue_kopecks"] == 0
    # Publication of this raw zero is forbidden by the separate quality layer.


@pytest.mark.parametrize(
    "value", [Decimal("12.5"), Decimal("NaN"), Decimal("Infinity")]
)
def test_fractional_kopecks_and_nonfinite_numbers_are_rejected(value):
    with pytest.raises(ValueError):
        exact_integer(value)


def test_decimal_integer_is_not_converted_via_float():
    assert exact_integer(Decimal("12345678901234567890.00")) == 12345678901234567890


def test_missing_credentials_do_not_attempt_a_connection(settings):
    with pytest.raises(ConfigurationError, match="PRIME_DSN"):
        PostgresSource(settings).fetch(date_window(date(2026, 6, 8), date(2026, 6, 10)))


def test_observation_rejects_naive_time_and_round_trips_valid_evidence():
    with pytest.raises(ValueError, match="timezone-aware"):
        Observation(
            "transactions",
            date(2026, 6, 9),
            1,
            datetime(2026, 6, 9),
            datetime(2026, 6, 9),
            datetime.now(UTC),
        )
    valid = Observation(
        "transactions",
        date(2026, 6, 9),
        0,
        None,
        None,
        datetime.now(UTC),
    )
    assert Observation.from_dict(valid.to_dict()) == valid


def test_adapter_uses_one_readonly_snapshot_and_disposes_engine(settings, monkeypatch):
    configured = replace(
        settings, postgres_dsn="postgresql+psycopg://user:test-password@localhost/prime"
    )
    engine = MagicMock()
    connection = engine.connect.return_value.__enter__.return_value
    connection.execution_options.return_value = connection

    def execute(statement, parameters=None):
        response = MagicMock()
        if str(statement) == "SET TRANSACTION READ ONLY":
            return response
        assert parameters["start"] == datetime(2026, 6, 9, tzinfo=UTC)
        assert parameters["end"] == datetime(2026, 6, 10, tzinfo=UTC)
        response.mappings.return_value.all.return_value = []
        return response

    connection.execute.side_effect = execute
    factory = MagicMock(return_value=engine)
    monkeypatch.setattr(postgres, "create_engine", factory)
    result = PostgresSource(configured).fetch(
        date_window(date(2026, 6, 9), date(2026, 6, 10))
    )
    assert len(result) == 4
    assert connection.execute.call_count == 5
    connection.execution_options.assert_called_once_with(
        isolation_level="REPEATABLE READ"
    )
    engine.dispose.assert_called_once()
    assert factory.call_args.kwargs["hide_parameters"] is True


def test_adapter_propagates_query_failure_instead_of_returning_empty_data(
    settings, monkeypatch
):
    configured = replace(
        settings, postgres_dsn="postgresql+psycopg://user:test-password@localhost/prime"
    )
    engine = MagicMock()
    connection = engine.connect.return_value.__enter__.return_value
    connection.execution_options.return_value = connection
    connection.execute.side_effect = TimeoutError("synthetic connection failure")
    monkeypatch.setattr(postgres, "create_engine", lambda *args, **kwargs: engine)
    with pytest.raises(TimeoutError):
        PostgresSource(configured).fetch(
            date_window(date(2026, 6, 9), date(2026, 6, 10))
        )
    engine.dispose.assert_called_once()


@pytest.mark.parametrize(
    "message,state,expected",
    [
        ("SSL error: unexpected eof while reading", None, True),
        ("connection timeout expired", None, True),
        ("server closed the connection unexpectedly", None, True),
        ("connection lost", "08006", True),
        ("server restarting", "57P01", True),
        ("password authentication failed", None, False),
        ("bad credentials", "28P01", False),
        ("permission denied", "42501", False),
        ("canceling statement due to statement timeout", "57014", False),
        ("an unspecified database error", None, False),
    ],
)
def test_retry_classifier_does_not_retry_password_or_sql_errors(
    message, state, expected
):
    original = RuntimeError(message)
    if state:
        original.sqlstate = state
    error = OperationalError(None, None, original)
    assert is_transient_connection_error(error) is expected


def test_transient_connection_is_retried_with_bounded_pauses(settings, monkeypatch):
    configured = replace(
        settings, postgres_dsn="postgresql+psycopg://user:test-password@localhost/prime"
    )
    reader = PostgresSource(configured)
    error = OperationalError(
        None, None, RuntimeError("SSL error: unexpected eof while reading")
    )
    fetch = MagicMock(side_effect=[error, error, []])
    pause = MagicMock()
    monkeypatch.setattr(reader, "_fetch_once", fetch)
    monkeypatch.setattr(postgres.time, "sleep", pause)
    assert reader.fetch(date_window(date(2026, 6, 9), date(2026, 6, 10))) == []
    assert fetch.call_count == 3
    assert [call.args[0] for call in pause.call_args_list] == [1, 2]


def test_persistent_connection_failure_stops_after_three_attempts(
    settings, monkeypatch
):
    configured = replace(
        settings, postgres_dsn="postgresql+psycopg://user:test-password@localhost/prime"
    )
    reader = PostgresSource(configured)
    error = OperationalError(None, None, RuntimeError("connection timeout expired"))
    fetch = MagicMock(side_effect=error)
    monkeypatch.setattr(reader, "_fetch_once", fetch)
    monkeypatch.setattr(postgres.time, "sleep", lambda delay: None)
    with pytest.raises(OperationalError):
        reader.fetch(date_window(date(2026, 6, 9), date(2026, 6, 10)))
    assert fetch.call_count == 3


def test_wrong_password_is_not_retried(settings, monkeypatch):
    configured = replace(
        settings, postgres_dsn="postgresql+psycopg://user:test-password@localhost/prime"
    )
    reader = PostgresSource(configured)
    error = OperationalError(None, None, RuntimeError("password authentication failed"))
    fetch = MagicMock(side_effect=error)
    pause = MagicMock()
    monkeypatch.setattr(reader, "_fetch_once", fetch)
    monkeypatch.setattr(postgres.time, "sleep", pause)
    with pytest.raises(OperationalError):
        reader.fetch(date_window(date(2026, 6, 9), date(2026, 6, 10)))
    fetch.assert_called_once()
    pause.assert_not_called()
