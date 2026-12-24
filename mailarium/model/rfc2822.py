"""RFC 2822 header/body parsing, MIME decoding, and iCalendar text extraction."""

from __future__ import annotations

import email
import email.errors
import email.policy
import functools
import logging
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html import escape
from typing import Any

from .html_text import _RE_WHITESPACE_COLLAPSE, html_to_text

logger = logging.getLogger(__name__)

_RE_ICAL_UNFOLD = re.compile(r"\r?\n[\t ]")
_RE_ICAL_COMPONENT = re.compile(r"(?i)^(BEGIN|END):\s*([\w-]+)\s*$")
_RE_ICAL_ESCAPE = re.compile(r"\\([nN,;\\])")
_RE_MAILTO = re.compile(r"(?i)mailto:")
_RE_NESTED_MAILTO = re.compile(r"(?i)(@[\w.-]+)<mailto:[^<>]*>")
_RE_BRACKETED_EMAIL = re.compile(r"<([^<>@]+@[^<>]+)>")  # one way to split at "@" keeps it linear
_LOCAL_PART_CHAR = r"[\w.!#$%&'*+/=?^`{|}~-]"  # RFC 5322 atext and the dot
_RE_BARE_EMAIL = re.compile(rf"(?<!{_LOCAL_PART_CHAR}){_LOCAL_PART_CHAR}+@[\w.-]+")


@functools.lru_cache(maxsize=32)
def _header_pattern(name: str) -> re.Pattern:
    """Compile and cache a regex for extracting a named RFC 2822 header."""
    return re.compile(
        rf"^{re.escape(name)}:[ \t]*([^\r\n]*(?:\r?\n[ \t][^\r\n]*)*)",
        re.IGNORECASE | re.MULTILINE,
    )


@functools.lru_cache(maxsize=16)
def _ical_pattern(name: str) -> re.Pattern:
    """Compile and cache a regex for one unfolded iCalendar line: parameters, whose quoted values may hold a colon, and value."""
    return re.compile(rf"^{re.escape(name)}(;(?:\"[^\"\n]*\"|[^\":\n])*)?:(.+)$", re.MULTILINE)


_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_GERMAN_MONTHS = {
    **dict(zip(("januar", "februar", "märz", "april", "mai", "juni"), _MONTHS[:6], strict=True)),
    **dict(zip(("juli", "august", "september", "oktober", "november", "dezember"), _MONTHS[6:], strict=True)),
}
_RE_GERMAN_DATE = re.compile(rf"(?i)\b(\d{{1,2}})\.\s*({'|'.join(_GERMAN_MONTHS)})\s+(\d{{4}})\b")
_RE_NUMERIC_DATE = re.compile(r"\b(\d{1,2})\.(0?[1-9]|1[0-2])\.(\d{4})\b")
_RE_DATE_FILLER = re.compile(r"(?i)\s(?:um|at)\s+(?=\d)|\bUhr\b")
_ZONE_OFFSETS = {"MEZ": "+0100", "MESZ": "+0200", "CET": "+0100", "CEST": "+0200"}
_RE_ZONE_NAME = re.compile(rf"\b(?:{'|'.join(_ZONE_OFFSETS)})\b")
_RE_ZONE_OFFSET = re.compile(r"\b(?:GMT|UTC)([+-])(\d{1,2})(?::?(\d{2}))?\b")
_RE_UNKNOWN_ZONE = re.compile(r"-0000\b")
_RE_MERIDIEM = re.compile(r"(?i)\b(\d{1,2})(:\d{2}(?::\d{2})?)\s*([ap])\.?m\b\.?")


def _rfc_date_input(value: str) -> str:
    """Rewrite German and 12-hour mail-client dates into a form the RFC 2822 parser reads correctly."""
    value = _RE_GERMAN_DATE.sub(lambda m: f"{m[1]} {_GERMAN_MONTHS[m[2].lower()]} {m[3]}", value)
    value = _RE_NUMERIC_DATE.sub(lambda m: f"{m[1]} {_MONTHS[int(m[2]) - 1]} {m[3]}", value)
    value = _RE_DATE_FILLER.sub(" ", value)
    value = _RE_ZONE_NAME.sub(lambda m: _ZONE_OFFSETS[m[0]], value)
    value = _RE_ZONE_OFFSET.sub(lambda m: f"{m[1]}{int(m[2]):02d}{m[3] or '00'}", value)
    return _RE_MERIDIEM.sub(lambda m: f"{int(m[1]) % 12 + (12 if m[3].lower() == 'p' else 0)}{m[2]}", value)


def normalize_date(value: str) -> str:
    """Normalize a date string to ISO 8601 format.

    Handles both ISO 8601 (from OLM XML) and RFC 2822 (from email headers).
    A value with a time zone becomes UTC; one without stays local time, without an offset. Returns "" if parsing fails.
    """
    if not value or not value.strip():
        return ""
    value = value.strip()
    # Already looks like ISO 8601 - normalize to UTC
    if re.match(r"\d{4}-\d{2}-\d{2}T", value):
        try:
            dt = datetime.fromisoformat(value)
            if dt.tzinfo is not None:
                dt = dt.astimezone(UTC)
            return dt.isoformat()
        except ValueError, OverflowError:
            logger.debug("Failed to parse ISO date: %s", value[:80])
            return ""
    # Try RFC 2822 (e.g. "Wed, 25 Jun 2025 10:52:47 +0200")
    try:
        dt = parsedate_to_datetime(_rfc_date_input(value))
        if dt.tzinfo is not None:
            dt = dt.astimezone(UTC)
        elif _RE_UNKNOWN_ZONE.search(value):
            dt = dt.replace(tzinfo=UTC)  # "-0000" is UTC from a sender that does not tell its own zone
        return dt.isoformat()
    except ValueError, TypeError, OverflowError:
        logger.debug("Failed to parse date: %s", value[:80])
        return ""


def parse_int(value: str, default: int = 0) -> int:
    """Safely parse an integer from a string; values SQLite cannot store count as invalid."""
    if not value or not value.strip():
        return default
    try:
        number = int(value.strip())
    except ValueError:
        return default
    return number if -(2**63) <= number < 2**63 else default


def _storable(value: str) -> str:
    """Replace lone surrogates, which some charsets decode to and UTF-8 cannot encode."""
    return value.encode("utf-8", errors="replace").decode("utf-8")


_MAX_CONTENT_HEADER_CHARS = 1000
_MAX_CONTENT_HEADER_PARAMETERS = 30
_CONTENT_PARAMETER_RE = re.compile(
    r"\b(boundary|charset|name|filename)\*?\s*=\s*(\"[^\"]{0,250}\"|[^\s;\"]{1,250})", re.IGNORECASE
)


class _BoundedHeaderPolicy(email.policy.EmailPolicy):
    """The default policy, with long Content headers cut to the parts in use: parsing them takes quadratic time."""

    def header_fetch_parse(self, name: str, value: Any) -> Any:
        long = len(value) > _MAX_CONTENT_HEADER_CHARS or value.count(";") > _MAX_CONTENT_HEADER_PARAMETERS
        if long and name.lower().startswith("content-"):
            parameters = {match[1].lower(): match[2] for match in _CONTENT_PARAMETER_RE.finditer(value)}
            value = "; ".join([value.split(";", 1)[0].strip()[:200], *(f"{key}={text}" for key, text in parameters.items())])
        return super().header_fetch_parse(name, value)


BOUNDED_HEADER_POLICY = _BoundedHeaderPolicy()


def extract_body_from_source(raw_source: str) -> tuple[str, str]:
    """Extract body text and HTML from raw RFC 2822 source.

    When OLM has no OPFMessageCopyBody/HTMLBody elements, the full email
    (headers + body) is in OPFMessageCopySource.  This function splits
    headers from body at the first blank line, then handles MIME multipart
    and Content-Transfer-Encoding.
    """
    try:
        msg = email.message_from_string(raw_source, policy=BOUNDED_HEADER_POLICY)
    except email.errors.MessageError:
        parts = raw_source.split("\n\n", 1)
        if len(parts) == 2:
            return parts[1].strip(), ""
        return "", ""

    body_text, body_html, calendar_text = _message_bodies(msg)

    # Append calendar details when both text/plain and text/calendar exist
    if calendar_text:
        body_text = f"{body_text}\n\n{calendar_text}" if body_text else calendar_text

    # Fallback for multipart emails with only calendar or attachment parts
    if not body_text and not body_html and msg.is_multipart():
        body_text = _multipart_fallback(msg)

    return body_text.strip(), body_html.strip()


def _message_bodies(message) -> tuple[str, str, str]:
    if message.is_multipart():
        return _multipart_bodies(message)
    body_text, body_html = _singlepart_bodies(message)
    return body_text, body_html, ""


def _multipart_fallback(message) -> str:
    content_types = {part.get_content_type() for part in message.walk() if not part.is_multipart()}
    if "text/calendar" in content_types:
        return "[Calendar meeting invitation]"
    return "[Attachment-only email]" if content_types else ""


def _unencoded_text(part) -> str | None:
    """Return the payload of an unencoded text part that already holds decoded non-ASCII text.

    ``get_content`` would re-encode such a ``str`` as raw-unicode-escape before decoding it with the part's charset.
    """
    transfer = str(part.get("content-transfer-encoding", "")).strip().casefold()
    if part.get_content_maintype() != "text" or transfer not in {"", "7bit", "8bit", "binary"}:
        return None
    payload = part.get_payload()
    if not isinstance(payload, str) or payload.isascii():
        return None
    try:
        payload.encode("utf-8")  # surrogates mean the part still holds undecoded bytes
    except UnicodeEncodeError:
        return None
    return payload


def _decoded_part(part) -> str:
    if (text := _unencoded_text(part)) is not None:
        return text
    payload = part.get_payload(decode=True) if part.get_content_maintype() == "text" else None
    return _storable(decode_text(payload, part.get_content_charset())) if isinstance(payload, bytes) else ""


def decode_text(content: bytes, declared: str | None = None) -> str:
    """Decode text in its declared charset if that fits, else as UTF-8, else as Windows Latin.

    UTF-8 with a few damaged bytes stays UTF-8; the damaged ones become replacement characters.
    """
    for charset in filter(None, (declared, "utf-8")):
        try:
            return content.decode(charset)
        except LookupError, ValueError:  # an unknown charset, or bytes that it does not allow
            continue
    lenient = content.decode("utf-8", errors="replace")
    damaged = lenient.count("\ufffd")
    intact = len(lenient) - len(lenient.encode("ascii", errors="ignore")) - damaged
    return lenient if intact > damaged else content.decode("cp1252", errors="replace")


_MAX_MIME_DEPTH = 40


def _multipart_bodies(message, depth: int = 0) -> tuple[str, str, str]:
    """Return the plain text, HTML, and calendar text of a message, without attached files and messages.

    The parts of ``multipart/alternative`` say the same, and ``multipart/related`` holds one document, so the first of
    each kind counts. Any other container is read as a sequence, because text can go on after an attachment.
    """
    children = message.get_payload() if message.is_multipart() and depth < _MAX_MIME_DEPTH else []
    sequence = message.get_content_type() not in {"multipart/alternative", "multipart/related"}
    bodies: list[tuple[str, str]] = []
    calendar = ""
    for child in children:
        text, html, child_calendar = _child_bodies(child, depth)
        calendar = calendar or child_calendar
        if (text or html) and not (sequence and bodies and child.get_filename()):  # a named text part is a file
            bodies.append((text, html))
    if sequence and len(bodies) > 1:
        return *_joined_bodies(bodies), calendar
    return next((text for text, _ in bodies if text), ""), next((html for _, html in bodies if html), ""), calendar


def _child_bodies(part, depth: int) -> tuple[str, str, str]:
    """Return the plain text, HTML, and calendar text of one part."""
    content_type = part.get_content_type()
    if content_type == "text/calendar":
        payload = _decoded_part(part)
        return "", "", _calendar_to_text(payload) if payload else ""
    if part.is_attachment():
        return "", "", ""
    if part.get_content_maintype() == "multipart":
        return _multipart_bodies(part, depth + 1)
    if content_type == "text/plain":
        return _decoded_part(part), "", ""
    return "", _decoded_part(part) if content_type == "text/html" else "", ""


def _without_repeated_version(bodies: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Merge a text part with a following HTML part of the same content, which belongs in an "alternative" container."""
    kept: list[tuple[str, str]] = []
    for text, html in bodies:
        previous = kept[-1] if kept else ("", "")
        if html and not text and previous[0] and not previous[1]:
            if "".join(previous[0].split()) == "".join(html_to_text(html, strip_quoted=False).split()):
                kept[-1] = (previous[0], html)
                continue
        kept.append((text, html))
    return kept


def _joined_bodies(bodies: list[tuple[str, str]]) -> tuple[str, str]:
    """Join consecutive parts; when some have HTML, both versions hold the complete message."""
    bodies = _without_repeated_version(bodies)
    texts = [text or html_to_text(html, strip_quoted=False) for text, html in bodies]
    if not any(html for _text, html in bodies):
        return "\n\n".join(texts), ""
    pages = [html or f"<div>{escape(text, quote=False).replace(chr(10), '<br>')}</div>" for text, html in bodies]
    has_text = any(text for text, _html in bodies)
    return "\n\n".join(texts) if has_text else "", "\n".join(pages)


def _singlepart_bodies(message) -> tuple[str, str]:
    payload = _decoded_part(message)
    if message.get_content_type() == "text/html":
        return "", payload
    if message.get_content_type() == "text/calendar":
        return _calendar_to_text(payload), ""
    return payload, ""


def ical_event_text(text: str) -> str:
    """Return the unfolded property lines of the first event plus the calendar's METHOD.

    Properties of other components (time zones, alarms, further events) are left out. A text without an event is
    returned unfolded as a whole.
    """
    unfolded = _RE_ICAL_UNFOLD.sub("", text)
    lines: list[str] = []
    components: list[str] = []
    event_seen = False
    for line in unfolded.splitlines():
        component = _RE_ICAL_COMPONENT.match(line)
        if component and component.group(1).upper() == "BEGIN":
            components.append(component.group(2).upper())
            event_seen = event_seen or components[-1] == "VEVENT"
        elif component:
            if components and components.pop() == "VEVENT":
                break
        elif components[-1:] == ["VEVENT"] or (components in ([], ["VCALENDAR"]) and line.upper().startswith("METHOD")):
            lines.append(line)
    return "\n".join(lines) if event_seen else "\n".join(unfolded.splitlines())


def _ical_line(event: str, name: str) -> tuple[str, str]:
    """Return the parameters and the unescaped value of one event property."""
    match = _ical_pattern(name).search(event)
    if not match:
        return "", ""
    value = _RE_ICAL_ESCAPE.sub(lambda m: "\n" if m[1] in "nN" else m[1], match[2])
    return match[1] or "", value.strip()


def _ical_time(event: str, name: str) -> str:
    """Return a time as written, with the time zone it is given in."""
    parameters, value = _ical_line(event, name)
    zone = re.search(r"(?i);TZID=\"?([^\";:]+)", parameters)
    return f"{value} ({zone[1].strip()})" if value and zone else value


def _calendar_to_text(ical_text: str) -> str:
    """Extract the readable properties of the first event in iCalendar content."""
    if not ical_text:
        return ""
    event = ical_event_text(ical_text)
    fields = (
        ("Meeting", _ical_line(event, "SUMMARY")[1]),
        ("Organizer", _RE_MAILTO.sub("", _ical_line(event, "ORGANIZER")[1])),
        ("Location", _ical_line(event, "LOCATION")[1]),
        ("Start", _ical_time(event, "DTSTART")),
        ("End", _ical_time(event, "DTEND")),
    )
    parts = [f"{label}: {value}" for label, value in fields if value]
    if description := _ical_line(event, "DESCRIPTION")[1]:
        parts.append(f"\n{description}")
    return "\n".join(parts) if parts else "[Calendar event]"


_MAX_ENCODED_WORDS = 2000


def decode_mime_words(value: str) -> str:
    if "=?" not in value:
        return value
    from email.header import decode_header

    # An encoded word ends with "?=". Text after the last one is literal; searched too, it would cost quadratic time.
    end = value.rfind("?=") + 2
    if end < 2 or value.count("=?") > _MAX_ENCODED_WORDS:
        return value
    try:
        parts = decode_header(value[:end])
    except email.errors.HeaderParseError:
        return value
    decoded: list[str] = []
    for part, charset in parts:
        if isinstance(part, bytes):
            # Unencoded runs come back as raw-unicode-escape bytes; a literal "\u" in them would read as an escape.
            unencoded = "latin-1" if "\\u" in value.lower() else "raw-unicode-escape"
            try:
                decoded.append(part.decode(charset or unencoded, errors="replace"))
            except LookupError, ValueError:
                decoded.append(part.decode("utf-8", errors="replace"))
        else:
            decoded.append(part)
    return _storable("".join(decoded) + value[end:])


def extract_header(source: str, header_name: str) -> str:
    """Extract a single header value from raw RFC 2822 source.

    Handles continuation lines (lines starting with whitespace).
    Only searches the header section (before the first blank line)
    to avoid false matches in the body.
    """
    # Limit search to header section only (before first blank line)
    blank_line = re.search(r"\n\n|\r\n\r\n", source)
    header_section = source[: blank_line.start()] if blank_line else source

    match = _header_pattern(header_name).search(header_section)
    if not match:
        return ""
    value = match.group(1).strip()
    # Collapse continuation whitespace
    value = _RE_WHITESPACE_COLLAPSE.sub(" ", value)
    return value


def _strip_mailto(raw: str) -> str:
    """Drop the ``<mailto:...>`` link Outlook appends to an address, and bare ``mailto:`` prefixes."""
    return _RE_MAILTO.sub("", _RE_NESTED_MAILTO.sub(r"\1", raw))


def _clean_address(address: str) -> str:
    """Strip the quotes and sentence punctuation around an address."""
    return address.strip("'\" ").rstrip(".'")


def extract_email_from_header(source: str, header_name: str) -> str:
    """Extract the email address from a From/To header like 'Name <email>'."""
    raw = extract_header(source, header_name)
    if not raw:
        return ""
    # HTML-encoded angle brackets from OLM: &lt; and &gt;
    raw = _strip_mailto(raw.replace("&lt;", "<").replace("&gt;", ">"))
    match = _RE_BRACKETED_EMAIL.search(raw)
    if match:
        return _clean_address(match.group(1))
    # Bare email
    match = _RE_BARE_EMAIL.search(raw)
    return _clean_address(match.group(0)) if match else raw


def extract_name_from_header(source: str, header_name: str) -> str:
    """Extract the display name from a header like ``"Name" <email>``."""
    raw = extract_header(source, header_name)
    if not raw:
        return ""
    raw = raw.replace("&lt;", "<").replace("&gt;", ">")
    # Try Python's email.utils first - handles escaped quotes, RFC 2822 names
    try:
        from email.utils import parseaddr

        name, _addr = parseaddr(raw)
        if name:
            return name
    except ValueError, TypeError:
        logger.debug("parseaddr failed for header: %s", raw[:100], exc_info=True)
    # Unquoted Name <email>
    match = re.search(r"^([^<]+)<", raw)
    if match:
        return match.group(1).strip().strip('"')
    return ""


def parse_address_list(raw: str) -> list[str]:
    """Parse a comma/semicolon-separated list of addresses into email strings.

    Handles quoted display names (e.g. ``"Last, First" <user@example.com>``)
    by splitting only on commas/semicolons that are outside of double quotes.
    """
    raw = _strip_mailto(raw.replace("&lt;", "<").replace("&gt;", ">"))
    # Outlook uses both commas and semicolons as separators
    raw = raw.replace(";", ",")

    # Split on commas outside of double quotes to preserve
    # display names like "Last, First" <user@example.com>
    parts: list[str] = []
    current: list[str] = []
    in_quotes = False
    for ch in raw:
        if ch == '"':
            in_quotes = not in_quotes
            current.append(ch)
        elif ch == "," and not in_quotes:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    parts.append("".join(current))

    addresses: list[str] = []
    for part in parts:
        part = part.strip()
        match = _RE_BRACKETED_EMAIL.search(part)
        if match:
            addresses.append(_clean_address(match.group(1)))
        else:
            match = _RE_BARE_EMAIL.search(part)
            if match:
                addresses.append(_clean_address(match.group(0)))
    return addresses


def extract_identity_addresses(addresses: list[str]) -> list[str]:
    """Return unique normalized mailbox identities from parsed header values."""
    identities: list[str] = []
    for raw in addresses:
        for address in parse_address_list(raw):
            normalized = address.strip().lower()
            if normalized and normalized not in identities:
                identities.append(normalized)
    return identities
