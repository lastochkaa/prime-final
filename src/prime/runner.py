"""Sequential historical processing, independent calculation and delivery state."""

from datetime import date, timedelta

from prime.config import ConfigurationError, Settings
from prime.locking import calculation_lock
from prime.periods import report_periods
from prime.pipeline import _generate_report
from prime.reports import export_report
from prime.storage import Store
from prime.telegram import deliver_report


def _store(settings: Settings) -> Store:
    store = Store(settings.db_path)
    store.initialize(settings.replay_start)
    store.recover_interrupted_runs()
    return store


def _export(settings: Settings, payload: dict) -> None:
    export_report(
        payload,
        settings.project_dir / "reports" / "generated" / f"{payload['report_date']}.md",
    )


def _export_path(settings: Settings, day: date):
    return settings.project_dir / "reports" / "generated" / f"{day}.md"


def replay(
    settings: Settings,
    *,
    offline: bool = False,
    send: bool = False,
    namespace: str = "test",
    source=None,
    fx_fetcher=None,
    client=None,
) -> dict:
    if offline and send:
        raise ValueError("Offline replay cannot send messages")
    if namespace not in {"test", "production"}:
        raise ValueError("Unsupported delivery namespace")
    if send and not (settings.telegram_token and settings.telegram_chat_id):
        raise ConfigurationError("Telegram token and chat ID must be configured")
    with calculation_lock(settings.db_path):
        store = _store(settings)
        pending = store.pending_replay_delivery()
        if pending:
            if not send or namespace != pending["namespace"]:
                return {
                    "status": "delivery_pending",
                    "pending": pending,
                    "next_report_date": store.next_report_date().isoformat(),
                }
            day = date.fromisoformat(pending["report_date"])
            payload = store.snapshot(day)
            _export(settings, payload)
            resumed = True
        else:
            day = store.next_report_date()
            if day > settings.history_end + timedelta(days=1):
                return {
                    "status": "history_complete",
                    "next_report_date": day.isoformat(),
                }
            payload = _generate_report(
                settings,
                day,
                offline=offline,
                source=source,
                fx_fetcher=fx_fetcher,
                mode="replay",
                delivery_namespace=namespace if send else None,
                export_path=_export_path(settings, day),
            )
            resumed = False
        result = {
            "status": "processed",
            "report_date": day.isoformat(),
            "processing_status": payload["status"],
            "next_report_date": store.next_report_date().isoformat(),
            "resumed_delivery": resumed,
        }
        if send:
            delivery = deliver_report(
                settings,
                day,
                send=True,
                namespace=namespace,
                client=client,
                fx_fetcher=fx_fetcher,
                update_fx=resumed,
            )
            result["delivery"] = delivery
            result["processing_status"] = store.snapshot(day)["status"]
            if all(item["status"] == "sent" for item in delivery["messages"]):
                store.complete_replay_delivery(day)
            else:
                result["status"] = "delivery_pending"
        return result


def backfill(
    settings: Settings,
    start: date,
    end: date,
    *,
    offline: bool = False,
    refresh: bool = False,
    source=None,
    fx_fetcher=None,
) -> dict:
    if start > end:
        raise ValueError("Backfill start must not follow end")
    if offline and refresh:
        raise ValueError("Offline and refresh cannot be combined")
    for boundary in (start, end):
        report_periods(boundary, settings.history_start, settings.history_end)
    with calculation_lock(settings.db_path):
        store = _store(settings)
        # Do not replace a snapshot which still has an outstanding delivery intent.
        pending = store.pending_replay_delivery()
        if pending and start <= date.fromisoformat(pending["report_date"]) <= end:
            raise ValueError(
                "Finish pending replay delivery before replacing its snapshot"
            )
        completed = []
        day = start
        while day <= end:
            payload = _generate_report(
                settings,
                day,
                mode="backfill",
                offline=offline,
                refresh=refresh,
                source=source,
                fx_fetcher=fx_fetcher,
                export_path=_export_path(settings, day),
            )
            completed.append(
                {"report_date": day.isoformat(), "status": payload["status"]}
            )
            day += timedelta(days=1)
        return {
            "status": "completed",
            "reports": completed,
            "next_report_date": store.next_report_date().isoformat(),
            "telegram_sent": False,
        }
