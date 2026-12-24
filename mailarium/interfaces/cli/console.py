"""Shared terminal-output helpers for CLI command families."""

from __future__ import annotations

from typing import Any


def make_console() -> Any:
    """Build the Rich console, which keeps ``:name:`` in mail text as written instead of printing an emoji."""
    from rich.console import Console

    return Console(emoji=False)


def rich_text(value: object) -> str:
    """Sanitize untrusted text and escape Rich markup so brackets render literally."""
    from rich.markup import escape

    from mailarium.platform.sanitization import sanitize_untrusted_text

    return escape(sanitize_untrusted_text(str(value)))
