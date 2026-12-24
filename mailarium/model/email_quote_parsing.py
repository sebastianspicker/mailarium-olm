"""Shared recognition rules for quoted email replies and forwards."""

from __future__ import annotations

import re

_RE_ATTRIBUTION_EVIDENCE = re.compile(r"(?i)\d:\d\d|\d\s*uhr\b|[@<]")
# Attributions that name the sender after the verb ("schrieb Anna"); the others end with the verb.
_NAME_FOLLOWS_MARKERS = frozenset({" schrieb", " schreef", " skrev", " napisał", " napisal"})
_HONORIFICS = frozenset({"frau", "herr", "herrn", "mr", "mrs", "ms"})  # a sentence names people so, a mail header does not
_OPENING_QUOTES = ('"', "'", "\u201e", "\u201c", "\u201a", "\u2018", "\u00bb", "\u00ab")
_NAME_PARTICLES = frozenset({"von", "van", "de", "der", "den", "du", "da", "di", "le", "la", "zu", "und", "and"})
_MAX_NAME_WORDS = 8

FORWARD_INTROS = ("begin forwarded message", "anfang der weitergeleiteten nachricht")
FORWARD_SEPARATOR_LABELS = frozenset(
    {
        "original message",
        "forwarded message",
        "ursprungliche nachricht",
        "ursprüngliche nachricht",
        "weitergeleitete nachricht",
        "message d'origine",
        "message transferee",
        "message transférée",
        "mensaje original",
        "mensaje reenviado",
        "oorspronkelijk bericht",
        "doorgestuurd bericht",
        "messaggio originale",
        "messaggio inoltrato",
        "mensagem original",
        "mensagem encaminhada",
        "ursprungligt meddelande",
        "vidarebefordrat meddelande",
        "oprindelig meddelelse",
        "videresendt meddelelse",
        "oryginalna wiadomosc",
        "oryginalna wiadomość",
        "przekazana wiadomosc",
        "przekazana wiadomość",
    }
)
WROTE_MARKERS = (
    ("on ", " wrote"),
    ("am ", " schrieb"),
    ("le ", " a écrit"),
    ("le ", " a ecrit"),
    ("el ", " escribió"),
    ("el ", " escribio"),
    ("op ", " schreef"),
    ("il ", " ha scritto"),
    ("em ", " escreveu"),
    ("den ", " skrev"),
    ("w dniu ", " napisał"),
    ("w dniu ", " napisal"),
)


def is_forward_separator(
    line: str,
    *,
    min_dash_count: int,
    labels: frozenset[str] = FORWARD_SEPARATOR_LABELS,
) -> bool:
    """Return whether a line is a localized forwarded-message separator."""
    stripped = line.strip()
    leading = len(stripped) - len(stripped.lstrip("-"))
    trailing = len(stripped) - len(stripped.rstrip("-"))
    return (
        leading >= min_dash_count
        and trailing >= min_dash_count
        and stripped[leading : len(stripped) - trailing].strip().casefold() in labels
    )


def _is_attribution(line: str, markers: tuple[tuple[str, str], ...], *, quote_follows: bool) -> bool:
    """Require a time or address (a date is enough above a quote), and nothing but a sender after the verb."""
    if not (_RE_ATTRIBUTION_EVIDENCE.search(line) or (quote_follows and any(ch.isdigit() for ch in line))):
        return False
    lowered = line.casefold()
    for prefix, marker in markers:
        position = lowered.rfind(marker)
        if lowered.startswith(prefix) and position >= len(prefix):
            tail = line[position + len(marker) :].strip()
            if tail in ("", "(a)") or (marker in _NAME_FOLLOWS_MARKERS and _is_sender(tail, quote_follows=quote_follows)):
                return True
    return False


def _is_sender(tail: str, *, quote_follows: bool) -> bool:
    """Return whether the text reads as a name or address rather than the rest of a sentence."""
    if "@" in tail or "<" in tail:
        return True
    words = tail.removeprefix("(a)").split()
    if words and not quote_follows and words[0].rstrip(".").casefold() in _HONORIFICS:
        return False
    return len(words) <= _MAX_NAME_WORDS and all(word in _NAME_PARTICLES or not word[0].islower() for word in words)


def is_wrote_line(line: str, *, markers: tuple[tuple[str, str], ...] = WROTE_MARKERS, next_line: str = "") -> bool:
    """Return whether a line (alone or joined with the next one) is a localized reply-attribution ending in a colon."""
    head = line.rstrip()
    below = next_line.strip()
    quote_follows = below.startswith(">")
    if below.startswith(_OPENING_QUOTES) and head.endswith(":") and not any(ch in "@<" for ch in head):
        return False  # a report of what somebody wrote, with the words in quotation marks
    # A wrapped header line carries a date or address and does not end a sentence.
    joinable = (
        below and not quote_follows and not head.endswith((".", "!", "?")) and any(ch.isdigit() or ch in "@<" for ch in head)
    )
    for candidate in (line, f"{head} {below}" if joinable else ""):
        stripped = candidate.rstrip()
        if stripped.endswith(":") and _is_attribution(stripped.removesuffix(":").rstrip(), markers, quote_follows=quote_follows):
            return True
    return False
