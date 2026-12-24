"""Extract action items and decisions from email threads."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

# ── Action Item Patterns ──────────────────────────────────────

# A captured sentence ends at a line or sentence end; the dots of a date such as 15.03. do not end it.
_END = r"(?:[!?\n]|\.(?!\d)|$)"


def _trigger(words: str, between: str = r"\s+") -> re.Pattern[str]:
    """Match whole trigger words followed by the text they introduce."""
    return re.compile(rf"\b(?:{words})\b{between}(.{{10,80}}?){_END}", re.IGNORECASE)


_ACTION_PATTERNS = [
    # Direct requests
    _trigger(r"please|pls|kindly"),
    _trigger(r"bitte"),
    _trigger(r"need to|needs to|have to|has to"),
    _trigger(r"wir\s+müssen|du\s+musst|sie\s+müssen|bitte\s+um"),
    _trigger(r"can you|could you|would you"),
    _trigger(r"kannst du|könntest du|können sie"),
    # Self-commitments
    _trigger(r"I(?:'ll| will| am going to)"),
    _trigger(r"ich\s+werde|wir\s+werden"),
    # Explicit markers
    _trigger(r"action required|action item|todo|to do|follow up|follow-up", r"[:\s]+"),
    _trigger(r"maßnahme|aufgabe|to-do|erledigen|nachfassen", r"[:\s]+"),
    # Deadline patterns
    _trigger(r"by|before|deadline|due(?:\s+date)?", r"[:\s]+"),
    _trigger(r"bis|frist|spätestens|fällig(?:keit)?", r"[:\s]+"),
]

_DEADLINE_RE = re.compile(
    r"\b(?:by|before|deadline|due(?:\s+date)?|bis|spätestens|frist)\b[:\s]*"
    r"(?:(?:zum|zur|spätestens|am|den|dem)\s+)*"
    r"(\d{1,2}\.\d{1,2}(?:\.\d{2,4})?|\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?|"
    r"\w+day|(?:montag|dienstag|mittwoch|donnerstag|freitag|samstag|sonnabend|sonntag|"
    r"end of (?:week|month|day)|tomorrow|ASAP|EOD|EOW|EOM|heute|morgen|übermorgen|ende der woche|ende des monats)\b)",
    re.IGNORECASE,
)

# A negation before the trigger, with no clause boundary in between, turns a match into its opposite.
_CLAUSE_BOUNDARY_RE = re.compile(r"[.!?;:,\n]|\b(?:and|but|und|aber|sondern|jedoch)\b", re.IGNORECASE)
_NEGATION_RE = re.compile(r"\b(?:not|no|never|cannot|nicht|nie|niemals|kein\w*)\b|n['’]t\b", re.IGNORECASE)

_URGENCY_WORDS = frozenset(
    {
        "asap",
        "urgent",
        "urgently",
        "immediately",
        "critical",
        "high priority",
        "time-sensitive",
        "deadline",
        "dringend",
        "sofort",
        "zeitkritisch",
        "eilig",
    }
)


# Whole words, with German endings ("dringende"), and not in "non-critical" or "nicht dringend".
_URGENCY_RE = re.compile(
    rf"(?<!non-)(?<!not )(?<!nicht )\b(?:{'|'.join(sorted(_URGENCY_WORDS))})(?:ig)?(?:st)?(?:e[mnrs]?)?\b", re.IGNORECASE
)

# ── Decision Patterns ────────────────────────────────────────

_DECISION_PATTERNS = [
    _trigger(r"we decided|we've decided|it was decided", r"\s+(?:to\s+)?"),
    _trigger(r"wir\s+haben\s+entschieden|es\s+wurde\s+entschieden", r"\s+(?:zu\s+)?"),
    _trigger(r"agreed to|have agreed|agreement to"),
    _trigger(r"wir\s+haben\s+vereinbart|vereinbart\s+wurde"),
    _trigger(r"confirmed that|confirming that"),
    _trigger(r"bestätigt(?:\s+wurde)?|wir\s+bestätigen"),
    _trigger(r"approved|approval for"),
    _trigger(r"genehmigt|freigegeben"),
    _trigger(r"will proceed with|proceeding with|going ahead with"),
    _trigger(r"wir\s+werden\s+fortfahren\s+mit|wir\s+gehen\s+weiter\s+mit"),
    _trigger(r"go ahead with|let's go with|let us go with"),
    _trigger(r"wir\s+gehen\s+mit|lasst\s+uns\s+mit"),
    _trigger(r"final decision|the decision is"),
    _trigger(r"die\s+entscheidung\s+ist|endgültig\s+entschieden"),
]


def _is_negated(text: str, start: int) -> bool:
    """Report whether a negation precedes the trigger at ``start`` within its clause."""
    clause = _CLAUSE_BOUNDARY_RE.split(text[max(0, start - 200) : start])[-1]
    return _NEGATION_RE.search(clause) is not None


def _iter_unique_pattern_matches(patterns: Sequence[re.Pattern[str]], text: str) -> Iterator[tuple[re.Match[str], str]]:
    """Yield valid, unique captures in pattern order, then match order."""
    seen_texts: set[str] = set()
    for pattern in patterns:
        for match in pattern.finditer(text):
            captured_text = match.group(1).strip()
            if len(captured_text) < 5 or _is_negated(text, match.start()):
                continue

            normalized_text = captured_text.lower()
            if normalized_text in seen_texts:
                continue
            seen_texts.add(normalized_text)
            yield match, captured_text


@dataclass
class ActionItem:
    """An extracted action item from email text."""

    text: str
    assignee: str = ""
    deadline: str = ""
    is_urgent: bool = False
    source_uid: str = ""


@dataclass
class Decision:
    """An extracted decision from email text."""

    text: str
    made_by: str = ""
    date: str = ""
    source_uid: str = ""


class ThreadAnalyzer:
    """Extract structured intelligence from email threads."""

    def extract_action_items(self, text: str, sender: str = "", source_uid: str = "") -> list[ActionItem]:
        """Extract action items from email text.

        Args:
            text: Email body text.
            sender: Sender name/email for assignee detection.
            source_uid: UID of the source email.

        Returns:
            List of ActionItem objects.
        """
        if not text:
            return []

        items: list[ActionItem] = []
        for match, action_text in _iter_unique_pattern_matches(_ACTION_PATTERNS, text):
            # Detect deadline
            deadline = ""
            dl_match = _DEADLINE_RE.search(match.group(0))  # with the trigger, which may be the word "deadline" itself
            if dl_match:
                deadline = dl_match.group(1).strip()

            # Detect urgency - check the action item text, not the full body
            is_urgent = _URGENCY_RE.search(action_text) is not None

            # Assignee: if "I'll" pattern, assignee is sender
            assignee = ""
            full_match = match.group(0).lower()
            if any(p in full_match for p in ["i'll", "i will", "i am going to"]):
                assignee = sender

            items.append(
                ActionItem(
                    text=action_text,
                    assignee=assignee,
                    deadline=deadline,
                    is_urgent=is_urgent,
                    source_uid=source_uid,
                )
            )

        return items

    def extract_decisions(self, text: str, sender: str = "", date: str = "", source_uid: str = "") -> list[Decision]:
        """Extract decisions from email text.

        Args:
            text: Email body text.
            sender: Who made the decision.
            date: Date of the email.
            source_uid: UID of the source email.

        Returns:
            List of Decision objects.
        """
        if not text:
            return []

        decisions: list[Decision] = []
        for _, decision_text in _iter_unique_pattern_matches(_DECISION_PATTERNS, text):
            decisions.append(
                Decision(
                    text=decision_text,
                    made_by=sender,
                    date=date,
                    source_uid=source_uid,
                )
            )

        return decisions
