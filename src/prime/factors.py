"""Exact chain substitution for R = successful payments * average payment."""

import hashlib
import json
from datetime import date, timedelta
from fractions import Fraction
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile

WATERFALL_STYLE_VERSION = 2


def round_kopecks(value: Fraction) -> int:
    """HALF_UP for an exact rational value; no float or truncated averages."""
    whole, remainder = divmod(abs(value.numerator), value.denominator)
    if remainder * 2 >= value.denominator:
        whole += 1
    return whole if value >= 0 else -whole


def revenue_factors(previous: dict, current: dict) -> dict:
    result = {
        "available": False,
        "model": "Revenue = successful payment count * average successful payment",
        "order": ["successful_payments", "average_payment"],
        "previous_period": {
            key: previous[key] for key in ("start_inclusive", "end_exclusive")
        },
        "current_period": {
            key: current[key] for key in ("start_inclusive", "end_exclusive")
        },
        "reason": "",
    }
    if not previous["reliable"] or not current["reliable"]:
        return {
            **result,
            "reason": "A compared payment period is incomplete/unreliable",
        }
    old, new = previous["metrics"], current["metrics"]
    p0, p1 = old["successful_payments"], new["successful_payments"]
    if not p0 or not p1:
        return {**result, "reason": "A compared period has no successful payments"}
    r0, r1 = old["revenue_kopecks"], new["revenue_kopecks"]
    count_exact = (p1 - p0) * Fraction(r0, p0)
    average_exact = p1 * (Fraction(r1, p1) - Fraction(r0, p0))
    delta = r1 - r0
    if count_exact + average_exact != delta:
        raise ValueError("Exact factor effects do not reconcile with revenue change")
    count = round_kopecks(count_exact)
    average = delta - count
    return {
        **result,
        "available": True,
        "previous_revenue_kopecks": r0,
        "current_revenue_kopecks": r1,
        "delta_kopecks": delta,
        "count_effect_kopecks": count,
        "average_effect_kopecks": average,
        "exact_count_effect_kopecks": str(count_exact),
        "exact_average_effect_kopecks": str(average_exact),
        "rounding": "Count effect HALF_UP to kopecks; average effect is the residual",
        "interpretation": (
            "Average-payment effect includes tariff mix and other composition changes; "
            "it is not a pure price or causal effect."
        ),
    }


def chart_filename(stem: str, factors: dict) -> str:
    # A layout update needs a fresh URL too: Markdown viewers can cache old PNGs.
    content = {"factors": factors, "style_version": WATERFALL_STYLE_VERSION}
    encoded = json.dumps(content, sort_keys=True, ensure_ascii=True).encode("utf-8")
    fingerprint = hashlib.sha256(encoded).hexdigest()[:10]
    return f"{stem}-factors-{fingerprint}.png"


def waterfall_png(factors: dict) -> bytes:
    """Render changes, not revenue levels; works without a graphical desktop."""
    if not factors["available"]:
        raise ValueError("Cannot plot unavailable factors")
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    figure = Figure(figsize=(10, 6), dpi=150, layout="constrained")
    FigureCanvasAgg(figure)
    axes = figure.subplots()
    values = [
        factors["count_effect_kopecks"] / 100000,
        factors["average_effect_kopecks"] / 100000,
        factors["delta_kopecks"] / 100000,
    ]
    bottoms = [0, values[0], 0]
    colors = ["#26805e" if value >= 0 else "#c44949" for value in values[:2]] + [
        "#426b9b"
    ]
    axes.bar(range(3), values, bottom=bottoms, color=colors, width=0.6)
    axes.plot([0.3, 0.7], [values[0], values[0]], color="#666666", linestyle="--")
    axes.plot([1.3, 1.7], [values[2], values[2]], color="#666666", linestyle="--")
    for index, (bottom, value) in enumerate(zip(bottoms, values, strict=True)):
        axes.annotate(
            f"{value:+,.2f}",
            (index, bottom + value),
            xytext=(0, 8 if value >= 0 else -8),
            textcoords="offset points",
            ha="center",
            va="bottom" if value >= 0 else "top",
        )
    axes.axhline(0, color="#555555", linewidth=0.8)
    axes.set_xticks(
        range(3),
        [
            "Successful payments\n(count effect)",
            "Average payment\n(average effect)",
            "Total revenue\nchange",
        ],
    )
    axes.tick_params(axis="x", pad=10)
    axes.set_ylabel("Revenue change, thousand RUB", labelpad=10)
    previous, current = factors["previous_period"], factors["current_period"]
    previous_last = date.fromisoformat(previous["end_exclusive"][:10]) - timedelta(
        days=1
    )
    current_last = date.fromisoformat(current["end_exclusive"][:10]) - timedelta(days=1)
    axes.set_title(
        "Weekly revenue change (UTC)\n"
        f"{current['start_inclusive'][:10]} .. {current_last} vs "
        f"{previous['start_inclusive'][:10]} .. {previous_last}\n"
        "Chain order: payment count, then average payment",
        pad=12,
    )
    axes.ticklabel_format(axis="y", style="plain", useOffset=False)
    # Bar sticky edges can suppress margins for a negative waterfall. Explicit
    # limits reserve space INSIDE the plot for value labels on either side.
    endpoints = [
        0,
        *bottoms,
        *(bottom + value for bottom, value in zip(bottoms, values, strict=True)),
    ]
    lower, upper = min(endpoints), max(endpoints)
    padding = (upper - lower or 1.0) * 0.22
    axes.set_ylim(lower - padding, upper + padding)
    # Check actual text bounds at export DPI, not just data-coordinate margins.
    # Keep value labels inside the axes, well clear of the category captions.
    for _ in range(3):
        figure.canvas.draw()
        renderer = figure.canvas.get_renderer()
        plot = axes.get_window_extent(renderer)
        bounds = [label.get_window_extent(renderer) for label in axes.texts]
        clearance = 12 * figure.dpi / 72
        below = max(0, plot.y0 + clearance - min(box.y0 for box in bounds))
        above = max(0, max(box.y1 for box in bounds) - plot.y1 + clearance)
        if below < 0.5 and above < 0.5:
            break
        y_min, y_max = axes.get_ylim()
        units_per_pixel = (y_max - y_min) / plot.height
        axes.set_ylim(
            y_min - below * units_per_pixel,
            y_max + above * units_per_pixel,
        )
    buffer = BytesIO()
    try:
        figure.savefig(buffer, format="png", dpi=150)
        return buffer.getvalue()
    finally:
        figure.clear()


def write_waterfall(factors: dict, path: Path) -> None:
    """Atomically export the same PNG used by the read-only dashboard."""
    content = waterfall_png(factors)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, suffix=".png", delete=False) as handle:
            temporary = Path(handle.name)
        temporary.write_bytes(content)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
