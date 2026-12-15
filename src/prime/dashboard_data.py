"""Read-only dashboard queries and presentation data; never calculate reports."""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from prime.reports import display_metric
from prime.telegram import METRIC_LABELS, alert_lines


class DashboardError(RuntimeError):
    """Local saved results are unavailable or incompatible."""


@dataclass(frozen=True)
class DashboardData:
    reports: dict[date, dict]
    runs: list[dict]
    next_report_date: str | None
    pending: list[dict]
    deliveries: dict[str, int]
    unsupported_dates: list[str]


def load_dashboard(db_path: Path) -> DashboardData:
    """Read one consistent SQLite snapshot without initialization or migrations."""
    if not db_path.is_file():
        raise DashboardError("Хранилище не найдено. Сначала выполните prime report.")
    try:
        with closing(
            sqlite3.connect(
                db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5
            )
        ) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN")
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            if not {"report_snapshots", "runs", "replay_state"} <= tables:
                raise DashboardError("Хранилище несовместимо. Выполните prime check.")
            reports = {}
            unsupported = []
            for row in connection.execute(
                "SELECT report_date, payload_json FROM report_snapshots "
                "ORDER BY report_date"
            ):
                payload = json.loads(row["payload_json"])
                if payload.get("schema_version") != 4:
                    unsupported.append(row["report_date"])
                    continue
                reports[date.fromisoformat(row["report_date"])] = payload
            runs = [
                dict(row)
                for row in connection.execute(
                    "SELECT report_date, mode, status, started_at, "
                    "finished_at, error_type "
                    "FROM runs ORDER BY started_at DESC LIMIT 100"
                )
            ]
            state = connection.execute(
                "SELECT next_report_date FROM replay_state WHERE singleton = 1"
            ).fetchone()
            pending = (
                [
                    dict(row)
                    for row in connection.execute(
                        "SELECT report_date, namespace FROM replay_outbox "
                        "WHERE delivered_at IS NULL ORDER BY report_date"
                    )
                ]
                if "replay_outbox" in tables
                else []
            )
            deliveries = (
                {
                    row[0]: row[1]
                    for row in connection.execute(
                        "SELECT status, COUNT(*) FROM telegram_deliveries "
                        "GROUP BY status"
                    )
                }
                if "telegram_deliveries" in tables
                else {}
            )
        return DashboardData(
            reports, runs, state[0] if state else None, pending, deliveries, unsupported
        )
    except (sqlite3.Error, ValueError, TypeError, AttributeError):
        raise DashboardError(
            "Не удалось прочитать сохранённые результаты. "
            "Проверьте локальное хранилище."
        ) from None


def metric_rows(payload: dict) -> list[dict]:
    return [
        {
            "Показатель": label,
            **{
                title: display_metric(
                    metric, payload["periods"][period]["metrics"][metric]
                )
                for period, title in (
                    ("day", "День"),
                    ("week", "7 дней"),
                    ("previous_week", "Предыдущие 7 дней"),
                )
            },
        }
        for metric, label in METRIC_LABELS.items()
    ]


def trend_rows(data: DashboardData, start: date, end: date, metric: str) -> list[dict]:
    """Calendar gaps stay missing; daily values never sum subscription stocks."""
    if start > end or metric not in METRIC_LABELS:
        raise ValueError("Invalid trend selection")
    rows = []
    day = start
    while day <= end:
        payload = data.reports.get(day)
        raw = payload["periods"]["day"]["metrics"][metric] if payload else None
        value = float(display_metric(metric, raw)) if raw is not None else None
        rows.append(
            {
                "report_date": day,
                "event_date": day - timedelta(days=1),
                "value": value,
                "status": payload["status"] if payload else "not_calculated",
            }
        )
        day += timedelta(days=1)
    return rows


def anomaly_rows(data: DashboardData, start: date, end: date) -> list[dict]:
    rows = []
    for day, payload in sorted(data.reports.items()):
        if not start <= day <= end:
            continue
        for rule, finding in payload.get("alerts", {}).items():
            if finding["state"] == "normal":
                continue
            rows.append(
                {
                    "Дата отчёта": day.isoformat(),
                    "Дата события": (day - timedelta(days=1)).isoformat(),
                    "Правило": rule,
                    "Состояние": finding["state"],
                    "Описание": " ".join(alert_lines({rule: finding})),
                }
            )
    return rows


def quality_rows(data: DashboardData, start: date, end: date) -> list[dict]:
    return [
        {
            "Дата отчёта": day.isoformat(),
            "Дата события": finding["day"],
            "Состояние": finding["status"],
            "Область": finding["metric_scope"],
            "Проверка": finding["code"],
            "Описание": finding["detail"],
        }
        for day, payload in sorted(data.reports.items())
        if start <= day <= end
        for finding in payload.get("quality", [])
        if finding["status"] != "ok"
    ]
