"""Local configuration, source-backed historical reports and period inspection."""

import argparse
import json
import logging
import sys
from datetime import date, timedelta
from pathlib import Path

from prime.config import ConfigurationError, load_settings
from prime.history import audit_alerts, prepare_history
from prime.locking import ConcurrentRun
from prime.logging_setup import configure_logging
from prime.periods import report_periods
from prime.pipeline import CacheMiss, generate_report
from prime.reports import export_report
from prime.runner import backfill, replay
from prime.storage import Store
from prime.telegram import DeliveryResolutionError, deliver_report, resolve_delivery

logger = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> int:
    # Windows pipes may default to cp1251, which cannot encode ₽ and other labels.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        prog="prime",
        description="Historical PRIME monitoring",
    )
    parser.add_argument(
        "--project-dir",
        type=Path,
        default=Path.cwd(),
        help="Project directory containing .env; defaults to the current directory",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "check",
        help="Validate local settings and initialize storage; no network requests",
    )
    periods = commands.add_parser("periods", help="Show historical UTC report windows")
    periods.add_argument("--date", type=date.fromisoformat, required=True)
    commands.add_parser("status", help="Read local run history and replay position")
    report = commands.add_parser(
        "report", help="Build a historical metrics report; no Telegram delivery"
    )
    report.add_argument("--date", type=date.fromisoformat, required=True)
    mode = report.add_mutually_exclusive_group()
    mode.add_argument(
        "--offline", action="store_true", help="Require a complete local source cache"
    )
    mode.add_argument(
        "--refresh",
        action="store_true",
        help="Reload the report context from PostgreSQL",
    )
    report.add_argument(
        "--output",
        type=Path,
        help="Markdown path; relative to --project-dir",
    )
    prepare = commands.add_parser(
        "prepare",
        help="Cache historical source aggregates; no FX or report delivery",
    )
    prepare.add_argument(
        "--start",
        type=date.fromisoformat,
        required=True,
        help="First event date, inclusive",
    )
    prepare.add_argument(
        "--end",
        type=date.fromisoformat,
        required=True,
        help="Last event date, inclusive",
    )
    prepare.add_argument(
        "--chunk-days",
        type=int,
        default=28,
        help="Maximum calendar days per preparation interval",
    )
    audit = commands.add_parser("audit-alerts", help="Evaluate rules on cached history")
    audit.add_argument("--start", type=date.fromisoformat, required=True)
    audit.add_argument("--end", type=date.fromisoformat, required=True)
    telegram = commands.add_parser(
        "telegram", help="Preview or explicitly deliver a saved report"
    )
    telegram.add_argument("--date", type=date.fromisoformat, required=True)
    telegram.add_argument(
        "--send", action="store_true", help="Actually send to Telegram"
    )
    telegram.add_argument("--namespace", choices=("test", "production"), default="test")
    telegram.add_argument(
        "--skip-fx-update",
        action="store_true",
        help="Send the saved FX values without contacting CBR",
    )
    resolve = commands.add_parser(
        "telegram-resolve", help="Resolve one ambiguous message after checking the chat"
    )
    resolve.add_argument(
        "--key", required=True, help="Exact key, e.g. chart:2026-05-01"
    )
    resolve.add_argument("--action", choices=("retry", "mark-sent"), required=True)
    resolve.add_argument("--namespace", choices=("test", "production"), default="test")
    resolve.add_argument(
        "--apply", action="store_true", help="Actually update the ledger"
    )
    resolve.add_argument("--chat-checked", action="store_true")
    resolve.add_argument("--message-id", type=int)
    replay_parser = commands.add_parser(
        "replay", help="Process the next historical day"
    )
    replay_parser.add_argument("--offline", action="store_true")
    replay_parser.add_argument("--send", action="store_true")
    replay_parser.add_argument(
        "--namespace", choices=("test", "production"), default="test"
    )
    backfill_parser = commands.add_parser(
        "backfill", help="Recalculate report dates inclusively; never send Telegram"
    )
    backfill_parser.add_argument("--start", type=date.fromisoformat, required=True)
    backfill_parser.add_argument("--end", type=date.fromisoformat, required=True)
    backfill_mode = backfill_parser.add_mutually_exclusive_group()
    backfill_mode.add_argument("--offline", action="store_true")
    backfill_mode.add_argument("--refresh", action="store_true")
    args = parser.parse_args(argv)

    try:
        settings = load_settings(args.project_dir)
        log_path = configure_logging(settings)
        logger.info("Command started command=%s", args.command)

        if args.command == "report":
            payload = generate_report(
                settings,
                args.date,
                offline=args.offline,
                refresh=args.refresh,
            )
            path = (
                settings.project_dir / args.output
                if args.output is not None
                else settings.project_dir / "reports" / "generated" / f"{args.date}.md"
            )
            markdown = export_report(payload, path)
            logger.info("Report exported report_date=%s path=%s", args.date, path)
            sys.stdout.write(markdown)
            sys.stderr.write(f"Saved report: {path}\n")
            return 0
        elif args.command == "telegram":
            result = deliver_report(
                settings,
                args.date,
                send=args.send,
                namespace=args.namespace,
                update_fx=not args.skip_fx_update,
            )
            sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
            return int(
                not result["dry_run"]
                and any(item["status"] != "sent" for item in result["messages"])
            )
        elif args.command == "telegram-resolve":
            result = resolve_delivery(
                settings,
                args.key,
                action=args.action,
                namespace=args.namespace,
                apply=args.apply,
                chat_checked=args.chat_checked,
                message_id=args.message_id,
            )
        elif args.command == "replay":
            result = replay(
                settings, offline=args.offline, send=args.send, namespace=args.namespace
            )
            sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
            return int(result["status"] == "delivery_pending")
        elif args.command == "backfill":
            result = backfill(
                settings,
                args.start,
                args.end,
                offline=args.offline,
                refresh=args.refresh,
            )
        elif args.command == "periods":
            result = report_periods(
                args.date,
                settings.history_start,
                settings.history_end,
            ).to_dict()
            logger.info("Periods calculated report_date=%s", args.date)
        elif args.command == "check":
            store = Store(settings.db_path)
            store.initialize(settings.replay_start)
            result = {
                "local_check": "ok",
                "network_checked": False,
                "settings": settings.public_summary(),
                "log_file": str(log_path),
                "storage": store.summary(),
            }
            logger.info("Local configuration and storage checked")
        elif args.command == "prepare":
            result = prepare_history(
                settings,
                args.start,
                args.end,
                chunk_days=args.chunk_days,
            )
        elif args.command == "audit-alerts":
            result = audit_alerts(settings, args.start, args.end)
        else:
            store = Store(settings.db_path)
            if not settings.db_path.exists():
                result = {"storage_initialized": False, "hint": "Run prime check first"}
            else:
                store.initialize(settings.replay_start)
                result = {"storage_initialized": True, **store.summary()}
                next_day = store.next_report_date()
                result["history_complete"] = (
                    next_day > settings.history_end + timedelta(days=1)
                )
            logger.info("Local status read")

        sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        return 0
    except ConfigurationError as exc:
        sys.stderr.write(f"Configuration error: {exc}\n")
        return 2
    except DeliveryResolutionError as exc:
        sys.stderr.write(f"Delivery resolution error: {exc}\n")
        return 2
    except ConcurrentRun:
        sys.stderr.write("Another calculation or delivery is running; try later.\n")
        return 1
    except CacheMiss as exc:
        sys.stderr.write(
            "Offline cache is incomplete. "
            f"{exc}. Load the required history with prime prepare or prime report.\n"
        )
        return 1
    except ValueError:
        logger.exception("Invalid date, period, or local data")
        sys.stderr.write("Invalid date, period, or local data. See logs/prime.log.\n")
        return 2
    except Exception as exc:
        logger.exception("Command failed error_type=%s", type(exc).__name__)
        sys.stderr.write(f"Command failed: {type(exc).__name__}. Check local logs.\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
