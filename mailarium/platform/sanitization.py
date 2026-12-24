"""Shared text sanitization helpers for untrusted output."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

ANSI_ESCAPE_RE = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")
OSC_ESCAPE_RE = re.compile(r"\x1B\][^\x07\x1B]*(?:\x07|\x1B\\)")
# Starting only where the local part starts keeps the scan linear on long address-like text.
EMAIL_RE = re.compile(r"(?<![A-Z0-9._%+-])[A-Z0-9._%+-]++@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_NUMBER_RUN_RE = re.compile(r"\+?\d[\d\s()./-]*+")
_PHONE_START_RE = re.compile(r"\A\+|(?<!\d)\d{3}")
_MIN_PHONE_LENGTH = 8  # digits and separators, from the first group of three digits or the plus sign
_YEAR, _MONTH, _DAY = r"(?:19|20)\d{2}", r"(?:0?[1-9]|1[0-2])", r"(?:0?[1-9]|[12]\d|3[01])"
_DATE = (
    rf"(?:{_YEAR}-{_MONTH}-{_DAY}|{_YEAR}\.{_MONTH}\.{_DAY}|{_YEAR}/{_MONTH}/{_DAY}"
    rf"|{_DAY}\.\s?{_MONTH}\.(?:\s?{_YEAR})?|{_DAY}/{_MONTH}/{_YEAR})"
)
_DATE_LINK = r"\s*(?:[-\u2013\u2014/]|bis|to)\s*"
# Dates, date ranges, and year ranges look like phone numbers; anything else that does is redacted.
_DATES_RE = re.compile(
    rf"(?<![\d+])(?<!\d[ ./()-])(?:{_DATE}(?:{_DATE_LINK}{_DATE})?(?:[ T]\d{{1,2}}:\d{{2}}(?::\d{{2}})?)?(?![ ./()-]*\d)"
    rf"|{_YEAR}{_DATE_LINK}{_YEAR}(?![ ./()-]*\d))"
)
# Unicode bidirectional override/embedding codepoints.  Malicious emails
# use these to visually reorder text (e.g. making "evil.exe" appear as
# "exe.live"), which could mislead both human readers and LLM consumers.
DISALLOWED_BIDI_CODEPOINTS = {
    0x061C,  # Arabic Letter Mark
    0x200E,  # Left-to-Right Mark
    0x200F,  # Right-to-Left Mark
    0x202A,  # Left-to-Right Embedding
    0x202B,  # Right-to-Left Embedding
    0x202C,  # Pop Directional Formatting
    0x202D,  # Left-to-Right Override
    0x202E,  # Right-to-Left Override
    0x2066,  # Left-to-Right Isolate
    0x2067,  # Right-to-Left Isolate
    0x2068,  # First Strong Isolate
    0x2069,  # Pop Directional Isolate
}
# Codepoints with no visible glyph, which can hide text from a reader but not from a
# language model.  U+200C and U+200D stay because some scripts and emoji need them.
DISALLOWED_INVISIBLE_CODEPOINTS = frozenset(
    {
        *range(0x2060, 0x2065),  # Word joiner and invisible operators
        *range(0x206A, 0x2070),  # Deprecated format characters
        0xFEFF,  # Zero-width no-break space
        *range(0xE0000, 0xE0080),  # Tag characters
        *range(0xE0100, 0xE01F0),  # Supplementary variation selectors, enough of them to encode text
    }
)
_FULL_ACCESS_RULES: dict[str, Any] = {
    "audience": "internal_review",
    "description": "Full review mode with no privacy redaction beyond terminal sanitization.",
    "redact_contact": False,
    "redact_privileged": False,
    "redact_medical": False,
    "redact_structured_identity": False,
}
_CONTACT_REDACTED_RULES: dict[str, Any] = {
    "audience": "controlled_external_review",
    "description": "Contact-redacted review that preserves the remaining source context.",
    "redact_contact": True,
    "redact_privileged": False,
    "redact_medical": False,
    "redact_structured_identity": False,
}
_SENSITIVE_REDACTED_RULES: dict[str, Any] = {
    "audience": "restricted_internal_review",
    "description": "Sensitive-data review that suppresses contact, privileged, and medical detail.",
    "redact_contact": True,
    "redact_privileged": True,
    "redact_medical": True,
    "redact_structured_identity": False,
}
_STRICT_REDACTION_RULES: dict[str, Any] = {
    "audience": "limited_circulation",
    "description": "Strict least-exposure review that also suppresses structured participant identities.",
    "redact_contact": True,
    "redact_privileged": True,
    "redact_medical": True,
    "redact_structured_identity": True,
}
PRIVACY_MODE_RULES: dict[str, dict[str, Any]] = {
    "full_access": _FULL_ACCESS_RULES,
    "contact_redacted": _CONTACT_REDACTED_RULES,
    "sensitive_redacted": _SENSITIVE_REDACTED_RULES,
    "strict_redaction": _STRICT_REDACTION_RULES,
}
STRUCTURED_IDENTITY_KEYS = frozenset(
    {
        "name",
        "display_name",
        "display_names",
        "sender_or_author",
        "recipients",
        "participants",
        "primary_email",
        "email",
        "sender_email",
        "sender_name",
        "sender",
        "replier",
        "reply_sender",
        "from",
        "to",
        "cc",
        "bcc",
    }
)
# Extracted entities of these types name a person; organisations and links stay visible.
_IDENTITY_ENTITY_TYPES = frozenset({"person", "email", "phone", "mention"})
_ENTITY_TEXT_KEYS = frozenset({"entity_text", "normalized_form"})
PRIVILEGED_TERMS = (
    "privileged",
    "attorney-client",
    "counsel",
    "legal strategy",
    "litigation strategy",
    "counsel memo",
    "work product",
)
MEDICAL_TERMS = (
    "medical",
    "diagnosis",
    "doctor",
    "physician",
    "therap",
    "krank",
    "disability",
    "behinderung",
    "schwerbehind",
    "betriebsarzt",
    "medical recommendation",
)

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
# A dash before a space is a list item, not a formula.
_CSV_INNER_FORMULA_RE = re.compile(r"([;\t\r\n][ \"]*)(?=[=@]|[+-]\S)")


def csv_safe_cell(value: Any) -> str:
    """Prefix formula-leading CSV values so spreadsheet software treats them as text.

    Leading formula characters are prefixed with an apostrophe so software
    such as Excel and LibreOffice treats untrusted content as text.  Convert
    first so every caller applies the same policy to non-string values.  The
    same goes for a formula after a semicolon, tab, or line break: software
    that splits on another separator than the comma starts a new cell there.
    """
    text = str(value) if value is not None else ""
    text = _CSV_INNER_FORMULA_RE.sub(r"\1'", text)
    if text.startswith(_CSV_FORMULA_PREFIXES):
        return f"'{text}"
    return text


def sanitize_untrusted_text(value: str) -> str:
    """Strip ANSI/OSC escapes and unsafe control chars from untrusted text."""
    no_osc = OSC_ESCAPE_RE.sub("", value)
    no_ansi = ANSI_ESCAPE_RE.sub("", no_osc)
    no_esc = no_ansi.replace("\x1b", "")
    return "".join(
        ch
        for ch in no_esc
        if (ch in "\n\t" or (0x20 <= ord(ch) <= 0x7E) or ord(ch) >= 0xA0)
        and ord(ch) not in DISALLOWED_BIDI_CODEPOINTS
        and ord(ch) not in DISALLOWED_INVISIBLE_CODEPOINTS
    )


def resolve_privacy_mode(mode: str | None) -> str:
    """Normalize a privacy-mode name and reject unsupported policies."""
    normalized = str(mode or "full_access").strip().lower()
    if normalized not in PRIVACY_MODE_RULES:
        raise ValueError("Unsupported privacy mode. Use one of: " + ", ".join(sorted(PRIVACY_MODE_RULES)))
    return normalized


def privacy_mode_policy(mode: str | None) -> dict[str, Any]:
    """Expose the audience and active redaction rules for a validated privacy mode."""
    normalized = resolve_privacy_mode(mode)
    rules = PRIVACY_MODE_RULES[normalized]
    return {
        "privacy_mode": normalized,
        "audience": str(rules["audience"]),
        "description": str(rules["description"]),
        "least_exposure_rules": [
            rule
            for rule in (
                "Redact direct contact data in outward redacted modes." if rules["redact_contact"] else "",
                "Suppress privileged/legal-strategy text in this mode." if rules["redact_privileged"] else "",
                "Suppress sensitive medical detail in this mode." if rules["redact_medical"] else "",
                "Suppress structured participant identity fields in this mode." if rules["redact_structured_identity"] else "",
            )
            if rule
        ],
    }


def _path_has_identity_key(path: tuple[Any, ...]) -> bool:
    """Check if any element in the path is a structured identity key."""
    return any(isinstance(item, str) and item in STRUCTURED_IDENTITY_KEYS for item in path)


def _contains_any_term(text: str, terms: tuple[str, ...]) -> bool:
    """Check if text (case-insensitive) contains any of the given terms."""
    lowered = text.lower()
    return any(term in lowered for term in terms)


def _redact_sensitive_content(
    clean: str,
    *,
    rules: dict[str, Any],
    path: tuple[Any, ...],
    counters: Counter[str],
) -> str | None:
    """Return the first applicable sensitive-content redaction in policy order."""
    if rules["redact_structured_identity"] and _path_has_identity_key(path):
        counters["structured_identity"] += 1
        return "[REDACTED: participant_identity]"

    if rules["redact_privileged"] and _contains_any_term(clean, PRIVILEGED_TERMS):
        counters["privileged"] += 1
        return "[REDACTED: privileged_content]"

    if rules["redact_medical"] and _contains_any_term(clean, MEDICAL_TERMS):
        counters["medical"] += 1
        return "[REDACTED: sensitive_medical_content]"
    return None


def _redact_number_run(match: re.Match[str]) -> str:
    """Replace a run of digits and separators from where a phone number can begin."""
    run = match[0]
    end = match.end()
    core = run.rstrip(" \t\r\n\f\v()./-\xa0")
    if len(core) == len(run) and match.string[end : end + 1].isalpha():
        core = core.rstrip("0123456789").rstrip(" \t\r\n\f\v()./-\xa0")  # "4b" is no part of a number
    start = _PHONE_START_RE.search(core)
    if start is None or len(core) - start.start() < _MIN_PHONE_LENGTH:
        return run
    return f"{core[: start.start()]}[REDACTED: phone]{run[len(core) :]}"


def _redact_phones(text: str) -> str:
    """Replace phone numbers around dates, which look like phone numbers to the pattern."""
    parts: list[str] = []
    position = 0
    for date in _DATES_RE.finditer(text):
        parts += [_NUMBER_RUN_RE.sub(_redact_number_run, text[position : date.start()]), date[0]]
        position = date.end()
    return "".join([*parts, _NUMBER_RUN_RE.sub(_redact_number_run, text[position:])])


def _redact_contact_data(clean: str, *, rules: dict[str, Any], counters: Counter[str]) -> str:
    """Redact email before phone data while retaining the per-replacement count."""
    redacted = clean
    if rules["redact_contact"]:
        updated = EMAIL_RE.sub("[REDACTED: email]", redacted)
        if updated != redacted:
            counters["contact"] += 1
        redacted = updated
        updated = _redact_phones(redacted)
        if updated != redacted:
            counters["contact"] += 1
        redacted = updated
    return redacted


def _redact_string(
    value: str,
    *,
    mode: str,
    path: tuple[Any, ...],
    counters: Counter[str],
) -> str:
    """Redact one string according to the configured privacy mode."""
    clean = sanitize_untrusted_text(value)
    rules = PRIVACY_MODE_RULES[mode]
    if not clean:
        return clean

    sensitive_redaction = _redact_sensitive_content(clean, rules=rules, path=path, counters=counters)
    if sensitive_redaction is not None:
        return sensitive_redaction
    return _redact_contact_data(clean, rules=rules, counters=counters)


def _redact_mapping(value: dict[Any, Any], *, mode: str, path: tuple[Any, ...], counters: Counter[str]) -> dict[Any, Any]:
    """Redact mapping values, treating the text of a personal entity like a participant name."""
    personal_entity = str(value.get("entity_type") or "").lower() in _IDENTITY_ENTITY_TYPES
    return {
        key: _redact_value(
            item,
            mode=mode,
            path=(*path, "name" if personal_entity and key in _ENTITY_TEXT_KEYS else key),
            counters=counters,
        )
        for key, item in value.items()
    }


def _redact_value(value: Any, *, mode: str, path: tuple[Any, ...], counters: Counter[str]) -> Any:
    """Recursively redact a value while preserving supported container shapes."""
    if isinstance(value, str):
        return _redact_string(value, mode=mode, path=path, counters=counters)
    if isinstance(value, list):
        return [_redact_value(item, mode=mode, path=(*path, index), counters=counters) for index, item in enumerate(value)]
    if isinstance(value, tuple):
        return tuple(_redact_value(item, mode=mode, path=(*path, index), counters=counters) for index, item in enumerate(value))
    if isinstance(value, dict):
        return _redact_mapping(value, mode=mode, path=path, counters=counters)
    return value


def apply_privacy_guardrails(payload: Any, *, privacy_mode: str | None) -> tuple[Any, dict[str, Any]]:
    """Recursively sanitize and redact a payload while reporting category-level redaction counts."""
    mode = resolve_privacy_mode(privacy_mode)
    counters: Counter[str] = Counter()
    redacted_payload = _redact_value(payload, mode=mode, path=(), counters=counters)
    policy = privacy_mode_policy(mode)
    guardrails = {
        "privacy_mode": mode,
        "audience": policy["audience"],
        "description": policy["description"],
        "least_exposure_rules": policy["least_exposure_rules"],
        "redaction_summary": {
            "redaction_applied": mode != "full_access" and bool(counters),
            "category_counts": {
                "contact": int(counters.get("contact", 0)),
                "medical": int(counters.get("medical", 0)),
                "privileged": int(counters.get("privileged", 0)),
                "structured_identity": int(counters.get("structured_identity", 0)),
            },
        },
    }
    return redacted_payload, guardrails
