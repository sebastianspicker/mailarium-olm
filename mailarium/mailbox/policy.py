"""Fail-closed runtime policy and configuration validation for EWS mailboxes."""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlparse

from mailarium.platform.settings import env_int

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_AUTH_MODES = frozenset({"ntlm", "basic"})


def _env_flag(name: str, *, default: bool = False) -> bool:
    """Read one explicit opt-in boolean without accepting ambiguous values."""
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in _TRUE_VALUES


@dataclass(frozen=True)
class MailboxRuntimePolicy:
    """Process-wide EWS safety gates and resource limits.

    Account-level enablement is intentionally separate. A remote operation is
    allowed only when both the process policy and the selected account enable it.
    """

    read_enabled: bool = False
    write_enabled: bool = False
    attachment_content_enabled: bool = False
    # Sync only completes archived messages whose body is just Outlook's export preview; everything else is skipped.
    fill_previews_only: bool = False
    max_sync_items: int = 500
    max_attachment_bytes: int = 5_000_000
    max_attachments_per_item: int = 20
    max_attachment_total_bytes_per_item: int = 20_000_000
    max_attachment_total_bytes_per_sync: int = 100_000_000
    request_timeout_seconds: int = 30

    @classmethod
    def from_env(cls) -> MailboxRuntimePolicy:
        """Build a fail-closed policy from documented environment variables."""
        return cls(
            read_enabled=_env_flag("EWS_READ_ENABLED"),
            write_enabled=_env_flag("EWS_WRITE_ENABLED"),
            attachment_content_enabled=_env_flag("EWS_ATTACHMENT_CONTENT_ENABLED"),
            fill_previews_only=_env_flag("EWS_FILL_PREVIEWS_ONLY"),
            max_sync_items=env_int("EWS_MAX_SYNC_ITEMS", 500, min_value=1, max_value=10_000),
            max_attachment_bytes=env_int(
                "EWS_MAX_ATTACHMENT_BYTES",
                5_000_000,
                min_value=1_024,
                max_value=50_000_000,
            ),
            max_attachments_per_item=env_int(
                "EWS_MAX_ATTACHMENTS_PER_ITEM",
                20,
                min_value=1,
                max_value=250,
            ),
            max_attachment_total_bytes_per_item=env_int(
                "EWS_MAX_ATTACHMENT_TOTAL_BYTES_PER_ITEM",
                20_000_000,
                min_value=1_024,
                max_value=250_000_000,
            ),
            max_attachment_total_bytes_per_sync=env_int(
                "EWS_MAX_ATTACHMENT_TOTAL_BYTES_PER_SYNC",
                100_000_000,
                min_value=1_024,
                max_value=1_000_000_000,
            ),
            request_timeout_seconds=env_int("EWS_REQUEST_TIMEOUT_SECONDS", 30, min_value=1, max_value=120),
        )


def validate_account_configuration(
    *,
    endpoint: str,
    auth_mode: str,
    credential_ref: str,
    folders: list[str] | tuple[str, ...],
) -> tuple[str, str, str, tuple[str, ...]]:
    """Validate non-secret on-premises EWS account configuration.

    Credentials remain outside SQLite. ``credential_ref`` names environment
    variables using ``basic-env:USER_ENV:PASSWORD_ENV``; it never contains the
    credential values themselves.
    """
    return (
        _validated_endpoint(endpoint),
        _validated_auth_mode(auth_mode),
        _validated_credential_reference(credential_ref),
        _normalized_folders(folders),
    )


def _validated_endpoint(endpoint: str) -> str:
    endpoint_value = endpoint.strip()
    parsed = urlparse(endpoint_value)
    invalid = any(
        (
            parsed.scheme.lower() != "https",
            not parsed.netloc,
            bool(parsed.username),
            bool(parsed.password),
            bool(parsed.query),
            bool(parsed.fragment),
        )
    )
    if invalid:
        raise ValueError("EWS endpoint must be an HTTPS URL without embedded credentials, query, or fragment.")
    return endpoint_value


def _validated_auth_mode(auth_mode: str) -> str:
    mode = auth_mode.strip().lower()
    if mode not in _AUTH_MODES:
        raise ValueError("EWS authentication mode must be 'ntlm' or 'basic'.")
    return mode


def _validated_credential_reference(credential_ref: str) -> str:
    _parse_credential_reference(credential_ref)
    return credential_ref.strip()


def _parse_credential_reference(credential_ref: str) -> tuple[str, str]:
    """Return the user and password environment variable names of a basic-env reference."""
    parts = credential_ref.strip().split(":")
    if len(parts) != 3 or parts[0] != "basic-env" or not all(_valid_env_name(part) for part in parts[1:]):
        raise ValueError("Credential reference must use basic-env:USER_ENV:PASSWORD_ENV.")
    return parts[1], parts[2]


def _normalized_folders(folders: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    normalized = tuple(dict.fromkeys(folder.strip() for folder in folders if folder.strip()))
    return normalized or ("inbox",)


def resolve_external_credentials(credential_ref: str) -> tuple[str, str]:
    """Resolve a validated credential reference without storing or logging values."""
    user_env, password_env = _parse_credential_reference(credential_ref)
    username = os.getenv(user_env)
    password = os.getenv(password_env)
    if not username or not password:
        raise RuntimeError("Referenced EWS credential environment variables are not both available.")
    return username, password


def _valid_env_name(value: str) -> bool:
    """Return whether a value is a portable environment variable name."""
    if not value or not (value[0].isalpha() or value[0] == "_"):
        return False
    return all(character.isalnum() or character == "_" for character in value)
