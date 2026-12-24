"""Near-duplicate email detection using character n-gram Jaccard similarity."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Iterable, Iterator
from itertools import chain, combinations, islice
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase


_DEFAULT_THRESHOLD = 0.85
_NGRAM_SIZE = 3
# Above this many messages in one subject group only identical bodies are matched: the n-gram sets
# of a group are held in memory together and its candidate pairs grow with the square of its size.
_MAX_COMPARED_GROUP = 2000


def _normalized(text: str) -> str:
    """Fold case and whitespace before bodies are compared."""
    return re.sub(r"\s+", " ", text.lower().strip())


def _char_ngrams(text: str, n: int = _NGRAM_SIZE) -> set[str]:
    """Extract character n-grams from text."""
    cleaned = _normalized(text)
    if len(cleaned) < n:
        return {cleaned} if cleaned else set()
    return {cleaned[i : i + n] for i in range(len(cleaned) - n + 1)}


def _build_ngram_cache(emails: list[tuple[str, str]]) -> list[tuple[str, str, set[str]]]:
    """Build the comparable-body cache for one subject group."""
    return [(uid, body, _char_ngrams(body)) for uid, body in emails]


def _identical_pairs(emails: list[tuple[str, str]], digests: list[bytes], base_subject: str, limit: int) -> list[dict[str, Any]]:
    """Return pairs whose normalized bodies are the same, without comparing n-grams."""
    by_digest: dict[bytes, list[str]] = {}
    for (uid, _body), digest in zip(emails, digests, strict=True):
        by_digest.setdefault(digest, []).append(uid)
    pairs = chain.from_iterable(combinations(uids, 2) for uids in by_digest.values())
    return [{"uid_a": a, "uid_b": b, "similarity": 1.0, "subject": base_subject} for a, b in islice(pairs, max(limit, 0))]


def _bit_masks(ngram_cache: list[tuple[str, str, set[str]]]) -> list[int]:
    """Encode each n-gram set as the bits of one integer, so that an overlap is one AND and one count."""
    positions: dict[str, int] = {}
    for _uid, _body, ngrams in ngram_cache:
        for ngram in ngrams:
            positions.setdefault(ngram, len(positions))
    masks = []
    for _uid, _body, ngrams in ngram_cache:
        bits = bytearray(len(positions) // 8 + 1)
        for ngram in ngrams:
            position = positions[ngram]
            bits[position >> 3] |= 1 << (position & 7)
        masks.append(int.from_bytes(bits, "little"))
    return masks


def _find_matching_pairs(
    ngram_cache: list[tuple[str, str, set[str]]],
    base_subject: str,
    threshold: float,
    limit: int,
    digests: list[bytes] | None = None,
) -> list[dict[str, Any]]:
    """Return matching pairs from one subject group, in input pair order; ``digests`` skips identical bodies."""
    duplicates: list[dict[str, Any]] = []
    if limit <= 0 or threshold > 1:
        return duplicates
    candidate_rows: Iterable[tuple[int, Iterable[int]]]
    if threshold <= 0 or not math.isfinite(threshold):
        candidate_rows = ((i, range(i + 1, len(ngram_cache))) for i in range(len(ngram_cache)))
    else:
        candidate_rows = _overlap_candidate_rows(ngram_cache, threshold)

    masks = _bit_masks(ngram_cache)
    sizes = [len(item[2]) for item in ngram_cache]
    for i, candidate_indexes in candidate_rows:
        for j in candidate_indexes:
            common = (masks[i] & masks[j]).bit_count()
            similarity = common / (sizes[i] + sizes[j] - common)
            if similarity < threshold or (digests is not None and digests[i] == digests[j]):
                continue
            duplicates.append(
                {
                    "uid_a": ngram_cache[i][0],
                    "uid_b": ngram_cache[j][0],
                    "similarity": round(similarity, 4),
                    "subject": base_subject,
                }
            )
            if len(duplicates) >= limit:
                return duplicates

    return duplicates


def _can_reach_jaccard(size_a: int, size_b: int, overlap: int, threshold: float) -> bool:
    """Return whether pair cardinalities and overlap can meet the cutoff."""
    if size_a == 0 or size_b == 0:
        return size_a == size_b
    union = size_a + size_b - overlap
    return overlap / union >= threshold


def _prefixes(ngram_cache: list[tuple[str, str, set[str]]], threshold: float) -> list[list[str]]:
    """Return each row's rarest `|A| - ceil(t*|A|) + 1` n-grams (exact Jaccard prefix filter)."""
    freq: dict[str, int] = {}
    for _uid, _body, ngrams in ngram_cache:
        for ngram in ngrams:
            freq[ngram] = freq.get(ngram, 0) + 1
    prefixes = []
    for _uid, _body, ngrams in ngram_cache:
        # The epsilon only lengthens the prefix, which stays exact.
        length = len(ngrams) - math.ceil(threshold * len(ngrams) - 1e-9) + 1
        prefixes.append(sorted(ngrams, key=lambda g: (freq[g], g))[:length])
    return prefixes


def _overlap_candidate_rows(
    ngram_cache: list[tuple[str, str, set[str]]], threshold: float
) -> Iterator[tuple[int, Iterable[int]]]:
    """Yield later indexes sharing a rare prefix n-gram and viable in size, one row at a time."""
    prefixes = _prefixes(ngram_cache, threshold)
    postings: dict[str, list[int]] = {}
    for index, prefix in enumerate(prefixes):
        for ngram in prefix:
            postings.setdefault(ngram, []).append(index)
    sizes = [len(item[2]) for item in ngram_cache]
    for index, prefix in enumerate(prefixes):
        size_a = sizes[index]
        if size_a == 0:
            yield index, (other for other in range(index + 1, len(sizes)) if sizes[other] == 0)
            continue
        candidates = {other for ngram in prefix for other in postings[ngram] if other > index}
        yield (
            index,
            sorted(
                other for other in candidates if _can_reach_jaccard(size_a, sizes[other], min(size_a, sizes[other]), threshold)
            ),
        )


class DuplicateDetector:
    """Detect near-duplicate emails using character n-gram Jaccard similarity.

    Groups emails by base subject (stripped of Re:/Fwd: prefixes), then
    compares body text within groups to find duplicates.
    """

    def __init__(self, db: ArchiveDatabase, threshold: float = _DEFAULT_THRESHOLD):
        """Bind the email store and similarity cutoff used for duplicate candidates."""
        self.db = db
        self.threshold = threshold
        self.not_fully_compared: list[dict[str, Any]] = []

    def find_duplicates(self, limit: int = 50) -> list[dict[str, Any]]:
        """Find near-duplicate email pairs.

        Args:
            limit: Maximum number of duplicate pairs to return.

        Returns:
            List of dicts: {uid_a, uid_b, similarity, subject}. Subject groups too large to
            compare in full are listed in ``not_fully_compared``.
        """
        self.not_fully_compared = []
        duplicates: list[dict[str, Any]] = []
        groups = self.db.queries.emails_by_base_subject(min_group_size=2)

        for base_subject, emails in groups:
            if len(duplicates) >= limit:
                break

            duplicates.extend(self._group_duplicates(base_subject, emails, limit - len(duplicates)))

        return duplicates[:limit]

    def _group_duplicates(self, base_subject: str, emails: list[tuple[str, str]], limit: int) -> list[dict[str, Any]]:
        """Match one subject group: identical bodies by hash first, then the others by similarity."""
        if self.threshold > 1:
            return []
        comparable = [(uid, body) for uid, body in emails if body and len(body.strip()) > 20]
        digests = [hashlib.sha256(_normalized(body).encode("utf-8", "surrogatepass")).digest() for _uid, body in comparable]
        duplicates = _identical_pairs(comparable, digests, base_subject, limit)
        if len(comparable) > _MAX_COMPARED_GROUP:
            self.not_fully_compared.append({"subject": base_subject, "emails": len(comparable)})
        elif len(duplicates) < limit:
            ngram_cache = _build_ngram_cache(comparable)
            duplicates += _find_matching_pairs(ngram_cache, base_subject, self.threshold, limit - len(duplicates), digests)
        return duplicates
