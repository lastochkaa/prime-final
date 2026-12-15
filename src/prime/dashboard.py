"""Streamlit entry point. Run from the project root using the documented command."""

import os
from datetime import timedelta
from pathlib import Path

import pandas as pd
import streamlit as st
from matplotlib.figure import Figure

from prime.config import ConfigurationError, load_settings
from prime.dashboard_data import (
    DashboardError,
    anomaly_rows,
    availability_notes,
    load_dashboard,
    metric_rows,
    quality_rows,
    trend_rows,
)
from prime.factors import waterfall_png
from prime.telegram import METRIC_LABELS, alert_lines


def main():
    st.set_page_config(page_title="PRIME · мониторинг", page_icon="📊", layout="wide")
    st.title("ПРАЙМ · мониторинг подписки")
    st.caption("Сохранённые расчёты · UTC · без запросов к PostgreSQL, ЦБ и Telegram")
    try:
        settings = load_settings(
            Path(os.environ.get("PRIME_PROJECT_DIR") or Path.cwd())
        )
        data = load_dashboard(settings.db_path)
    except ConfigurationError:
        st.error("Некорректная конфигурация проекта. Проверьте .env локально.")
        return
    except DashboardError as exc:
        st.info(str(exc))
        return
    if data.unsupported_dates:
        st.warning(
            "Снимки старого формата скрыты. Пересчитайте нужные даты: "
            + ", ".join(data.unsupported_dates)
        )
    if not data.reports:
        st.info(
            "Сохранённых отчётов ещё нет. Выполните prime report или prime backfill."
        )
        return
    dates = sorted(data.reports)
    st.sidebar.header("Фильтры")
    st.sidebar.button("Обновить из SQLite")
    chosen = st.sidebar.selectbox("Дата отчёта", dates, index=len(dates) - 1)
    bounds = st.sidebar.date_input(
        "Период истории · даты отчётов",
        value=(max(dates[0], dates[-1] - timedelta(days=30)), dates[-1]),
        min_value=dates[0],
        max_value=dates[-1],
    )
    if len(bounds) != 2:
        st.info("Выберите начало и конец периода.")
        return
    start, end = bounds
    payload = data.reports[chosen]
    event_day = chosen - timedelta(days=1)
    st.subheader(f"Отчёт {chosen} · события {event_day}")
    st.caption(
        f"Режим данных: {payload['data_mode']} · статус расчёта: {payload['status']}. "
        "Успешный расчёт не означает отсутствие бизнес-инцидентов."
    )
    notes = availability_notes(payload)
    if notes:
        st.subheader("Почему есть N/A")
        for scope in ("sources", "fx"):
            selected = [
                note for note in notes if (note["Область"] == "FX") == (scope == "fx")
            ]
            if selected:
                text = "\n\n".join(
                    f"- {note['Период']} · {note['Область']}: {note['Причина']}"
                    + (
                        f" Даты событий: {note['Даты событий']}."
                        if note["Даты событий"]
                        else ""
                    )
                    for note in selected
                )
                if scope == "fx":
                    st.info(
                        text + "\n\nОтсутствие FX не блокирует рублёвые показатели."
                    )
                else:
                    st.warning(text)
        with st.expander("Какие показатели недоступны"):
            st.dataframe(pd.DataFrame(notes), hide_index=True, width="stretch")
    elif payload["status"] == "degraded":
        st.warning("В сохранённом расчёте есть замечания. Смотрите вкладку «Качество».")
    st.table(pd.DataFrame(metric_rows(payload)).set_index("Показатель"))
    st.caption(
        "N/A — нет достоверного значения, не ноль. Активные подписки — остаток "
        "на конец периода; учитываются договоры, включая пробные."
    )
    tabs = st.tabs(["Динамика", "Факторы и FX", "Инциденты", "Качество", "Запуски"])
    with tabs[0]:
        metric = st.selectbox(
            "Дневной показатель", list(METRIC_LABELS), format_func=METRIC_LABELS.get
        )
        rows = trend_rows(data, start, end, metric)
        st.caption("Ось X — дата события (дата отчёта минус один день).")
        figure = Figure(figsize=(10, 3.5), layout="constrained")
        axes = figure.subplots()
        axes.plot(
            [row["event_date"] for row in rows],
            [
                row["value"] if row["value"] is not None else float("nan")
                for row in rows
            ],
            marker="o",
            markersize=3,
        )
        axes.set_ylabel(METRIC_LABELS[metric])
        axes.grid(alpha=0.2)
        st.pyplot(figure)
        figure.clear()
        missing = sum(row["value"] is None for row in rows)
        if missing:
            st.info(
                f"Дней без достоверной точки: {missing}. Разрывы не заполняются нулями."
            )
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    with tabs[1]:
        st.subheader("Изменение выручки: 7 дней против предыдущих 7 дней")
        if payload["factors"]["available"]:
            st.image(waterfall_png(payload["factors"]), width="stretch")
            st.write(payload["factors"]["interpretation"])
        else:
            st.info("Факторный анализ недоступен: " + payload["factors"]["reason"])
        external = payload.get("fx")
        if external:
            st.subheader(f"Эквивалент выручки · {external['currency']}")
            st.caption(
                f"Статус FX: {external['status']}. Каждый день использует свой "
                "исторический курс ЦБ. Это эквивалент, не причина изменения выручки."
            )
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Период": label,
                            "Эквивалент": (
                                payload["periods"][period]["fx"]["amount"]
                                if payload["periods"][period]["fx"]["amount"]
                                is not None
                                else "N/A"
                            ),
                            "Причина N/A": payload["periods"][period]["fx"]["reason"],
                        }
                        for period, label in (
                            ("day", "День"),
                            ("week", "7 дней"),
                            ("previous_week", "Предыдущие 7 дней"),
                        )
                    ]
                ),
                hide_index=True,
                width="stretch",
            )
    with tabs[2]:
        st.subheader("Инциденты выбранного дня")
        for line in alert_lines(payload.get("alerts", {})):
            st.text(line)
        st.subheader("История за выбранный период")
        findings = anomaly_rows(data, start, end)
        if findings:
            st.dataframe(pd.DataFrame(findings), hide_index=True, width="stretch")
        else:
            st.info("В сохранённых снимках периода нет ненормальных оценок.")
        st.caption(
            "Это история состояний, включая продолжающиеся и завершённые инциденты."
        )
    with tabs[3]:
        findings = quality_rows(data, start, end)
        if findings:
            st.dataframe(pd.DataFrame(findings), hide_index=True, width="stretch")
        else:
            st.info("В сохранённых снимках периода нет замечаний качества источников.")
        st.caption(
            "Проверки включают контекст до даты отчёта, поэтому одно замечание может "
            "встречаться в нескольких снимках. Доступность FX показана отдельно."
        )
    with tabs[4]:
        st.write(f"Следующая дата replay: {data.next_report_date}")
        if data.pending:
            st.warning("Есть незавершённая доставка replay.")
            st.dataframe(pd.DataFrame(data.pending), hide_index=True)
        st.write("Статусы Telegram-доставок во всём хранилище:", data.deliveries)
        st.caption(
            "Последние 100 запусков во всём хранилище; фильтр периода не применяется."
        )
        st.dataframe(pd.DataFrame(data.runs), hide_index=True, width="stretch")
    st.download_button(
        "Скачать Markdown выбранного отчёта",
        data=payload["markdown"],
        file_name=f"prime-{chosen}.md",
        mime="text/markdown",
    )


if __name__ == "__main__":
    main()
