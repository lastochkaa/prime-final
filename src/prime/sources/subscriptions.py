"""Subscription stocks reconstructed from opening counts and bounded event flows."""

from datetime import datetime, timedelta

from sqlalchemy import (
    Column,
    Date,
    DateTime,
    MetaData,
    String,
    Table,
    Uuid,
    bindparam,
    case,
    cast,
    func,
    literal,
    or_,
    select,
    union_all,
)

from prime.models import SubscriptionChannelDay, SubscriptionDay
from prime.periods import DateWindow


def subscription_statements(schema: str):
    """No members or tariff-history joins: owner FK joins only one client row."""
    metadata = MetaData()
    subscriptions = Table(
        "subscriptions",
        metadata,
        Column("owner_client_id", Uuid()),
        Column("started_at", DateTime(timezone=True)),
        Column("ended_at", DateTime(timezone=True)),
        schema=schema,
    )
    clients = Table(
        "clients",
        metadata,
        Column("client_id", Uuid()),
        Column("acquisition_channel", String()),
        schema=schema,
    )
    joined = subscriptions.outerjoin(
        clients, subscriptions.c.owner_client_id == clients.c.client_id
    )
    started, ended = subscriptions.c.started_at, subscriptions.c.ended_at
    missing_owner = clients.c.client_id.is_(None)
    channel = case(
        (missing_owner, "unknown_owner"),
        else_=func.coalesce(
            func.nullif(func.trim(clients.c.acquisition_channel), ""),
            "without_channel",
        ),
    )
    start = bindparam("start", type_=DateTime(timezone=True))
    end = bindparam("end", type_=DateTime(timezone=True))

    # State immediately before the boundary: an event exactly on it belongs
    # to the next half-open day. A future cancellation behaves like no cancellation.
    opening = (
        select(
            channel.label("channel"),
            func.count().label("active_start"),
            func.count().filter(missing_owner).label("missing_owners"),
        )
        .select_from(joined)
        .where(started < start, or_(ended.is_(None), ended >= start))
        .group_by(channel)
    )

    def events(timestamp, is_start):
        day = cast(func.timezone("UTC", timestamp), Date)
        count = func.count()
        missing = count.filter(missing_owner)
        zero = literal(0)
        return (
            select(
                day.label("day"),
                channel.label("channel"),
                (count if is_start else zero).label("new_subscriptions"),
                (zero if is_start else count).label("cancelled_subscriptions"),
                (missing if is_start else zero).label("missing_new"),
                (zero if is_start else missing).label("missing_cancelled"),
                count.filter(ended < started).label("invalid_intervals"),
            )
            .select_from(joined)
            .where(timestamp >= start, timestamp < end, started < end)
            .group_by(day, channel)
        )

    flows = union_all(events(started, True), events(ended, False)).subquery()
    columns = (
        "new_subscriptions",
        "cancelled_subscriptions",
        "missing_new",
        "missing_cancelled",
        "invalid_intervals",
    )
    daily = (
        select(
            flows.c.day,
            flows.c.channel,
            *[func.sum(flows.c[name]).label(name) for name in columns],
        )
        .group_by(flows.c.day, flows.c.channel)
        .order_by(flows.c.day, flows.c.channel)
    )
    return opening, daily


def reconstruct_subscription_days(
    opening_rows,
    event_rows,
    window: DateWindow,
    retrieved_at: datetime,
) -> list[SubscriptionDay]:
    """Apply flows to a stock; zero events do not mean zero active subscriptions."""
    active = {}
    missing_active = {}
    for row in opening_rows:
        if row["channel"] in active:
            raise ValueError("Duplicate opening subscription channel")
        active[row["channel"]] = int(row["active_start"])
        missing_active[row["channel"]] = int(row["missing_owners"])
    flows = {}
    for row in event_rows:
        key = (row["day"], row["channel"])
        if not window.start.date() <= row["day"] < window.end.date() or key in flows:
            raise ValueError("Unexpected or duplicate subscription event aggregate")
        flows[key] = row
        active.setdefault(row["channel"], 0)
        missing_active.setdefault(row["channel"], 0)

    result = []
    for offset in range(window.days):
        day = window.start.date() + timedelta(days=offset)
        channels = []
        for channel in sorted(active):
            row = flows.get((day, channel), {})
            new = int(row.get("new_subscriptions", 0))
            cancelled = int(row.get("cancelled_subscriptions", 0))
            missing_new = int(row.get("missing_new", 0))
            missing_cancelled = int(row.get("missing_cancelled", 0))
            end_count = active[channel] + new - cancelled
            channels.append(
                SubscriptionChannelDay(
                    channel=channel,
                    active_start=active[channel],
                    active_end=end_count,
                    new_subscriptions=new,
                    cancelled_subscriptions=cancelled,
                    invalid_intervals=int(row.get("invalid_intervals", 0)),
                    # Diagnostic references, not a distinct-customer metric.
                    missing_owners=max(missing_active[channel], 0)
                    + missing_new
                    + missing_cancelled,
                )
            )
            active[channel] = end_count
            missing_active[channel] += missing_new - missing_cancelled
        result.append(SubscriptionDay(day, tuple(channels), retrieved_at))
    return result
