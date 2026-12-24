"""Visual identity shared by the web app, the exports, the demo and the README.

The idea is a marked passage. Marker yellow means one thing: a person marked these
words. It appears on quotes and in the logo, never on controls, status or charts.
Stored mail sits on a sheet; everything else sits on the desk around it.

``scripts/design_assets.py`` writes the copies that cannot import this module
(static demo, Streamlit configuration, logo files) and checks that they match.
"""

from __future__ import annotations

LIGHT: dict[str, str] = {
    "desk": "#eef2f4",
    "sheet": "#ffffff",
    "field": "#ffffff",
    "hover": "#dfe6ea",
    "line": "#c9d3d9",
    "control": "#6f808a",
    "ink": "#10202b",
    "ink-2": "#45565f",
    "action": "#0b4f6c",
    "action-hover": "#083b51",
    "action-ink": "#ffffff",
    "marker": "#ffdd00",
    "marker-ink": "#10202b",
    "ok": "#1f6b45",
    "warn": "#8a4b00",
    "danger": "#a3152f",
}
DARK: dict[str, str] = {
    "desk": "#0f1c24",
    "sheet": "#1a2a33",
    "field": "#0a151b",
    "hover": "#263a45",
    "line": "#33474f",
    "control": "#728692",
    "ink": "#eaf0f3",
    "ink-2": "#a9b8c0",
    "action": "#7cc4e0",
    "action-hover": "#a5d8ec",
    "action-ink": "#0f1c24",
    "marker": "#ffdd00",
    "marker-ink": "#10202b",
    "ok": "#7fcfa3",
    "warn": "#f0b060",
    "danger": "#ff9aa8",
}
PALETTES: dict[str, dict[str, str]] = {"light": LIGHT, "dark": DARK}

FONT = '"Avenir Next", "Segoe UI", "Noto Sans", "Helvetica Neue", Arial, sans-serif'
# Only for text that is compared or typed character by character: hashes, identifiers, commands.
FONT_MONO = 'Menlo, Consolas, "DejaVu Sans Mono", monospace'

_M = "M3 42V6H11.6L24 21.6L36.4 6H45V42H37V18.4L24 34.8L11 18.4V42Z"
_PASSAGE = "M12.6 23L24 37.4L35.4 23V42H12.6Z"
_LETTERS = (
    "M53.8 28.8A10 10.3 0 1 1 73.8 28.8A10 10.3 0 1 1 53.8 28.8ZM73.8 15.5V42"
    "M85.6 15.5V42"
    "M97.8 4V42"
    "M109.6 28.8A10 10.3 0 1 1 129.6 28.8A10 10.3 0 1 1 109.6 28.8ZM129.6 15.5V42"
    "M141.8 15.5V42M141.8 29C141.8 22 145.8 18.8 152.2 18.8"
    "M158.5 15.5V42"
    "M170.7 15.5V31A8.5 8 0 0 0 187.7 31V15.5M187.7 15.5V42"
    "M199.9 15.5V42M199.9 27.5A7.5 8.7 0 0 1 214.9 27.5V42M214.9 27.5A7.5 8.7 0 0 1 229.9 27.5V42"
)
_DOTS = "M81.9 4H89.3V11H81.9ZM154.8 4H162.2V11H154.8Z"


def css_tokens(theme: str) -> str:
    """Return one palette as CSS custom properties."""
    colors = "".join(f"--{name}:{value};" for name, value in PALETTES[theme].items())
    return f"{colors}color-scheme:{theme};"


def wordmark_svg(*, ink: str = "currentColor", passage: str = LIGHT["marker"], standalone: bool = False) -> str:
    """Return the wordmark on one line; its first letter is the mark.

    ``standalone`` adds the namespace that a file needs and inline markup must not carry.
    """
    namespace = ' xmlns="http://www.w3.org/2000/svg"' if standalone else ""
    return (
        f'<svg{namespace} class="wordmark" viewBox="3 2 230.2 42" role="img" aria-label="Mailarium">'
        f'<path fill="{passage}" d="{_PASSAGE}"/><path fill="{ink}" d="{_M}{_DOTS}"/>'
        f'<path fill="none" stroke="{ink}" stroke-width="6.6" d="{_LETTERS}"/></svg>'
    )


def mark_svg(*, ink: str, passage: str = LIGHT["marker"]) -> str:
    """Return the mark alone as a standalone file."""
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48" role="img" aria-label="Mailarium">'
        f'<path fill="{passage}" d="{_PASSAGE}"/><path fill="{ink}" d="{_M}"/></svg>'
    )


def icon_svg() -> str:
    """Return the tab icon: the M on a marker tile, which stays visible on light and dark tabs."""
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48">'
        f'<rect width="48" height="48" rx="9" fill="{LIGHT["marker"]}"/>'
        f'<path fill="{LIGHT["marker-ink"]}" transform="translate(6 6) scale(.75)" d="{_M}"/></svg>'
    )
