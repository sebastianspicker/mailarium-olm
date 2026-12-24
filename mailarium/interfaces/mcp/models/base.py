"""Base classes and utilities for MCP tool input models.

Two base classes eliminate repeated ``model_config`` declarations:

- ``StrictInput``: strips whitespace from strings, forbids extra fields.
- ``PlainInput``: forbids extra fields only (no string stripping).

``DateRangeInput`` is a mixin providing ISO-date validation for
``date_from`` / ``date_to`` pairs.
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from mailarium.platform.repo_paths import (
    allowed_output_roots,
    validate_local_read_path,
    validate_output_path,
    validate_runtime_path,
)
from mailarium.platform.validation import normalize_optional_iso_date
from mailarium.platform.validation import validate_date_window as ensure_valid_date_window

# Keeps an offset, also after adding a page size, inside SQLite's 64-bit integers.
MAX_OFFSET = 2**62


def _validate_readable_file_path(v: str | None, *, field_name: str = "path") -> str | None:
    """Validate readable file path or return None."""
    if v is None:
        return None
    resolved = validate_local_read_path(v, field_name=field_name)
    if not resolved.exists() or not resolved.is_file():
        raise ValueError(f"{field_name} must resolve to an existing file")
    if not os.access(resolved, os.R_OK):
        raise ValueError(f"{field_name} must be readable")
    return str(resolved)


def _validate_olm_path(v: str | None, *, field_name: str = "olm_path") -> str | None:
    """Validate a readable local file with a .olm extension, or return None."""
    validated = _validate_readable_file_path(v, field_name=field_name)
    if validated is not None and Path(validated).suffix.lower() != ".olm":
        raise ValueError(f"{field_name} must point to a .olm archive")
    return validated


def _validate_runtime_path(v: str | None, *, field_name: str = "path") -> str | None:
    """Validate runtime path or return None. Wraps repo_paths.validate_runtime_path for Pydantic."""
    return None if v is None else str(validate_runtime_path(v, field_name=field_name))


def _validate_output_path(v: str | None) -> str | None:
    """Validate output path or return None. Wraps repo_paths.validate_output_path for Pydantic."""
    return None if v is None else str(validate_output_path(v, field_name="Output path"))


def _default_output_path(stem: str, suffix: str) -> str:
    """Name a fresh export below the first configured output root, else below the default one."""
    roots = allowed_output_roots()
    root = roots[1] if len(roots) > 1 else roots[0]
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    return str(root / "exports" / f"{stem}-{stamp}{suffix}")


def _coerce_json_object_input(value: object) -> object:
    """Accept JSON-object strings from MCP wrappers that serialize params eagerly."""
    if not isinstance(value, str):
        return value
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise ValueError("Input must be a JSON object or JSON-encoded object string.") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Input JSON must decode to an object.")
    return parsed


# ── Base Classes ─────────────────────────────────────────────


class StrictInput(BaseModel):
    """Base for MCP inputs with whitespace stripping."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def coerce_json_object_string(cls, value: object) -> object:
        """Coerce json object string into the accepted input form."""
        return _coerce_json_object_input(value)


def refuse_unused(selected: str, model: BaseModel, unused: Sequence[str]) -> None:
    """Reject arguments the selected operation ignores; the answer would look filtered although it is not."""
    given = [name for name in unused if name in model.model_fields_set and getattr(model, name) not in (None, False, "")]
    if given:
        raise ValueError(f"{selected} cannot be combined with {', '.join(given)}.")


class PlainInput(BaseModel):
    """Base for MCP inputs without whitespace stripping."""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def coerce_json_object_string(cls, value: object) -> object:
        """Coerce json object string into the accepted input form."""
        return _coerce_json_object_input(value)


class DateRangeInput(BaseModel):
    """Reusable date-range validation mixin for MCP inputs."""

    date_from: str | None = Field(
        default=None,
        description="Start date in YYYY-MM-DD format (inclusive). E.g., '2023-01-01'.",
    )
    date_to: str | None = Field(
        default=None,
        description="End date in YYYY-MM-DD format (inclusive). E.g., '2023-12-31'.",
    )

    @field_validator("date_from", "date_to")
    @classmethod
    def validate_iso_date(cls, value: str | None) -> str | None:
        """Normalize optional dates and reject values outside the ISO calendar format."""
        return normalize_optional_iso_date(value)

    @model_validator(mode="after")
    def validate_date_window(self):
        """Reject ranges whose inclusive start date follows their end date."""
        ensure_valid_date_window(self.date_from, self.date_to)
        return self


class MessageSearchFilterInput(BaseModel):
    """Common message metadata filters shared by semantic-search inputs."""

    sender: str | None = Field(default=None, description="Filter by sender (partial match).")
    subject: str | None = Field(default=None, description="Filter by subject (partial match).")
    folder: str | None = Field(default=None, description="Filter by folder name (partial match).")
    has_attachments: bool | None = Field(default=None, description="Filter by attachment presence.")
    email_type: Literal["reply", "forward", "original"] | None = Field(
        default=None,
        description="Filter by email type: 'reply', 'forward', or 'original'.",
    )
