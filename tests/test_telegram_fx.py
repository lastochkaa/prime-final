from copy import deepcopy
from dataclasses import replace
from datetime import date
from unittest.mock import Mock

import pytest

from prime import fx
from prime.fx import RateCache
from prime.pipeline import generate_report
from prime.runner import replay
from prime.sources.cbr import RateUnavailable
from prime.storage import Store
from prime.telegram import deliver_report

DAY = date(2026, 8, 20)


@pytest.fixture
def ready(settings, fixture_source):
    settings = replace(settings, telegram_token="fixture-token", telegram_chat_id="123")
    generate_report(settings, DAY, source=fixture_source)
    with Store(settings.db_path).connect() as connection, connection:
        connection.execute("DELETE FROM fx_rates")
    generate_report(settings, DAY, offline=True)
    return settings


def client():
    sender = Mock()
    sender.send.return_value = {"status": "sent", "message_id": 1}
    return sender


def test_real_send_attempts_missing_fx_and_persists_without_recalculating_rub(ready):
    store = Store(ready.db_path)
    before = store.snapshot(DAY)
    summary = store.summary()
    reader = Mock(wraps=fx.fetch_rate)
    sender = client()
    deliver_report(ready, DAY, send=True, client=sender, fx_fetcher=reader)
    assert reader.call_count == 14
    assert {call.args[0] for call in reader.call_args_list} == {
        date.fromisoformat(day) for day in before["fx"]["required_days"]
    }
    after = store.snapshot(DAY)
    assert after["fx"]["status"] == "complete"
    assert after["fx"]["mode"] == "online_with_cache"
    assert after["status"] == "succeeded"
    assert after["fx_updated_at"]
    for name in before["periods"]:
        assert after["periods"][name]["metrics"] == before["periods"][name]["metrics"]
    assert after["alerts"] == before["alerts"]
    assert after["factors"] == before["factors"]
    assert store.summary() == summary
    assert "N/A / N/A / N/A" not in sender.send.call_args_list[0].args[0]
    assert "FX status: complete" in after["markdown"]


def test_only_missing_days_are_fetched(ready):
    store = Store(ready.db_path)
    first = date.fromisoformat(store.snapshot(DAY)["fx"]["required_days"][0])
    RateCache(ready.db_path).save(fx.fetch_rate(first, "CNY"))
    reader = Mock(wraps=fx.fetch_rate)
    deliver_report(ready, DAY, send=True, client=client(), fx_fetcher=reader)
    assert reader.call_count == 13
    assert first not in {call.args[0] for call in reader.call_args_list}


def test_cbr_failure_does_not_block_ruble_delivery(ready):
    reader = Mock(side_effect=RateUnavailable("ReadTimeout; attempts=3"))
    sender = client()
    result = deliver_report(ready, DAY, send=True, client=sender, fx_fetcher=reader)
    assert reader.call_count == 14
    assert all(item["status"] == "sent" for item in result["messages"])
    text = sender.send.call_args_list[0].args[0]
    assert "N/A / N/A / N/A" in text
    assert "Часть исторических курсов недоступна" in text
    assert Store(ready.db_path).snapshot(DAY)["status"] == "degraded"


@pytest.mark.parametrize("send", [False, True])
def test_preview_and_skip_fx_update_do_not_request_rates(ready, send):
    store = Store(ready.db_path)
    before = store.snapshot(DAY)
    reader = Mock(side_effect=AssertionError("must not fetch"))
    deliver_report(
        ready, DAY, send=send, update_fx=False, client=client(), fx_fetcher=reader
    )
    reader.assert_not_called()
    assert store.snapshot(DAY) == before


def test_default_preview_is_network_free(ready, monkeypatch):
    reader = Mock(side_effect=AssertionError("must not fetch"))
    monkeypatch.setattr("prime.fx.fetch_rate", reader)
    before = Store(ready.db_path).snapshot(DAY)
    assert deliver_report(ready, DAY)["dry_run"]
    reader.assert_not_called()
    assert Store(ready.db_path).snapshot(DAY) == before


@pytest.mark.parametrize("status", ["sent", "unknown", "sending"])
def test_sent_or_ambiguous_summary_is_not_enriched_or_resent(ready, status):
    sender = client()
    sender.send.return_value = {"status": "unknown", "error_type": "ReadTimeout"}
    deliver_report(ready, DAY, send=True, client=sender, update_fx=False)
    store = Store(ready.db_path)
    with store.connect() as connection, connection:
        connection.execute("UPDATE telegram_deliveries SET status = ?", (status,))
    before = store.snapshot(DAY)
    reader = Mock(side_effect=AssertionError("must not fetch"))
    result = deliver_report(ready, DAY, send=True, client=client(), fx_fetcher=reader)
    assert result["messages"][0]["skipped"]
    reader.assert_not_called()
    assert store.snapshot(DAY) == before


def test_quality_degradation_is_not_removed_by_successful_fx(ready):
    store = Store(ready.db_path)
    original = store.snapshot(DAY)
    modified = deepcopy(original)
    modified["quality"].append(
        {
            "day": "2026-08-19",
            "code": "fixture_warning",
            "status": "warning",
            "blocks_metrics": False,
            "metric_scope": "payments",
            "detail": "fixture",
        }
    )
    assert store.save_fx_enrichment(DAY, original, modified)
    deliver_report(ready, DAY, send=True, client=client())
    assert store.snapshot(DAY)["fx"]["status"] == "complete"
    assert store.snapshot(DAY)["status"] == "degraded"


def test_concurrent_snapshot_is_not_overwritten(ready):
    store = Store(ready.db_path)
    newer = store.snapshot(DAY)
    newer["concurrent_marker"] = True
    base_reader = fx.fetch_rate
    replaced = False

    def reader(day, code):
        nonlocal replaced
        if not replaced:
            run = store.start_run(DAY, "report")
            store.complete_run(run, newer, degraded=True)
            replaced = True
        return base_reader(day, code)

    deliver_report(ready, DAY, send=True, client=client(), fx_fetcher=reader)
    assert store.snapshot(DAY) == newer


def test_cli_skip_flag_is_available(ready):
    from test_cli import invoke

    result = invoke(
        ready.project_dir, "telegram", "--date", DAY.isoformat(), "--skip-fx-update"
    )
    assert result.returncode == 0, result.stderr
    assert '"dry_run": true' in result.stdout


def test_complete_rate_cache_needs_no_http_even_for_old_offline_snapshot(ready):
    store = Store(ready.db_path)
    for day in store.snapshot(DAY)["fx"]["required_days"]:
        RateCache(ready.db_path).save(fx.fetch_rate(date.fromisoformat(day), "CNY"))
    reader = Mock(side_effect=AssertionError("all rates are cached"))
    deliver_report(ready, DAY, send=True, client=client(), fx_fetcher=reader)
    reader.assert_not_called()
    assert store.snapshot(DAY)["fx"]["status"] == "complete"


def test_replay_attempts_fx_once_then_retries_on_resumed_delivery(
    settings, fixture_source
):
    settings = replace(
        settings,
        replay_start=DAY,
        telegram_token="fixture-token",
        telegram_chat_id="123",
    )
    unavailable = Mock(side_effect=RateUnavailable("fixture outage"))
    sender = client()
    sender.send.return_value = {"status": "failed", "error_type": "ConnectTimeout"}
    first = replay(
        settings,
        send=True,
        source=fixture_source,
        fx_fetcher=unavailable,
        client=sender,
    )
    assert first["status"] == "delivery_pending"
    assert unavailable.call_count == 14
    before = Store(settings.db_path).summary()
    reader = Mock(wraps=fx.fetch_rate)
    result = replay(settings, send=True, fx_fetcher=reader, client=client())
    assert result["resumed_delivery"]
    assert result["processing_status"] == "succeeded"
    assert reader.call_count == 14
    after = Store(settings.db_path).summary()
    assert after["next_report_date"] == before["next_report_date"]
    assert after["runs_by_status"] == before["runs_by_status"]
    assert after["pending_replay_delivery"] is None
