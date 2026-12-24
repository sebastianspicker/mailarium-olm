"""Altair figures in the shared palette.

Charts show derived values, so they use ink and neutral tones only: never marker yellow,
which stands for quoted words, and never the action color.
"""

from __future__ import annotations

from typing import Any

import streamlit as st

from mailarium.platform.design import FONT, PALETTES

from .styles import current_theme

_FONT = FONT.replace('"', "")


def _altair() -> Any:
    """Load the chart library once pandas is complete.

    Altair takes pandas from the loaded modules. While another session still imports pandas it would find it half loaded;
    the import here waits for that session.
    """
    import pandas  # noqa: F401
    import altair  # isort: skip

    return altair


def _palette() -> dict[str, str]:
    return PALETTES[current_theme()]


def _configure(chart: Any, height: Any) -> Any:
    colors = _palette()
    return (
        chart.properties(height=height, width="container")
        .configure(background="transparent", font=_FONT)
        .configure_view(stroke=None)
        .configure_axis(
            labelColor=colors["ink-2"],
            titleColor=colors["ink-2"],
            labelFont=_FONT,
            titleFont=_FONT,
            labelFontSize=12,
            titleFontSize=12,
            titleFontWeight="normal",
            gridColor=colors["line"],
            domainColor=colors["line"],
            tickColor=colors["line"],
        )
        .configure_legend(labelColor=colors["ink-2"], titleColor=colors["ink-2"], labelFont=_FONT, titleFont=_FONT)
    )


def show(chart: Any) -> None:
    """Render a configured figure without Streamlit's own chart theme."""
    st.altair_chart(chart, theme=None, width="stretch")


def volume_bars(rows: list[dict[str, Any]], *, x: str, y: str, x_title: str, y_title: str) -> Any:
    """Counts per period as thin bars: honest about discrete periods."""
    alt = _altair()

    colors = _palette()
    chart = (
        alt.Chart(alt.Data(values=rows))
        .mark_bar(color=colors["ink-2"], size=14)
        .encode(
            x=alt.X(f"{x}:O", title=x_title, axis=alt.Axis(labelAngle=0, labelOverlap="greedy")),
            y=alt.Y(f"{y}:Q", title=y_title, axis=alt.Axis(tickCount=4, format="d", tickMinStep=1)),
            tooltip=[alt.Tooltip(f"{x}:O", title=x_title), alt.Tooltip(f"{y}:Q", title=y_title)],
        )
    )
    return _configure(chart, 220)


def ranked_bars(rows: list[dict[str, Any]], *, label: str, value: str, value_title: str) -> Any:
    """Horizontal bars ordered by value, labelled on the axis."""
    alt = _altair()

    colors = _palette()
    chart = (
        alt.Chart(alt.Data(values=rows))
        .mark_bar(color=colors["ink-2"], height=12)
        .encode(
            y=alt.Y(
                f"{label}:N",
                sort="-x",
                title=None,
                axis=alt.Axis(labelFont=_FONT, labelFontSize=13, labelLimit=260, labelColor=colors["ink"]),
            ),
            x=alt.X(f"{value}:Q", title=value_title, axis=alt.Axis(tickCount=4, format="d", tickMinStep=1)),
            tooltip=[alt.Tooltip(f"{label}:N"), alt.Tooltip(f"{value}:Q", title=value_title)],
        )
    )
    return _configure(chart, alt.Step(30))


def _legend_values(grid: list[list[int]]) -> list[int]:
    """Whole-number legend stops, so small archives never show repeated labels."""
    peak = max((max(row) for row in grid), default=0)
    step = max(1, -(-peak // 4))
    return list(range(0, peak + 1, step)) or [0]


def activity_grid(grid: list[list[int]]) -> Any:
    """A 7 x 24 weekday-by-hour grid in one neutral ramp."""
    alt = _altair()

    colors = _palette()
    days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    values = [{"day": days[d], "hour": f"{h:02d}", "messages": grid[d][h]} for d in range(7) for h in range(24)]
    chart = (
        alt.Chart(alt.Data(values=values))
        .mark_rect()
        .encode(
            x=alt.X("hour:O", title="Hour", axis=alt.Axis(labelAngle=0, values=[f"{h:02d}" for h in range(0, 24, 3)])),
            y=alt.Y("day:O", title=None, sort=days),
            color=alt.Color(
                "messages:Q",
                title="Messages",
                scale=alt.Scale(range=[colors["hover"], colors["ink"]]),
                legend=alt.Legend(format="d", values=_legend_values(grid), gradientLength=120),
            ),
            tooltip=["day:O", "hour:O", "messages:Q"],
        )
    )
    return _configure(chart, 210)
