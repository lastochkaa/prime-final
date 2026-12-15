import sqlite3
from dataclasses import replace
from datetime import date
from unittest.mock import Mock

import pytest

from prime.locking import ConcurrentRun, calculation_lock
from prime.pipeline import generate_report
from prime.storage import Store, utc_now
from prime.telegram import (
    DeliveryResolutionError,
    deliver_report,
    delivery_lock_path,
    destination_key,
    resolve_delivery,
)

DAY = date(2026, 5, 1)
KEY = "chart:2026-05-01"


@pytest.fixture
def ready(settings):
    settings = replace(settings, telegram_token="fixture-token", telegram_chat_id="123")
    (settings.project_dir / ".env").write_text(
        "TELEGRAM_BOT_TOKEN=fixture-token\nTELEGRAM_CHAT_ID=123\n", encoding="utf-8"
    )
    store = Store(settings.db_path)
    store.initialize(settings.replay_start)
    with store.connect() as connection, connection:
        for key, status, message_id in (
            (KEY, "unknown", None),
            ("report:2026-05-01", "sent", 7),
        ):
            connection.execute(
                "INSERT INTO telegram_deliveries "
                "(delivery_key, status, content_hash, message_id, "
                "error_type, updated_at) "
                "VALUES (?, ?, 'fixture-hash', ?, 'NetworkError', ?)",
                (
                    f"test:{destination_key(settings)}:{key}",
                    status,
                    message_id,
                    utc_now(),
                ),
            )
    return settings


def rows(settings):
    with Store(settings.db_path).connect() as connection:
        return [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM telegram_deliveries ORDER BY delivery_key"
            )
        ]


def events(settings):
    with Store(settings.db_path).connect() as connection:
        return [
            dict(row)
            for row in connection.execute("SELECT * FROM telegram_resolution_events")
        ]


def test_preview_does_not_change_messages_or_audit(ready):
    before = rows(ready)
    result = resolve_delivery(ready, KEY, action="retry")
    assert result["dry_run"]
    assert result["new_status"] == "failed"
    assert result["network_used"] is False
    assert rows(ready) == before
    assert not events(ready)


def test_apply_requires_explicit_chat_check(ready):
    before = rows(ready)
    with pytest.raises(DeliveryResolutionError, match="chat"):
        resolve_delivery(ready, KEY, action="retry", apply=True)
    assert rows(ready) == before


def test_retry_changes_only_selected_message_and_keeps_audit(ready):
    before = rows(ready)
    summary = Store(ready.db_path).summary()
    result = resolve_delivery(ready, KEY, action="retry", apply=True, chat_checked=True)
    assert not result["dry_run"]
    after = rows(ready)
    assert after[0]["status"] == "failed"
    assert after[0]["error_type"] == "ManualRetryApproved"
    assert after[1] == before[1]
    audit = events(ready)
    assert len(audit) == 1
    assert audit[0]["previous_status"] == "unknown"
    assert audit[0]["previous_error_type"] == "NetworkError"
    assert Store(ready.db_path).summary() == summary


@pytest.mark.parametrize("message_id", [None, 42])
def test_manual_confirmation_does_not_invent_api_message_id(ready, message_id):
    resolve_delivery(
        ready,
        KEY,
        action="mark-sent",
        apply=True,
        chat_checked=True,
        message_id=message_id,
    )
    row = rows(ready)[0]
    assert row["status"] == "sent"
    assert row["message_id"] == message_id
    assert row["error_type"] == "ManuallyConfirmed"
    assert events(ready)[0]["action"] == "mark-sent"


def test_abandoned_sending_can_be_resolved_but_active_send_cannot(ready):
    with Store(ready.db_path).connect() as connection, connection:
        connection.execute(
            "UPDATE telegram_deliveries SET status = 'sending' WHERE status = 'unknown'"
        )
    with calculation_lock(delivery_lock_path(ready)):
        with pytest.raises(ConcurrentRun):
            resolve_delivery(ready, KEY, action="retry", apply=True, chat_checked=True)
    resolve_delivery(ready, KEY, action="retry", apply=True, chat_checked=True)
    assert rows(ready)[0]["status"] == "failed"


@pytest.mark.parametrize("namespace", ["production", "invalid"])
def test_wrong_namespace_never_changes_other_delivery(ready, namespace):
    before = rows(ready)
    with pytest.raises(DeliveryResolutionError):
        resolve_delivery(
            ready,
            KEY,
            namespace=namespace,
            action="retry",
            apply=True,
            chat_checked=True,
        )
    assert rows(ready) == before


def test_wrong_recipient_is_not_found(ready):
    with pytest.raises(DeliveryResolutionError, match="not found"):
        resolve_delivery(replace(ready, telegram_chat_id="456"), KEY, action="retry")


@pytest.mark.parametrize(
    "key", ["report:2026-05-01", "chart:2026-05-02", "unsafe", "chart:2026-99-99"]
)
def test_sent_missing_and_invalid_keys_are_rejected(ready, key):
    with pytest.raises(DeliveryResolutionError):
        resolve_delivery(ready, key, action="retry", apply=True, chat_checked=True)
    assert not events(ready)


@pytest.mark.parametrize(
    ("action", "message_id"), [("retry", 12), ("mark-sent", -1), ("invalid", None)]
)
def test_invalid_resolution_arguments_do_not_modify_ledger(ready, action, message_id):
    with pytest.raises(DeliveryResolutionError):
        resolve_delivery(ready, KEY, action=action, message_id=message_id)
    assert not events(ready)


def test_audit_and_status_are_one_transaction(ready):
    with Store(ready.db_path).connect() as connection:
        connection.executescript("""
            CREATE TRIGGER injected_failure BEFORE UPDATE ON telegram_deliveries
            BEGIN SELECT RAISE(ABORT, 'fixture failure'); END;
        """)
    with pytest.raises(sqlite3.IntegrityError):
        resolve_delivery(ready, KEY, action="retry", apply=True, chat_checked=True)
    assert rows(ready)[0]["status"] == "unknown"
    assert not events(ready)


def test_next_send_retries_only_chart_after_explicit_approval(ready, fixture_source):
    generate_report(ready, DAY, source=fixture_source)
    resolve_delivery(ready, KEY, action="retry", apply=True, chat_checked=True)
    client = Mock()
    client.send.return_value = {"status": "sent", "message_id": 8}
    result = deliver_report(ready, DAY, send=True, client=client)
    assert result["messages"][0]["skipped"]
    client.send.assert_called_once()
    assert client.send.call_args.args[1].startswith(b"\x89PNG")
    assert rows(ready)[0]["status"] == "sent"
    assert rows(ready)[1]["message_id"] == 7


def test_confirmation_is_skipped_by_later_delivery(ready, fixture_source):
    generate_report(ready, DAY, source=fixture_source)
    resolve_delivery(ready, KEY, action="mark-sent", apply=True, chat_checked=True)
    client = Mock()
    result = deliver_report(ready, DAY, send=True, client=client)
    assert all(item["skipped"] for item in result["messages"])
    client.send.assert_not_called()


def test_cli_preview_and_apply_are_separate(ready):
    from test_cli import invoke

    result = invoke(
        ready.project_dir, "telegram-resolve", "--key", KEY, "--action", "retry"
    )
    assert result.returncode == 0, result.stderr
    assert '"dry_run": true' in result.stdout
    assert not events(ready)
    result = invoke(
        ready.project_dir,
        "telegram-resolve",
        "--key",
        KEY,
        "--action",
        "retry",
        "--apply",
    )
    assert result.returncode == 2
    assert "--chat-checked" in result.stderr
