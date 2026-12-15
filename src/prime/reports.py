"""Readable local reports clearly distinguish observed counts and valid metrics."""

import os
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote

from prime.factors import chart_filename, write_waterfall

LABELS = {
    "revenue_kopecks": "Revenue, RUB",
    "payment_attempts": "Payment attempts",
    "successful_payments": "Successful payments",
    "average_payment_rub": "Average successful payment, RUB",
    "failed_attempt_share": "Failed attempts, %",
    "active_subscriptions": "Active subscriptions at period end",
    "new_subscriptions": "New subscriptions",
    "cancelled_subscriptions": "Cancelled subscriptions",
}


def display_metric(name, value):
    if value is None:
        return "N/A"
    if name == "revenue_kopecks":
        return f"{Decimal(value) / 100:.2f}"
    if name == "failed_attempt_share":
        return f"{Decimal(value) * 100:.2f}"
    return str(value)


def render_report(payload: dict, chart_name: str | None = None) -> str:
    lines = [
        "# PRIME monitoring",
        "",
        f"- Report date: {payload['report_date']}",
        "- Timezone: UTC",
        f"- Data mode: {payload['data_mode']}",
        f"- Processing status: {payload['status']}",
        "- Scope: payments, historical subscriptions, revenue factors and monitoring.",
        "",
        "## Periods",
        "",
    ]
    for name in ("day", "week", "previous_week"):
        period = payload["periods"][name]
        lines.append(
            f"- {name}: [{period['start_inclusive']}, "
            f"{period['end_exclusive']}); "
            f"usable payment days: {period['usable_days']}/{period['days']}; "
            f"subscription days: {period['subscription_quality']['usable_days']}"
            f"/{period['days']}"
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
            "Active subscriptions are a closing stock, NOT summed over days. "
            "Subscriptions include trials and count contracts, not family members.",
            "",
            "## Revenue factors: last 7 days vs previous 7 days",
            "",
        ]
    )
    factors = payload["factors"]
    if factors["available"]:
        lines.extend(
            [
                "| Component | RUB |",
                "|---|---:|",
                "| Previous revenue | "
                + display_metric("revenue_kopecks", factors["previous_revenue_kopecks"])
                + " |",
                "| Successful-payment count effect | "
                + display_metric("revenue_kopecks", factors["count_effect_kopecks"])
                + " |",
                "| Average-payment effect | "
                + display_metric("revenue_kopecks", factors["average_effect_kopecks"])
                + " |",
                "| Total revenue change | "
                + display_metric("revenue_kopecks", factors["delta_kopecks"])
                + " |",
                "| Current revenue | "
                + display_metric("revenue_kopecks", factors["current_revenue_kopecks"])
                + " |",
                "",
                "Chain order: successful-payment count, then average payment. "
                "Exact unrounded totals are used; "
                "rounded effects reconcile to kopecks.",
                factors["interpretation"],
            ]
        )
        if chart_name:
            lines.extend(["", f"![Revenue change waterfall]({quote(chart_name)})"])
    else:
        lines.append("N/A: " + factors["reason"])
    lines.extend(
        [
            "",
            "## Subscriptions by owner's acquisition channel",
            "",
            "| Channel | Active at day end | New, 7d | Cancelled, day | "
            "Cancelled, 7d | Cancelled, previous 7d |",
            "|---|---:|---:|---:|---:|---:|",
        ]
    )
    channel_names = sorted(
        {
            item["channel"]
            for period in payload["periods"].values()
            for item in period["subscription_channels"]
        }
    )

    def channel_value(period_name, channel, field):
        period = payload["periods"][period_name]
        if not period["subscription_quality"]["reliable"]:
            return "N/A"
        row = next(
            (
                item
                for item in period["subscription_channels"]
                if item["channel"] == channel
            ),
            None,
        )
        return str(row[field] if row else 0)

    for channel in channel_names:
        values = [
            channel_value("day", channel, "active_subscriptions"),
            channel_value("week", channel, "new_subscriptions"),
            channel_value("day", channel, "cancelled_subscriptions"),
            channel_value("week", channel, "cancelled_subscriptions"),
            channel_value("previous_week", channel, "cancelled_subscriptions"),
        ]
        label = channel.replace("|", "/").replace("\n", " ")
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
    lines.extend(render_alerts(payload))
    lines.extend(render_fx(payload))
    lines.extend(["", "## Quality findings", ""])
    findings = [item for item in payload["quality"] if item["status"] != "ok"]
    if not findings:
        lines.append(
            "All implemented PRIME source-quality checks passed. "
            "External FX availability is reported separately."
        )
    for item in findings:
        detail = item["detail"].replace("\n", " ")
        lines.append(
            f"- {item['day']} [{item['status']}] "
            f"{item['metric_scope']}/{item['code']}: {detail}"
        )
    lines.extend(
        [
            "",
            "Checks are conservative source-quality heuristics, "
            "not business anomaly notifications.",
            "Baseline: up to four previous same weekdays, excluding this day. "
            "Missing/invalid baseline days are excluded.",
            "Support counts are shown as independent evidence, "
            "not a requirement for positive payment revenue.",
            "FX is an analytical revenue equivalent, not a causal revenue factor. "
            "Telegram delivery is a separate explicit command.",
            "",
        ]
    )
    return "\n".join(lines)


def export_report(payload: dict, path: Path) -> str:
    """Rebuild export-only artifacts; SQLite snapshots remain path independent."""
    chart_name = None
    if payload["factors"]["available"]:
        chart_name = chart_filename(path.stem, payload["factors"])
        write_waterfall(payload["factors"], path.with_name(chart_name))
    markdown = render_report(payload, chart_name=chart_name)
    write_report(path, markdown)
    return markdown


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


def render_alerts(payload: dict) -> list[str]:
    alerts = payload.get("alerts")
    if not alerts:
        return []

    labels = {
        "mass_cancellations": (
            "Unusually many cancellations",
            "Check the leading channel.",
        ),
        "payment_failure": ("High failed-payment share", "Check payment processors."),
        "revenue_drop": (
            "Unusually low revenue",
            "Check payment counts and average payment.",
        ),
        "payment_quality": ("Payment data quality", "Check source exports."),
        "subscription_quality": (
            "Subscription data quality",
            "Check lifecycle events.",
        ),
    }

    def format_value(rule, value):
        if rule == "payment_failure":
            return f"{Decimal(str(value)) / 100:.2f}%"
        if rule == "revenue_drop":
            return f"{Decimal(str(value)) / 100:.2f} RUB"
        return str(value)

    lines = ["", "## Monitoring: event day", ""]
    for rule, finding in alerts.items():
        label, action = labels[rule]
        state = finding["state"]
        if state == "normal":
            continue
        line = f"- **{label}** — `{state}`."
        if state in {"opened", "ongoing", "resolved"}:
            if "value" in finding:
                value = format_value(rule, finding["value"])
                baseline = format_value(rule, finding["baseline"])
                threshold = format_value(rule, finding["threshold"])
                line += (
                    f" Observed: {value}; baseline: {baseline}; threshold: {threshold}."
                )
            if state != "resolved":
                if "leading_channel" in finding:
                    channel = finding["leading_channel"].replace("\n", " ")
                    line += (
                        f" Leading channel: `{channel}` "
                        f"({finding['channel_cancellations']} cancellations)."
                    )
                if finding.get("findings"):
                    line += f" Checks: {', '.join(finding['findings'])}."
                line += f" {action}"
        elif state == "insufficient_history":
            line += f" Usable historical samples: {finding['samples']}/3 minimum."
        lines.append(line)
    if len(lines) == 3:
        lines.append("No incidents on this event day.")
    return lines


def render_fx(payload: dict) -> list[str]:
    """Show FX availability separately from source-data quality."""
    external = payload.get("fx")

    if external is None:
        return []

    def clean(value):
        return str(value).replace("|", "/").replace("\n", " ")

    code = external["currency"]

    lines = [
        "",
        "## Historical CBR exchange rates",
        "",
        f"- Currency: {code}",
        f"- FX status: {external['status']}",
        f"- FX mode: {external['mode']}",
        f"- Available requested days: {external['available_days']}"
        f"/{len(external['required_days'])}",
        "",
        f"| Period | Revenue equivalent, {code} | Missing rate days | Note |",
        "|---|---:|---|---|",
    ]

    for name, label in (
        ("day", "Day"),
        ("week", "Last 7 days"),
        ("previous_week", "Previous 7 days"),
    ):
        conversion = payload["periods"][name]["fx"]
        amount = conversion["amount"]

        lines.append(
            f"| {label} | {amount if amount is not None else 'N/A'} | "
            f"{', '.join(conversion['missing_days']) or '-'} | "
            f"{clean(conversion['reason'])} |"
        )

    lines.extend(
        [
            "",
            "Each day uses its own historical rate. Daily equivalents are "
            "rounded HALF_UP to two decimals and then summed.",
            "An incomplete FX period is not published as a partial total. "
            "Missing FX does not invalidate otherwise reliable RUB metrics.",
            "",
            "| Requested day | Effective rate date | RUB per unit | Note |",
            "|---|---|---:|---|",
        ]
    )

    for day in external["required_days"]:
        rate = external["rates"].get(day)

        if rate is None:
            reason = external["errors"].get(day, "Rate unavailable")
            lines.append(f"| {day} | | | {clean(reason)} |")
        else:
            lines.append(f"| {day} | {rate['rate_date']} | {rate['rub_per_unit']} | |")

    return lines
