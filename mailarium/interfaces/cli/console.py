"""Shared terminal-output helpers for CLI command families."""

from __future__ import annotations

from typing import Any

# Fixed 256-color values with at least 4:1 contrast on black and on white, so output stays readable on either
# terminal background. State is also given in words, and the state colors are bold.
_STYLES = {"accent": "color(31)", "ok": "bold color(28)", "warn": "bold color(130)", "danger": "bold color(161)"}


def make_console(**options: Any) -> Any:
    """Build the Rich console, which keeps ``:name:`` in mail text as written instead of printing an emoji.

    Every renderer needs a console from here, because the style names above exist only in its theme.
    """
    from rich.console import Console
    from rich.theme import Theme

    return Console(emoji=False, theme=Theme(_STYLES), **options)


def rich_text(value: object) -> str:
    """Sanitize untrusted text and escape Rich markup so brackets render literally."""
    from rich.markup import escape

    from mailarium.platform.sanitization import sanitize_untrusted_text

    return escape(sanitize_untrusted_text(str(value)))
