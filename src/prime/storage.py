"""Transactional local run history, report snapshots and replay position."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from prime.models import SOURCES, Observation, SubscriptionDay


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


class StorageError(RuntimeError):
    """Inconsistent run state or an attempted replay skip."""


class Store:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield connection
        finally:
            connection.close()

    def initialize(self, replay_start: date) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    report_date TEXT NOT NULL,
                    mode TEXT NOT NULL CHECK (mode IN ('report', 'replay', 'backfill')),
                    status TEXT NOT NULL CHECK (
                        status IN ('running', 'succeeded', 'degraded', 'failed')
                    ),
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    error_type TEXT
                );
                CREATE TABLE IF NOT EXISTS processed_days (
                    report_date TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES runs(run_id),
                    status TEXT NOT NULL CHECK (status IN ('succeeded', 'degraded')),
                    processed_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS report_snapshots (
                    report_date TEXT PRIMARY KEY
                        REFERENCES processed_days(report_date),
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS replay_state (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    next_report_date TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS source_observations (
                    source TEXT NOT NULL,
                    day TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (source, day)
                );
                CREATE TABLE IF NOT EXISTS subscription_days (
                    day TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS telegram_deliveries (
                    delivery_key TEXT PRIMARY KEY,
                    status TEXT NOT NULL CHECK (
                        status IN ('sending', 'sent', 'failed', 'unknown')
                    ),
                    content_hash TEXT NOT NULL,
                    message_id INTEGER,
                    error_type TEXT,
                    retry_at TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS replay_outbox (
                    report_date TEXT PRIMARY KEY,
                    namespace TEXT NOT NULL CHECK (namespace IN ('test', 'production')),
                    delivered_at TEXT
                );
                CREATE TABLE IF NOT EXISTS telegram_resolution_events (
                    event_id INTEGER PRIMARY KEY,
                    delivery_key TEXT NOT NULL
                        REFERENCES telegram_deliveries(delivery_key),
                    action TEXT NOT NULL CHECK (action IN ('retry', 'mark-sent')),
                    previous_status TEXT NOT NULL,
                    previous_message_id INTEGER,
                    previous_error_type TEXT,
                    previous_updated_at TEXT NOT NULL,
                    resolved_at TEXT NOT NULL
                );
            """)
            with connection:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO replay_state (singleton, next_report_date)
                    VALUES (1, ?)
                    """,
                    (replay_start.isoformat(),),
                )

    def start_run(self, report_date: date, mode: str) -> str:
        if mode not in {"report", "replay", "backfill"}:
            raise ValueError("Unsupported run mode")
        run_id = uuid4().hex
        with self.connect() as connection, connection:
            connection.execute(
                """
                INSERT INTO runs (run_id, report_date, mode, status, started_at)
                VALUES (?, ?, ?, 'running', ?)
                """,
                (run_id, report_date.isoformat(), mode, utc_now()),
            )
        return run_id

    def complete_run(
        self,
        run_id: str,
        payload: dict,
        *,
        degraded: bool = False,
        observations: list[Observation] | None = None,
        subscriptions: list[SubscriptionDay] | None = None,
        delivery_namespace: str | None = None,
    ) -> None:
        """Atomically replace a day's snapshot and advance only replay runs."""
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        status = "degraded" if degraded else "succeeded"

        with self.connect() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            run = connection.execute(
                "SELECT report_date, mode, status FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if run is None or run["status"] != "running":
                raise StorageError("Only an existing running run can be completed")
            if delivery_namespace is not None and (
                run["mode"] != "replay"
                or delivery_namespace not in {"test", "production"}
            ):
                raise StorageError(
                    "Delivery intent requires a replay and valid namespace"
                )

            report_day = date.fromisoformat(run["report_date"])
            if run["mode"] == "replay":
                if delivery_namespace is not None:
                    connection.execute(
                        "INSERT INTO replay_outbox (report_date, namespace) "
                        "VALUES (?, ?)",
                        (report_day.isoformat(), delivery_namespace),
                    )
                state = connection.execute(
                    "SELECT next_report_date FROM replay_state WHERE singleton = 1"
                ).fetchone()
                if state is None or state["next_report_date"] != report_day.isoformat():
                    raise StorageError("Replay must process its next unprocessed date")

            for item in observations or []:
                connection.execute(
                    """
                    INSERT INTO source_observations (source, day, payload_json)
                    VALUES (?, ?, ?)
                    ON CONFLICT (source, day) DO UPDATE SET
                        payload_json = excluded.payload_json
                    """,
                    (
                        item.source,
                        item.day.isoformat(),
                        json.dumps(item.to_dict(), ensure_ascii=False, allow_nan=False),
                    ),
                )
            for item in subscriptions or []:
                connection.execute(
                    """
                    INSERT INTO subscription_days (day, payload_json) VALUES (?, ?)
                    ON CONFLICT (day) DO UPDATE SET
                        payload_json = excluded.payload_json
                    """,
                    (
                        item.day.isoformat(),
                        json.dumps(item.to_dict(), ensure_ascii=False, allow_nan=False),
                    ),
                )
            connection.execute(
                """
                INSERT INTO processed_days (report_date, run_id, status, processed_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (report_date) DO UPDATE SET
                    run_id = excluded.run_id,
                    status = excluded.status,
                    processed_at = excluded.processed_at
                """,
                (report_day.isoformat(), run_id, status, utc_now()),
            )
            connection.execute(
                """
                INSERT INTO report_snapshots (report_date, payload_json)
                VALUES (?, ?)
                ON CONFLICT (report_date) DO UPDATE SET
                    payload_json = excluded.payload_json
                """,
                (report_day.isoformat(), encoded),
            )
            if run["mode"] == "replay":
                connection.execute(
                    "UPDATE replay_state SET next_report_date = ? WHERE singleton = 1",
                    ((report_day + timedelta(days=1)).isoformat(),),
                )
            connection.execute(
                "UPDATE runs SET status = ?, finished_at = ? WHERE run_id = ?",
                (status, utc_now(), run_id),
            )

    def fail_run(self, run_id: str, error: Exception) -> None:
        """Record an exception's type only, never its potentially secret message."""
        with self.connect() as connection, connection:
            cursor = connection.execute(
                """
                UPDATE runs SET status = 'failed', finished_at = ?, error_type = ?
                WHERE run_id = ? AND status = 'running'
                """,
                (utc_now(), type(error).__name__, run_id),
            )
            if cursor.rowcount != 1:
                raise StorageError("Only an existing running run can fail")

    def recover_interrupted_runs(self) -> None:
        """Call only while owning the OS calculation lock."""
        with self.connect() as connection, connection:
            connection.execute(
                """
                UPDATE runs SET status = 'failed', finished_at = ?,
                    error_type = 'InterruptedRun'
                WHERE status = 'running'
                """,
                (utc_now(),),
            )

    def pending_replay_delivery(self) -> dict | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT report_date, namespace FROM replay_outbox "
                "WHERE delivered_at IS NULL ORDER BY report_date LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def complete_replay_delivery(self, report_date: date) -> None:
        with self.connect() as connection, connection:
            connection.execute(
                "UPDATE replay_outbox SET delivered_at = ? WHERE report_date = ?",
                (utc_now(), report_date.isoformat()),
            )

    def next_report_date(self) -> date:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT next_report_date FROM replay_state WHERE singleton = 1"
            ).fetchone()
        if row is None:
            raise StorageError("Local storage has not been initialized")
        return date.fromisoformat(row["next_report_date"])

    def snapshot(self, report_date: date) -> dict | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT payload_json FROM report_snapshots WHERE report_date = ?",
                (report_date.isoformat(),),
            ).fetchone()
        return json.loads(row["payload_json"]) if row else None

    def save_fx_enrichment(
        self, report_date: date, expected: dict, enriched: dict
    ) -> bool:
        """Save FX enrichment only if the original snapshot is still current."""
        encoded = json.dumps(enriched, ensure_ascii=False, allow_nan=False)
        with self.connect() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT payload_json FROM report_snapshots WHERE report_date = ?",
                (report_date.isoformat(),),
            ).fetchone()
            if row is None or json.loads(row["payload_json"]) != expected:
                return False
            connection.execute(
                "UPDATE report_snapshots SET payload_json = ? WHERE report_date = ?",
                (encoded, report_date.isoformat()),
            )
            connection.execute(
                "UPDATE processed_days SET status = ? WHERE report_date = ?",
                (enriched["status"], report_date.isoformat()),
            )
        return True

    def observations(self, start: date, end: date) -> dict:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT payload_json FROM source_observations
                WHERE day >= ? AND day < ?
                """,
                (start.isoformat(), end.isoformat()),
            ).fetchall()
        items = [Observation.from_dict(json.loads(row["payload_json"])) for row in rows]
        return {(item.source, item.day): item for item in items}

    def subscriptions(self, start: date, end: date) -> dict[date, SubscriptionDay]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT payload_json FROM subscription_days WHERE day >= ? AND day < ?",
                (start.isoformat(), end.isoformat()),
            ).fetchall()
        items = [
            SubscriptionDay.from_dict(json.loads(row["payload_json"])) for row in rows
        ]
        return {item.day: item for item in items}

    def summary(self) -> dict:
        with self.connect() as connection:
            counts = {
                row["status"]: row["count"]
                for row in connection.execute(
                    "SELECT status, COUNT(*) AS count FROM runs GROUP BY status"
                )
            }
            processed = connection.execute(
                "SELECT COUNT(*) FROM processed_days"
            ).fetchone()[0]
        return {
            "next_report_date": self.next_report_date().isoformat(),
            "pending_replay_delivery": self.pending_replay_delivery(),
            "processed_days": processed,
            "runs_by_status": counts,
        }

    def cache_sources(
        self,
        observations: list[Observation],
        subscriptions: list[SubscriptionDay],
    ) -> None:
        """Save complete source days without marking any report as processed."""
        if not observations and not subscriptions:
            return

        keys = [(item.source, item.day) for item in observations]
        days = {item.day for item in observations}

        expected = {(source, day) for source in SOURCES for day in days}

        subscription_dates = [item.day for item in subscriptions]

        if (
            len(keys) != len(set(keys))
            or set(keys) != expected
            or len(subscription_dates) != len(set(subscription_dates))
            or set(subscription_dates) != days
        ):
            raise StorageError("Source cache batch must contain complete days")

        with self.connect() as connection, connection:
            connection.executemany(
                """
                INSERT INTO source_observations (
                    source,
                    day,
                    payload_json
                )
                VALUES (?, ?, ?)
                ON CONFLICT (source, day)
                DO UPDATE SET payload_json = excluded.payload_json
                """,
                [
                    (
                        item.source,
                        item.day.isoformat(),
                        json.dumps(
                            item.to_dict(),
                            ensure_ascii=False,
                            allow_nan=False,
                        ),
                    )
                    for item in observations
                ],
            )

            connection.executemany(
                """
                INSERT INTO subscription_days (day, payload_json)
                VALUES (?, ?)
                ON CONFLICT (day)
                DO UPDATE SET payload_json = excluded.payload_json
                """,
                [
                    (
                        item.day.isoformat(),
                        json.dumps(
                            item.to_dict(),
                            ensure_ascii=False,
                            allow_nan=False,
                        ),
                    )
                    for item in subscriptions
                ],
            )
