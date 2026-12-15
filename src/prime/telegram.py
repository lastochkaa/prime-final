"""Explicit Telegram delivery; an ambiguous outcome is never retried blindly."""

import hashlib
import io
import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

import requests

from prime.config import ConfigurationError, Settings
from prime.factors import write_waterfall
from prime.reports import LABELS, display_metric
from prime.storage import Store, utc_now

logger = logging.getLogger(__name__)

METRIC_LABELS = {
    "revenue_kopecks": "Выручка, ₽",
    "payment_attempts": "Попытки оплаты",
    "successful_payments": "Успешные оплаты",
    "average_payment_rub": "Средний платёж, ₽",
    "failed_attempt_share": "Неуспешные попытки, %",
    "active_subscriptions": "Активные подписки",
    "new_subscriptions": "Новые подписки",
    "cancelled_subscriptions": "Отмены",
}

ALERT_LABELS = {
    "mass_cancellations": ("Массовые отмены", "Проверьте ведущий канал привлечения."),
    "payment_failure": ("Рост доли неуспешных оплат", "Проверьте платёжные системы."),
    "revenue_drop": ("Падение выручки", "Проверьте число оплат и средний платёж."),
    "payment_quality": ("Качество данных платежей", "Проверьте выгрузки источников."),
    "subscription_quality": (
        "Качество данных подписок",
        "Проверьте события жизненного цикла подписок.",
    ),
}
STATE_LABELS = {
    "opened": "новый инцидент",
    "ongoing": "продолжается",
    "resolved": "завершён",
    "blocked_quality": "оценка заблокирована качеством данных",
    "insufficient_history": "недостаточно истории",
}


def alert_lines(alerts: dict) -> list[str]:
    lines = []
    for rule, finding in alerts.items():
        state = finding["state"]
        if state == "normal":
            continue
        label, action = ALERT_LABELS[rule]
        lines.append(f"{label}: {STATE_LABELS.get(state, state)}.")
        if "value" in finding:

            def value(number, rule=rule):
                if rule == "payment_failure":
                    return f"{Decimal(str(number)) / 100:.2f}%"
                if rule == "revenue_drop":
                    return f"{Decimal(str(number)) / 100:.2f} ₽"
                return str(number)

            lines.append(
                f"Факт: {value(finding['value'])}; "
                f"база: {value(finding['baseline'])}; "
                f"порог: {value(finding['threshold'])}."
            )
        if "leading_channel" in finding:
            channel = str(finding["leading_channel"]).replace("\n", " ")[:120]
            lines.append(
                f"Ведущий канал: {channel} ({finding['channel_cancellations']} отмен)."
            )
        if finding.get("findings"):
            lines.append("Проверки: " + ", ".join(finding["findings"]))
        if state != "resolved":
            lines.append(action)
    return lines or ["Новых или продолжающихся инцидентов нет."]


class TelegramClient:
    def __init__(self, token: str, chat_id: str, session=None):
        self._url = f"https://api.telegram.org/bot{token}"
        self._chat_id = chat_id
        self._session = session or requests.Session()

    def send(self, text: str, photo: bytes | None = None) -> dict:
        """Return safe structured results, never raw URLs or API error bodies."""
        limit = 1024 if photo is not None else 4096
        if len(text.encode("utf-16-le")) // 2 > limit:
            return {"status": "failed", "error_type": "MessageTooLong"}
        method = "sendPhoto" if photo is not None else "sendMessage"
        data = {"chat_id": self._chat_id}
        if photo is None:
            data.update(text=text, disable_web_page_preview="true")
            files = None
        else:
            data["caption"] = text
            files = {"photo": ("waterfall.png", io.BytesIO(photo), "image/png")}
        try:
            response = self._session.post(
                f"{self._url}/{method}",
                data=data,
                files=files,
                timeout=(10, 30),
                allow_redirects=False,
            )
        except requests.ConnectTimeout:
            return {"status": "failed", "error_type": "ConnectTimeout"}
        except requests.RequestException:
            return {"status": "unknown", "error_type": "NetworkError"}
        try:
            body = response.json()
        except ValueError:
            return {"status": "unknown", "error_type": "InvalidResponse"}
        if not isinstance(body, dict):
            return {"status": "unknown", "error_type": "InvalidResponse"}
        if response.status_code == 200 and body.get("ok") is True:
            result = body.get("result")
            message_id = result.get("message_id") if isinstance(result, dict) else None
            if type(message_id) is int and message_id > 0:
                return {"status": "sent", "message_id": message_id}
            return {"status": "unknown", "error_type": "InvalidResponse"}
        if body.get("ok") is False and response.status_code == 429:
            parameters = body.get("parameters")
            delay = (
                parameters.get("retry_after") if isinstance(parameters, dict) else None
            )
            if isinstance(delay, int) and 0 < delay <= 86400:
                return {
                    "status": "failed",
                    "error_type": "RateLimited",
                    "retry_at": (
                        datetime.now(UTC) + timedelta(seconds=delay)
                    ).isoformat(),
                }
        if body.get("ok") is False and response.status_code in {400, 401, 403, 404}:
            return {"status": "failed", "error_type": f"HTTP{response.status_code}"}
        return {"status": "unknown", "error_type": "UnconfirmedResponse"}


def delivery_plan(payload: dict, namespace: str) -> list[dict]:
    prefix = "[ТЕСТ] " if namespace == "test" else ""
    lines = [
        f"{prefix}PRIME · отчёт {payload['report_date']} · UTC",
        f"День: {payload['periods']['day']['start_inclusive'][:10]}",
        f"Статус расчёта: {payload['status']}",
        "Значения: день / 7 дней / предыдущие 7 дней",
    ]
    for metric in LABELS:
        values = [
            display_metric(metric, payload["periods"][period]["metrics"][metric])
            for period in ("day", "week", "previous_week")
        ]
        lines.append(f"{METRIC_LABELS[metric]}: {' / '.join(values)}")
    factors = payload["factors"]
    if factors["available"]:
        delta = display_metric("revenue_kopecks", factors["delta_kopecks"])
        lines.append(f"Изменение недельной выручки: {delta} ₽")
        lines.append(
            "Эффект числа оплат: "
            + display_metric("revenue_kopecks", factors["count_effect_kopecks"])
            + " ₽; среднего платежа: "
            + display_metric("revenue_kopecks", factors["average_effect_kopecks"])
            + " ₽."
        )
    lines.extend(["Активные подписки — остаток на конец периода.", "N/A ≠ 0."])
    if payload.get("fx"):
        amounts = [
            payload["periods"][period]["fx"]["amount"]
            for period in ("day", "week", "previous_week")
        ]
        lines.append(
            f"Эквивалент {payload['fx']['currency']}: "
            + " / ".join(
                str(value) if value is not None else "N/A" for value in amounts
            )
        )
    lines.extend(["", "Мониторинг дня:", *alert_lines(payload.get("alerts", {}))])
    lines.append("FX — аналитический эквивалент, не фактор выручки.")
    text = "\n".join(lines)
    if len(text.encode("utf-16-le")) // 2 > 4096:
        raise ValueError("Telegram summary exceeds message limit")
    items = [{"key": f"report:{payload['report_date']}", "text": text, "photo": False}]
    if payload["factors"]["available"]:
        items.append(
            {
                "key": f"chart:{payload['report_date']}",
                "text": f"{prefix}PRIME · факторы выручки · {payload['report_date']}",
                "photo": True,
            }
        )
    for rule, finding in payload.get("alerts", {}).items():
        if finding["state"] == "opened":
            detail = "\n".join(alert_lines({rule: finding}))
            event_day = payload["periods"]["day"]["start_inclusive"][:10]
            items.append(
                {
                    "key": f"alert:{finding['notification_key']}",
                    "text": (
                        f"{prefix}PRIME · новый инцидент\n"
                        f"Дата события: {event_day} · UTC\n{detail}"
                    ),
                    "photo": False,
                }
            )
    return items


def deliver_report(
    settings: Settings,
    report_date: date,
    *,
    send: bool = False,
    namespace: str = "test",
    client=None,
) -> dict:
    """Deliver an existing snapshot, without recalculation or replay advancement."""
    if namespace not in {"test", "production"}:
        raise ValueError("Unsupported delivery namespace")
    store = Store(settings.db_path)
    if not settings.db_path.exists():
        raise ValueError("Generate the report first")
    store.initialize(settings.replay_start)
    payload = store.snapshot(report_date)
    if payload is None:
        raise ValueError("Generate the report first")
    plan = delivery_plan(payload, namespace)
    if not send:
        return {"dry_run": True, "namespace": namespace, "messages": plan}
    if not settings.telegram_token or not settings.telegram_chat_id:
        raise ConfigurationError("Telegram token and chat ID must be configured")
    client = client or TelegramClient(
        settings.telegram_token, settings.telegram_chat_id
    )
    # A token/recipient change must not reuse another destination's delivery state.
    destination = hashlib.sha256(
        f"{settings.telegram_token}\0{settings.telegram_chat_id}".encode()
    ).hexdigest()
    results = []
    for item in plan:
        key = f"{namespace}:{destination}:{item['key']}"
        photo = None
        if item["photo"]:
            settings.data_dir.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=settings.data_dir) as directory:
                path = Path(directory) / "waterfall.png"
                write_waterfall(payload["factors"], path)
                photo = path.read_bytes()
        digest = hashlib.sha256(item["text"].encode() + (photo or b"")).hexdigest()
        with store.connect() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT status, retry_at FROM telegram_deliveries "
                "WHERE delivery_key = ?",
                (key,),
            ).fetchone()
            if row and (
                row["status"] != "failed"
                or (row["retry_at"] and row["retry_at"] > utc_now())
            ):
                results.append(
                    {"key": item["key"], "status": row["status"], "skipped": True}
                )
                if row["status"] == "sent":
                    continue
                break
            connection.execute(
                """
                INSERT INTO telegram_deliveries
                    (delivery_key, status, content_hash, updated_at)
                VALUES (?, 'sending', ?, ?)
                ON CONFLICT(delivery_key) DO UPDATE SET
                    status = 'sending', content_hash = excluded.content_hash,
                    updated_at = excluded.updated_at, retry_at = NULL,
                    error_type = NULL
                """,
                (key, digest, utc_now()),
            )
        # No SQLite transaction is held during the external request.
        try:
            result = client.send(item["text"], photo)
        except Exception:
            result = {"status": "unknown", "error_type": "UnexpectedTransportError"}
        with store.connect() as connection, connection:
            connection.execute(
                """
                UPDATE telegram_deliveries
                SET status = ?, message_id = ?, error_type = ?, retry_at = ?,
                    updated_at = ?
                WHERE delivery_key = ? AND status = 'sending'
                """,
                (
                    result["status"],
                    result.get("message_id"),
                    result.get("error_type"),
                    result.get("retry_at"),
                    utc_now(),
                    key,
                ),
            )
        results.append({"key": item["key"], **result})
        logger.info(
            "Telegram delivery namespace=%s item=%s status=%s",
            namespace,
            item["key"],
            result["status"],
        )
        if result["status"] != "sent":
            break
    return {"dry_run": False, "namespace": namespace, "messages": results}
