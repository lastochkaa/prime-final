from datetime import date
from fractions import Fraction

import pytest

from prime import factors as factors_module
from prime.factors import (
    chart_filename,
    revenue_factors,
    round_kopecks,
    write_waterfall,
)
from prime.pipeline import generate_report
from prime.reports import export_report


def period(revenue, payments, reliable=True):
    return {
        "start_inclusive": "2026-06-01T00:00:00+00:00",
        "end_exclusive": "2026-06-08T00:00:00+00:00",
        "reliable": reliable,
        "metrics": {
            "revenue_kopecks": revenue,
            "successful_payments": payments,
            # Deliberately wrong: the decomposition must not use a rounded average.
            "average_payment_rub": "999.99",
        },
    }


@pytest.mark.parametrize(
    "r0,p0,r1,p1",
    [
        (100, 3, 200, 4),
        (1000000, 100, 990000, 110),
        (1000000, 100, 1100000, 100),
        (1000000, 100, 900000, 90),
        (123456789, 997, 123456788, 991),
        (100, 1, 100, 1),
    ],
)
def test_effects_reconcile_exactly_and_after_rounding(r0, p0, r1, p1):
    result = revenue_factors(period(r0, p0), period(r1, p1))
    assert result["available"]
    assert result["count_effect_kopecks"] + result["average_effect_kopecks"] == r1 - r0
    assert (
        Fraction(result["exact_count_effect_kopecks"])
        + Fraction(result["exact_average_effect_kopecks"])
    ) == r1 - r0


def test_count_then_average_order_is_explicit_and_averages_are_unrounded():
    result = revenue_factors(period(100, 3), period(200, 4))
    assert result["order"] == ["successful_payments", "average_payment"]
    assert result["count_effect_kopecks"] == 33
    assert result["average_effect_kopecks"] == 67


@pytest.mark.parametrize(
    "value,expected",
    [
        (Fraction(1, 2), 1),
        (Fraction(-1, 2), -1),
        (Fraction(1, 3), 0),
        (Fraction(-2, 3), -1),
    ],
)
def test_kopeck_rounding_is_half_up_for_both_signs(value, expected):
    assert round_kopecks(value) == expected


@pytest.mark.parametrize(
    "old,new",
    [
        (period(0, 0), period(100, 1)),
        (period(100, 1), period(0, 0)),
        (period(None, None, False), period(100, 1)),
    ],
)
def test_undefined_or_unreliable_periods_do_not_get_fictional_effects(old, new):
    result = revenue_factors(old, new)
    assert not result["available"]
    assert result["reason"]
    assert "count_effect_kopecks" not in result


def test_waterfall_is_a_real_png_and_uses_stable_content_addressed_name(tmp_path):
    factors = revenue_factors(period(100000, 100), period(160000, 120))
    filename = chart_filename("demo", factors)
    path = tmp_path / filename
    write_waterfall(factors, path)
    assert path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert filename == chart_filename("demo", factors)
    assert filename != chart_filename(
        "demo", revenue_factors(period(100000, 100), period(170000, 120))
    )


def test_export_links_a_chart_next_to_custom_markdown(settings, fixture_source):
    report = generate_report(settings, date(2026, 6, 10), source=fixture_source)
    path = settings.project_dir / "custom" / "report.md"
    markdown = export_report(report, path)
    png = list(path.parent.glob("report-factors-*.png"))
    assert len(png) == 1
    assert f"]({png[0].name})" in markdown
    assert path.read_text(encoding="utf-8") == markdown
    assert "![Revenue change waterfall]" not in report["markdown"]


def test_unavailable_factors_do_not_export_a_misleading_chart(settings, fixture_source):
    report = generate_report(settings, date(2025, 1, 7), source=fixture_source)
    path = settings.project_dir / "custom" / "report.md"
    markdown = export_report(report, path)
    assert not list(path.parent.glob("*.png"))
    assert "N/A: A compared payment period" in markdown


def test_export_encodes_spaces_in_chart_links(settings, fixture_source):
    report = generate_report(settings, date(2026, 6, 10), source=fixture_source)
    path = settings.project_dir / "custom" / "report with spaces.md"
    markdown = export_report(report, path)
    assert "report%20with%20spaces-factors-" in markdown
    assert len(list(path.parent.glob("*.png"))) == 1


@pytest.mark.parametrize(
    "r0,p0,r1,p1",
    [
        (1000000, 100, 640000, 80),  # Both effects and the total are negative.
        (1000000, 100, 990000, 110),  # Positive count, negative average and total.
        (1000000, 100, 1500000, 90),  # Negative count, positive average and total.
        (1000000, 100, 1440000, 120),  # Both effects are positive.
        (1000000, 100, 1100000, 110),  # Zero average effect.
        (1000000, 100, 900000, 100),  # Zero count effect, negative total.
        (1000000, 100, 1000000, 100),  # Entirely zero change.
        (1463567200, 45128, 1449621800, 44682),  # Real 23 August regression.
    ],
)
def test_waterfall_values_stay_inside_plot_and_clear_of_x_labels(
    tmp_path, monkeypatch, r0, p0, r1, p1
):
    from matplotlib.figure import Figure

    original_savefig = Figure.savefig
    checked = []

    def checked_savefig(figure, *args, **kwargs):
        assert figure.dpi == kwargs["dpi"] == 150
        figure.canvas.draw()
        renderer = figure.canvas.get_renderer()
        axes = figure.axes[0]
        plot = axes.get_window_extent(renderer)
        ticks = [label.get_window_extent(renderer) for label in axes.get_xticklabels()]
        assert len(axes.texts) == 3
        for label in axes.texts:
            bounds = label.get_window_extent(renderer)
            assert plot.x0 <= bounds.x0 < bounds.x1 <= plot.x1
            assert plot.y0 <= bounds.y0 < bounds.y1 <= plot.y1
            assert not any(bounds.overlaps(tick) for tick in ticks)
            assert min(bounds.y0 - plot.y0, plot.y1 - bounds.y1) >= 10 * figure.dpi / 72
        checked.append(True)
        return original_savefig(figure, *args, **kwargs)

    monkeypatch.setattr(Figure, "savefig", checked_savefig)
    factors = revenue_factors(period(r0, p0), period(r1, p1))
    write_waterfall(factors, tmp_path / "layout.png")
    assert checked == [True]


def test_style_update_changes_chart_url_to_bypass_stale_preview_cache(monkeypatch):
    factors = revenue_factors(period(100000, 100), period(160000, 120))
    before = chart_filename("demo", factors)
    monkeypatch.setattr(
        factors_module,
        "WATERFALL_STYLE_VERSION",
        factors_module.WATERFALL_STYLE_VERSION + 1,
    )
    assert chart_filename("demo", factors) != before
