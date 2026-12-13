"""Local configuration, source-backed payment reports and historical periods."""

import argparse
import json
import logging
import sys
from datetime import date, timedelta
from pathlib import Path

from prime.config import ConfigurationError, load_settings
from prime.logging_setup import configure_logging
from prime.periods import report_periods
from prime.pipeline import CacheMiss, generate_report
from prime.reports import write_report
from prime.storage import Store

logger = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> int:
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
        "report", help="Build and save a payment report; no Telegram delivery"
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
            write_report(path, payload["markdown"])
            logger.info("Report exported report_date=%s path=%s", args.date, path)
            sys.stdout.write(payload["markdown"])
            sys.stderr.write(f"Saved report: {path}\n")
            return 0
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
        else:
            store = Store(settings.db_path)
            if not settings.db_path.exists():
                result = {"storage_initialized": False, "hint": "Run prime check first"}
            else:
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
    except CacheMiss:
        sys.stderr.write(
            "Offline cache is incomplete. Load this date without --offline first. "
            "No zero-filled report was published.\n"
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
