"""Pure boundary detection for durable email body text."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator

from .email_quote_parsing import FORWARD_INTROS, FORWARD_SEPARATOR_LABELS, WROTE_MARKERS, is_forward_separator, is_wrote_line

_SENT_FROM_DEVICES = (
    "iphone",
    "ipad",
    "samsung",
    "outlook",
    "galaxy",
    "pixel",
    "android",
    "huawei",
    "blackberry",
)
_CLOSING_PHRASES = frozenset(
    phrase.casefold()  # turns "ß" into "ss", as in the compared line
    for phrase in (
        "best regards",
        "kind regards",
        "regards",
        "mit freundlichen grußen",
        "mit freundlichen grüßen",
        "mit freundlichen grussen",
        "mit freundlichen grüssen",
        "cheers",
        "thanks",
        "thank you",
        "viele grusse",
        "viele grüße",
        "liebe grusse",
        "liebe grüße",
        "sincerely",
        "best wishes",
        "warm regards",
        "cordialement",
        "atentamente",
        "cordiali saluti",
        "atenciosamente",
        "med vanliga halsningar",
        "med vänliga hälsningar",
        "med venlig hilsen",
        "z powazaniem",
        "z poważaniem",
    )
)


# Lines that mark the text below a closing phrase as content: list items, postscripts and "label: value" lines.
_RE_CONTENT_LINE = re.compile(r"(?:[-*•–]|\d{1,2}[.)])\s|(?:PS|P\.S\.|Nachtrag)(?![\w])|[^\s:][^:]{0,30}:\s+\S")
_RE_HEADER_LINE = re.compile(r"\*?[^\W\d_][\w .\-]{0,25}\*?\s*:(?:\s|$)")
_RE_CONTACT_LINE = re.compile(r"(?i)(?:tel|telefon|phone|mobil|mobile|fax|e-?mail|mail|web|[tmf])\.?\s*:")
# Uncapitalized words that also occur in names of companies, departments, and streets.
_CONNECTING_WORDS = frozenset(
    [
        "am",
        "an",
        "and",
        "at",
        "auf",
        "bei",
        "by",
        "da",
        "das",
        "de",
        "del",
        "den",
        "der",
        "des",
        "di",
        "die",
        "du",
        "e",
        "et",
        "for",
        "für",
        "i",
        "im",
        "in",
        "la",
        "le",
        "les",
        "of",
        "on",
        "part",
        "the",
        "und",
        "van",
        "vom",
        "von",
        "y",
        "zu",
        "zum",
        "zur",
    ]
)
_DEVICE_FOOTERS = (
    *(f"sent from my {device}" for device in _SENT_FROM_DEVICES),
    "get outlook for ios",
    "get outlook for android",
)


def _line_spans(text: str) -> Iterator[tuple[int, int, str]]:
    """Yield each line with its start and end character offsets."""
    offset = 0
    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        yield offset, offset + len(content), content
        offset += len(line)


def _find_line(text: str, predicate: Callable[[str], bool]) -> tuple[int, int] | None:
    """Return the bounds of the first line accepted by *predicate*."""
    for start, end, line in _line_spans(text):
        if predicate(line):
            return start, end
    return None


def _find_last_line(text: str, predicate: Callable[[str], bool]) -> tuple[int, int] | None:
    """Return the bounds of the last line accepted by *predicate*."""
    return next(((start, end) for start, end, line in reversed(list(_line_spans(text))) if predicate(line)), None)


def find_wrote_line(text: str) -> tuple[int, int] | None:
    """Return the bounds of the first reply-attribution line, including headers wrapped over two lines."""
    spans = list(_line_spans(text))
    for index, (start, end, line) in enumerate(spans):
        below = [span[2] for span in spans[index + 1 : index + 4]]
        next_line = below[0] if below else ""
        if not next_line.strip():  # a quote may follow after blank lines, a wrapped header line may not
            next_line = next((value for value in below if value.strip()), "")
            next_line = next_line if next_line.lstrip().startswith((">", *'"\u201e\u201c\u00bb\u00ab')) else ""
        if is_wrote_line(line, markers=WROTE_MARKERS, next_line=next_line):
            return start, end
    return None


def _is_forward_separator(line: str) -> bool:
    """Recognize localized forwarded-message separators bounded by dashes."""
    return is_forward_separator(line, min_dash_count=3, labels=FORWARD_SEPARATOR_LABELS)


def forward_boundary(text: str) -> int | None:
    """Return the offset where forwarded or original-message content begins."""
    spans = list(_line_spans(text))
    for index, (start, _end, line) in enumerate(spans):
        stripped = line.strip()
        if is_forward_separator(line, min_dash_count=2) or stripped.casefold().startswith(FORWARD_INTROS):
            return start
        if len(stripped) >= 10 and not stripped.strip("_"):
            below = next((spans[i][2].strip() for i in range(index + 1, len(spans)) if spans[i][2].strip()), "")
            if below.casefold().startswith(("from:", "von:")):
                return start
    return None


def strip_signature(body: str) -> tuple[str, bool]:
    """Strip the sender's signature, leaving any forwarded content below it untouched."""
    boundary = forward_boundary(body)
    if boundary is None:
        return _strip_own_signature(body)
    head, had_signature = _strip_own_signature(body[:boundary])
    if not had_signature:
        return body, False
    return f"{head}\n\n{body[boundary:]}", True


def _strip_own_signature(body: str) -> tuple[str, bool]:
    """Detect and strip an email signature from body text."""
    if not body:
        return body, False

    for stripper in (_separator_signature, _device_signature, _closing_signature):
        if stripped := stripper(body):
            return stripped, True

    return body, False


def _separator_signature(body: str) -> str:
    """Return body text before the last compact signature separator."""
    match = _find_last_line(body, lambda line: line in {"--", "-- "})
    if not match:
        return ""
    start, end = match
    before = body[:start].rstrip()
    tail = body[end:].strip()
    if body[start:end] == "-- ":
        return before if before and tail.count("\n") < 15 else ""
    return before if before and _is_signature_tail(tail) else ""


def _is_signature_tail(tail: str) -> bool:
    """Accept a bare ``--`` tail only when it is short and has no sentence-like line."""
    lines = [line.strip() for line in tail.splitlines() if line.strip()]
    return len(lines) <= 6 and all(len(line) <= 80 and not _is_sentence_like(line) for line in lines)


def _is_sentence_like(line: str) -> bool:
    """Return whether a line reads as a sentence: closed by punctuation, or mostly uncapitalized, which names are not."""
    words = line.split()
    if len(words) >= 3 and line.endswith((".", "!", "?")):
        return True
    telling = [word for word in words if word not in _CONNECTING_WORDS]
    plain = sum(word.isalpha() and word.islower() for word in telling)
    return len(words) >= 4 and plain >= 2 and plain * 2 > len(telling)


def is_device_footer(line: str) -> bool:
    return line.casefold().startswith(_DEVICE_FOOTERS)


def _device_signature(body: str) -> str:
    """Return body text without device footers, keeping what was written below them."""
    match = _find_line(body, is_device_footer)
    if not match:
        return ""
    before = body[: match[0]].rstrip()
    below = body[match[1] :].strip("\r\n")
    if starts_quoted_history(below):
        return before
    kept = "\n".join(line for line in below.split("\n") if not is_device_footer(line)).strip("\r\n").rstrip()
    return f"{before}\n\n{kept}".strip() if kept else before


def starts_quoted_history(text: str) -> bool:
    """Return whether the text begins with a quoted or forwarded message."""
    lines = text.lstrip().split("\n")
    first = lines[0].strip()
    if first.startswith(">"):
        return not is_interleaved_reply(lines)
    if _answers_below_header(lines[1:]) is not None:
        return False
    if first.casefold().startswith(("from:", "von:")) or (len(first) >= 10 and not first.strip("_-")):
        return True
    wrote = find_wrote_line("\n".join(lines[:4]))
    if wrote and wrote[0] == 0:
        return not is_interleaved_reply(lines[1:])
    return _is_forward_separator(first)


def _closing_signature(body: str) -> str:
    """Return body text before a short closing-and-signature block."""
    match = _find_last_line(body, lambda line: line.strip().removesuffix(",").casefold() in _CLOSING_PHRASES)
    if not match:
        return ""
    tail = [line.strip() for line in body[match[1] :].splitlines() if line.strip()]
    if len(tail) > 8 or any(_is_sentence_like(line) or _is_content_line(line) for line in tail):
        return ""
    if _is_thanks_before_content(body[match[0] :], tail):
        return ""
    return body[: match[0]].rstrip()


def _is_content_line(line: str) -> bool:
    return bool(_RE_CONTENT_LINE.match(line)) and not _RE_CONTACT_LINE.match(line)


def _is_thanks_before_content(closing_and_tail: str, tail: list[str]) -> bool:
    """A bare "Thanks" set off by a blank line closes the mail only when nothing but a name follows."""
    lines = closing_and_tail.splitlines()
    if lines[0].strip().casefold() not in {"thanks", "thank you"} or len(lines) < 2 or lines[1].strip():
        return False
    return len(tail) > 1 or any(len(line.split()) > 3 or line[0].islower() for line in tail)


def is_interleaved_reply(lines: list[str]) -> bool:
    """Return whether unquoted text follows ">" quoted lines, as in answers written between the quotes."""
    quoted_seen = False
    for line in lines:
        if line.lstrip().startswith(">"):
            quoted_seen = True
        elif quoted_seen and line.strip():
            return True
    return False


def _unquoted(lines: list[str]) -> list[str]:
    return [line for line in lines if not line.lstrip().startswith(">")]


def _answers_below_header(lines: list[str]) -> list[str] | None:
    """Return the unquoted lines below a mail header when the message under it is quoted with ">".

    An Outlook history is not quoted itself, but may quote older mail; its own lines are no answers.
    """
    first_quote = next((index for index, line in enumerate(lines) if line.lstrip().startswith(">")), None)
    if first_quote is None or any(line.strip() and not _RE_HEADER_LINE.match(line) for line in lines[:first_quote]):
        return None
    return _unquoted(lines[first_quote:]) if is_interleaved_reply(lines[first_quote:]) else None


def _strip_interleaved_quotes(body: str, match: tuple[int, int] | None, *, header: bool) -> tuple[str, int] | None:
    """Drop only the attribution or header and the quoted lines when answers are written between the quotes."""
    if not match:
        return None
    attribution, *rest = body[match[0] :].split("\n")
    if not header and rest and not attribution.rstrip().endswith(":") and rest[0].rstrip().endswith(":"):
        rest = rest[1:]  # second half of a wrapped attribution
    answers = _answers_below_header(rest) if header else _unquoted(rest) if is_interleaved_reply(rest) else None
    if answers is None:
        return None
    original = "\n".join([body[: match[0]].rstrip(), "", *answers]).strip()
    return original, body[match[0] :].count("\n") + 1 - len(answers)


def strip_quoted_content(body: str, email_type: str = "original") -> tuple[str, int]:
    """Strip clearly quoted reply content from a body; forwards keep what they forward."""
    if not body or email_type in ("original", "forward"):
        return body, 0

    separator = _find_line(body, _is_forward_separator)
    if result := _strip_interleaved_quotes(body, separator, header=True) or _strip_at_match(body, separator):
        return result
    wrote = find_wrote_line(body)
    if result := _strip_interleaved_quotes(body, wrote, header=False) or _strip_at_match(body, wrote):
        return result
    return _strip_trailing_quoted_block(body)


def _strip_at_match(body: str, match: tuple[int, int] | None) -> tuple[str, int] | None:
    """Trim text at a detected reply or forwarding boundary."""
    if not match:
        return None
    original = body[: match[0]].rstrip()
    return (original, body[match[0] :].count("\n") + 1) if original else None


def _strip_trailing_quoted_block(body: str) -> tuple[str, int]:
    """Strip a trailing quoted block when it is clearly distinct from the body."""
    lines = body.split("\n")
    last_non_quoted = _last_authored_line(lines)
    tail_lines = lines[last_non_quoted + 1 :]
    quoted_count = sum(1 for line in tail_lines if line.strip())
    tail_start = len(lines) - quoted_count
    tail_has_separator = tail_start > 0 and not lines[tail_start - 1].strip()
    if quoted_count >= 3 or (quoted_count >= 1 and tail_has_separator):
        original = "\n".join(lines[: last_non_quoted + 1]).rstrip()
        if original:
            return original, quoted_count
    return body, 0


def _last_authored_line(lines: list[str]) -> int:
    """Find the final line likely authored by the current sender."""
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].strip() and not lines[index].lstrip().startswith(">"):
            return index
    return len(lines) - 1
