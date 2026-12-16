from dataclasses import replace
from datetime import date
from unittest.mock import Mock

import pytest
import requests

from prime.config import ConfigurationError
from prime.pipeline import generate_report
from prime.storage import Store
from prime.telegram import TelegramClient, deliver_report, delivery_plan

DAY = date(2026, 6, 10)


@pytest.fixture
def ready(settings, fixture_source):
    settings = replace(settings, telegram_token="secret", telegram_chat_id="123")
    generate_report(settings, DAY, source=fixture_source)
    return settings


def transport(status=200, body=None, error=None):
    session = Mock()
    if error:
        session.post.side_effect = error
    else:
        session.post.return_value.status_code = status
        session.post.return_value.json.return_value = body
    return TelegramClient("secret", "123", session), session


def test_success_does_not_follow_redirects_and_has_timeouts():
    client, session = transport(body={"ok": True, "result": {"message_id": 7}})
    assert client.send("hello") == {"status": "sent", "message_id": 7}
    assert session.post.call_args.kwargs["allow_redirects"] is False
    assert session.post.call_args.kwargs["timeout"] == (10, 30)


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (requests.ConnectTimeout("secret"), "failed"),
        (requests.ReadTimeout("secret"), "unknown"),
        (requests.ConnectionError("secret"), "unknown"),
    ],
)
def test_transport_errors_are_safe(error, status):
    client, session = transport(error=error)
    result = client.send("hello")
    assert result["status"] == status
    assert "secret" not in str(result)
    assert session.post.call_count == 1


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (requests.ReadTimeout("secret"), "ReadTimeout"),
        (requests.ConnectionError("secret"), "ConnectionError"),
        (requests.exceptions.SSLError("secret"), "SSLError"),
        (requests.exceptions.ProxyError("secret"), "ProxyError"),
        (requests.Timeout("secret"), "Timeout"),
        (requests.RequestException("secret"), "RequestException"),
    ],
)
def test_network_failure_type_is_specific_but_message_is_not_exposed(
    error, kind, caplog
):
    client, _ = transport(error=error)
    assert client.send("hello") == {"status": "unknown", "error_type": kind}
    assert "secret" not in caplog.text
    assert kind in caplog.text


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_definitive_rejection(status):
    client, _ = transport(status, {"ok": False, "description": "secret"})
    assert client.send("hello") == {"status": "failed", "error_type": f"HTTP{status}"}


@pytest.mark.parametrize(
    ("status", "body"),
    [(502, {}), (200, []), (200, {"ok": True}), (302, {}), (500, {"ok": False})],
)
def test_ambiguous_responses_are_not_retryable(status, body):
    client, _ = transport(status, body)
    assert client.send("hello")["status"] == "unknown"


def test_invalid_json_and_rate_limit():
    client, session = transport()
    session.post.return_value.json.side_effect = ValueError("secret")
    assert client.send("hello")["status"] == "unknown"
    client, _ = transport(429, {"ok": False, "parameters": {"retry_after": 15}})
    assert client.send("hello")["retry_at"]


def test_photo_transport():
    client, session = transport(body={"ok": True, "result": {"message_id": 8}})
    assert client.send("chart", b"png")["status"] == "sent"
    assert session.post.call_args.args[0].endswith("/sendPhoto")
    assert session.post.call_args.kwargs["files"]["photo"][1].getvalue() == b"png"


def test_preview_does_not_send_or_claim_deliveries(ready):
    client = Mock()
    result = deliver_report(ready, DAY, client=client)
    assert result["dry_run"]
    assert "[ТЕСТ]" in result["messages"][0]["text"]
    client.send.assert_not_called()
    with Store(ready.db_path).connect() as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM telegram_deliveries").fetchone()[0]
            == 0
        )


def test_success_is_deduplicated_and_namespace_isolated(ready):
    client = Mock()
    client.send.return_value = {"status": "sent", "message_id": 1}
    before = Store(ready.db_path).summary()
    result = deliver_report(ready, DAY, send=True, client=client)
    count = len(result["messages"])
    assert count >= 2
    assert client.send.call_count == count
    deliver_report(ready, DAY, send=True, client=client)
    assert client.send.call_count == count
    deliver_report(ready, DAY, send=True, namespace="production", client=client)
    assert client.send.call_count == 2 * count
    assert Store(ready.db_path).summary() == before


@pytest.mark.parametrize("status", ["unknown", "sending"])
def test_uncertain_or_crashed_attempt_is_not_resent(ready, status):
    client = Mock()
    client.send.return_value = {"status": "unknown", "error_type": "NetworkError"}
    deliver_report(ready, DAY, send=True, client=client)
    with Store(ready.db_path).connect() as connection, connection:
        connection.execute("UPDATE telegram_deliveries SET status = ?", (status,))
    result = deliver_report(ready, DAY, send=True, client=client)
    assert client.send.call_count == 1
    assert result["messages"][0]["skipped"]


def test_definite_failure_can_retry_but_rate_limit_must_wait(ready):
    client = Mock()
    client.send.return_value = {
        "status": "failed",
        "error_type": "RateLimited",
        "retry_at": "2999-01-01T00:00:00+00:00",
    }
    deliver_report(ready, DAY, send=True, client=client)
    deliver_report(ready, DAY, send=True, client=client)
    assert client.send.call_count == 1
    with Store(ready.db_path).connect() as connection, connection:
        connection.execute("UPDATE telegram_deliveries SET retry_at = NULL")
    client.send.return_value = {"status": "sent", "message_id": 1}
    deliver_report(ready, DAY, send=True, client=client)
    assert client.send.call_count >= 3


def test_opened_incident_has_stable_key_and_ongoing_has_no_notification(ready):
    payload = Store(ready.db_path).snapshot(DAY)
    payload["alerts"] = {
        "revenue_drop": {
            "state": "opened",
            "notification_key": "revenue_drop:2026-06-09",
        }
    }
    plan = delivery_plan(payload, "test")
    assert plan[-1]["key"] == "alert:revenue_drop:2026-06-09"
    payload["alerts"]["revenue_drop"]["state"] = "ongoing"
    assert not any(
        item["key"].startswith("alert:") for item in delivery_plan(payload, "test")
    )


def test_missing_settings_only_block_actual_sending(ready):
    settings = replace(ready, telegram_token="")
    assert deliver_report(settings, DAY)["dry_run"]
    with pytest.raises(ConfigurationError):
        deliver_report(settings, DAY, send=True)


def test_concurrent_sender_cannot_claim_inflight_message(ready):
    competing = Mock()
    competing.send.return_value = {"status": "sent", "message_id": 2}

    def send_while_claimed(*args):
        result = deliver_report(ready, DAY, send=True, client=competing)
        assert result["messages"][0]["status"] == "sending"
        competing.send.assert_not_called()
        return {"status": "unknown", "error_type": "NetworkError"}

    client = Mock()
    client.send.side_effect = send_while_claimed
    deliver_report(ready, DAY, send=True, client=client)
    assert client.send.call_count == 1


def test_actual_send_requires_explicit_flag_in_cli(ready):
    from test_cli import invoke

    result = invoke(ready.project_dir, "telegram", "--date", DAY.isoformat())
    assert result.returncode == 0, result.stderr
    assert '"dry_run": true' in result.stdout


def test_summary_includes_changes_fx_and_missing_values(ready):
    payload = Store(ready.db_path).snapshot(DAY)
    text = delivery_plan(payload, "test")[0]["text"]
    assert "Изменение недельной выручки:" in text
    assert "Эквивалент CNY:" in text
    assert len(text.encode("utf-16-le")) // 2 <= 4096


def test_preview_is_utf8_even_with_legacy_windows_pipe_encoding(ready):
    from test_cli import invoke

    result = invoke(
        ready.project_dir, "telegram", "--date", DAY.isoformat(), encoding="cp1251"
    )
    assert result.returncode == 0, result.stderr
    assert "Выручка, ₽" in result.stdout


@pytest.mark.parametrize(("photo", "limit"), [(None, 4096), (b"png", 1024)])
def test_transport_rejects_oversized_text_without_network(photo, limit):
    client, session = transport()
    result = client.send("😀" * (limit // 2 + 1), photo)
    assert result == {"status": "failed", "error_type": "MessageTooLong"}
    session.post.assert_not_called()


def test_incident_is_plain_russian_text_with_correct_units(ready):
    payload = Store(ready.db_path).snapshot(DAY)
    payload["alerts"] = {
        "payment_failure": {
            "state": "opened",
            "notification_key": "payment_failure:2026-06-09",
            "value": 500,
            "baseline": 200,
            "threshold": 400,
        }
    }
    text = delivery_plan(payload, "test")[-1]["text"]
    assert "Дата события: 2026-06-09" in text
    assert "Факт: 5.00%; база: 2.00%; порог: 4.00%." in text
    assert "Проверьте платёжные системы." in text
    assert "**" not in text


def test_retry_only_sends_remaining_messages_after_partial_success(ready):
    client = Mock()
    client.send.side_effect = [
        {"status": "sent", "message_id": 1},
        {"status": "failed", "error_type": "ConnectTimeout"},
    ]
    first = deliver_report(ready, DAY, send=True, client=client)
    assert first["messages"][0]["status"] == "sent"
    client.send.side_effect = None
    client.send.return_value = {"status": "sent", "message_id": 2}
    second = deliver_report(ready, DAY, send=True, client=client)
    assert second["messages"][0]["skipped"]
    assert client.send.call_count == 3
