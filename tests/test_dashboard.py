import sqlite3
from datetime import date, timedelta
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from prime.dashboard_data import (
    DashboardError,
    anomaly_rows,
    load_dashboard,
    metric_rows,
    quality_rows,
    trend_rows,
)
from prime.factors import waterfall_png
from prime.pipeline import generate_report
from prime.storage import Store
from prime.telegram import METRIC_LABELS

DAY = date(2026, 6, 10)
APP = Path(__file__).parents[1] / "src/prime/dashboard.py"


def payload(day=DAY):
    metrics = dict.fromkeys(METRIC_LABELS, 5)
    metrics.update(revenue_kopecks=12345, failed_attempt_share="0.125")
    return {
        "schema_version": 4,
        "report_date": day.isoformat(),
        "data_mode": "offline",
        "status": "succeeded",
        "periods": {
            name: {"metrics": metrics} for name in ("day", "week", "previous_week")
        },
        "factors": {"available": False, "reason": "Fixture without factors"},
        "alerts": {"revenue_drop": {"state": "normal"}},
        "quality": [],
        "markdown": "# Fixture report\n",
    }


def save(settings, content):
    store = Store(settings.db_path)
    store.initialize(settings.replay_start)
    run = store.start_run(date.fromisoformat(content["report_date"]), "report")
    store.complete_run(run, content)
    return store


def test_missing_storage_is_not_created(settings):
    with pytest.raises(DashboardError, match="не найдено"):
        load_dashboard(settings.db_path)
    assert not settings.db_path.exists()


def test_load_reads_without_changing_cursor_runs_or_database(settings):
    store = save(settings, payload())
    before = store.summary()
    content = settings.db_path.read_bytes()
    data = load_dashboard(settings.db_path)
    assert list(data.reports) == [DAY]
    assert data.next_report_date == settings.replay_start.isoformat()
    assert data.runs[0]["status"] == "succeeded"
    assert settings.db_path.read_bytes() == content
    assert store.summary() == before


def test_missing_optional_tables_are_supported_without_migration(settings):
    save(settings, payload())
    with sqlite3.connect(settings.db_path) as connection:
        connection.execute("DROP TABLE replay_outbox")
        connection.execute("DROP TABLE telegram_deliveries")
    data = load_dashboard(settings.db_path)
    assert data.pending == []
    assert data.deliveries == {}
    with sqlite3.connect(settings.db_path) as connection:
        assert not connection.execute(
            "SELECT name FROM sqlite_master WHERE name = 'replay_outbox'"
        ).fetchall()


def test_unsupported_and_malformed_snapshots(settings):
    content = payload()
    content["schema_version"] = 1
    save(settings, content)
    data = load_dashboard(settings.db_path)
    assert not data.reports
    assert data.unsupported_dates == [DAY.isoformat()]
    with sqlite3.connect(settings.db_path) as connection:
        connection.execute("UPDATE report_snapshots SET payload_json = 'invalid'")
    with pytest.raises(DashboardError):
        load_dashboard(settings.db_path)


def test_invalid_database_has_safe_error(settings):
    settings.db_path.parent.mkdir(parents=True)
    settings.db_path.write_text("private-secret-broken-database")
    with pytest.raises(DashboardError) as error:
        load_dashboard(settings.db_path)
    assert "private-secret" not in str(error.value)


def test_trends_keep_missing_dates_and_confirmed_zero_separate(settings):
    first = payload()
    first["periods"]["day"]["metrics"]["active_subscriptions"] = 0
    save(settings, first)
    later = payload(DAY + timedelta(days=2))
    later["periods"]["day"]["metrics"]["active_subscriptions"] = None
    save(settings, later)
    rows = trend_rows(
        load_dashboard(settings.db_path),
        DAY,
        DAY + timedelta(days=2),
        "active_subscriptions",
    )
    assert [row["value"] for row in rows] == [0, None, None]
    assert rows[1]["status"] == "not_calculated"
    assert rows[0]["event_date"] == DAY - timedelta(days=1)


def test_metric_units_are_consistent(settings):
    save(settings, payload())
    data = load_dashboard(settings.db_path)
    rows = metric_rows(data.reports[DAY])
    assert rows[0]["День"] == "123.45"
    assert rows[4]["День"] == "12.50"
    assert trend_rows(data, DAY, DAY, "revenue_kopecks")[0]["value"] == 123.45
    assert trend_rows(data, DAY, DAY, "failed_attempt_share")[0]["value"] == 12.5


def test_history_is_filtered_and_preserves_incident_states(settings):
    content = payload()
    content["alerts"] = {
        "mass_cancellations": {
            "state": "ongoing",
            "value": 800,
            "baseline": 200,
            "threshold": 600,
        },
        "revenue_drop": {"state": "normal"},
    }
    content["quality"] = [
        {
            "day": "2026-06-09",
            "status": "warning",
            "metric_scope": "payments",
            "code": "low_volume",
            "detail": "fixture finding",
        }
    ]
    save(settings, content)
    data = load_dashboard(settings.db_path)
    anomalies = anomaly_rows(data, DAY, DAY)
    assert len(anomalies) == 1
    assert anomalies[0]["Состояние"] == "ongoing"
    assert anomalies[0]["Дата события"] == "2026-06-09"
    assert quality_rows(data, DAY, DAY)[0]["Проверка"] == "low_volume"
    assert not anomaly_rows(data, DAY + timedelta(days=1), DAY + timedelta(days=1))


def test_waterfall_renders_in_memory(settings, fixture_source):
    content = generate_report(settings, DAY, source=fixture_source)
    assert waterfall_png(content["factors"]).startswith(b"\x89PNG\r\n\x1a\n")


def app(settings, monkeypatch):
    monkeypatch.setenv("PRIME_PROJECT_DIR", str(settings.project_dir))
    return AppTest.from_file(str(APP), default_timeout=30)


def test_app_shows_empty_state_without_creating_database(settings, monkeypatch):
    view = app(settings, monkeypatch).run()
    assert not view.exception
    assert any("Хранилище не найдено" in item.value for item in view.info)
    assert not settings.db_path.exists()


def test_app_filters_and_refresh_are_read_only(settings, monkeypatch):
    store = save(settings, payload())
    save(settings, payload(DAY + timedelta(days=2)))
    before = store.summary()

    def no_network(*args, **kwargs):
        raise AssertionError("Dashboard must not request external data")

    monkeypatch.setattr("requests.sessions.Session.request", no_network)
    view = app(settings, monkeypatch).run()
    assert not view.exception
    assert len(view.tabs) == 5
    assert "2026-06-12" in view.subheader[0].value
    view.sidebar.selectbox[0].select(DAY).run()
    assert not view.exception
    assert "2026-06-10" in view.subheader[0].value
    view.main.selectbox[0].select("active_subscriptions").run()
    view.sidebar.button[0].click().run()
    assert not view.exception
    assert store.summary() == before
    assert not (settings.project_dir / "reports").exists()


def test_app_handles_real_report_fx_and_waterfall(
    settings, fixture_source, monkeypatch
):
    generate_report(settings, DAY, source=fixture_source)
    view = app(settings, monkeypatch).run()
    assert not view.exception
    assert any("Эквивалент выручки" in item.value for item in view.subheader)
