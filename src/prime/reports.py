"""Readable local reports clearly distinguish observed counts and valid metrics."""

import os
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

LABELS = {
    "revenue_kopecks": "Revenue, RUB",
    "payment_attempts": "Payment attempts",
    "successful_payments": "Successful payments",
    "average_payment_rub": "Average successful payment, RUB",
    "failed_attempt_share": "Failed attempts, %",
}


def display_metric(name, value):
    if value is None:
        return "N/A"
    if name == "revenue_kopecks":
        return f"{Decimal(value) / 100:.2f}"
    if name == "failed_attempt_share":
        return f"{Decimal(value) * 100:.2f}"
    return str(value)


def render_report(payload: dict) -> str:
    lines = [
        "# PRIME payment monitoring",
        "",
        f"- Report date: {payload['report_date']}",
        "- Timezone: UTC",
        f"- Data mode: {payload['data_mode']}",
        f"- Processing status: {payload['status']}",
        "- Scope: payment metrics; subscription metrics and business alerts "
        "are not implemented yet.",
        "",
        "## Periods",
        "",
    ]
    for name in ("day", "week", "previous_week"):
        period = payload["periods"][name]
        lines.append(
            f"- {name}: [{period['start_inclusive']}, "
            f"{period['end_exclusive']}); "
            f"usable days: {period['usable_days']}/{period['days']}"
        )
    lines.extend(
        [
            "",
            "## Metrics",
            "",
            "| Metric | Day | Last 7 days | Previous 7 days |",
            "|---|---:|---:|---:|",
        ]
    )
    for name, label in LABELS.items():
        values = [
            display_metric(name, payload["periods"][period]["metrics"][name])
            for period in ("day", "week", "previous_week")
        ]
        lines.append(f"| {label} | " + " | ".join(values) + " |")
    lines.extend(
        [
            "",
            "N/A means the period is incomplete/unreliable or a denominator "
            "is zero. It is not a measured zero.",
            "",
            "## Daily source evidence",
            "",
            "Counts below are observations, NOT validated business metrics.",
            "",
            "| UTC day | Payments | Transactions | Sessions | Support |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for row in payload["daily_evidence"]:
        values = [
            str(row[source]) if row[source] is not None else "not cached"
            for source in (
                "payments",
                "transactions",
                "service_usage",
                "support_tickets",
            )
        ]
        lines.append(f"| {row['day']} | " + " | ".join(values) + " |")
    lines.extend(["", "## Quality findings", ""])
    findings = [item for item in payload["quality"] if item["status"] != "ok"]
    if not findings:
        lines.append(
            "All implemented checks passed; this is not proof of all data quality."
        )
    for item in findings:
        detail = item["detail"].replace("\n", " ")
        lines.append(f"- {item['day']} [{item['status']}] {item['code']}: {detail}")
    lines.extend(
        [
            "",
            "Checks are conservative source-quality heuristics, "
            "not business anomaly notifications.",
            "Baseline: up to four previous same weekdays, excluding this day. "
            "Missing/invalid baseline days are excluded.",
            "Support counts are shown as independent evidence, "
            "not a requirement for positive payment revenue.",
            "External FX rates and Telegram delivery are not part of this stage.",
            "",
        ]
    )
    return "\n".join(lines)


def write_report(path: Path, markdown: str) -> None:
    """Replace an exported file only after its complete UTF-8 content is written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(markdown)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
