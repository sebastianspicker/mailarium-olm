"""Generate contrastive training data from email threads for fine-tuning BGE-M3.

Creates {query, positive, negative} triplets from the email archive:
- **Positives**: emails in the same conversation thread (shared context)
- **Hard negatives**: same sender, different thread (same style, different topic)
- **Random negatives**: different thread and sender

Output format: provider-neutral JSONL with ``query``, ``pos``, and ``neg``.
"""

from __future__ import annotations

import json
import logging
import random
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase

from mailarium.platform.repo_paths import validate_new_output_path

from .models import SearchResult

logger = logging.getLogger(__name__)

# One long thread must not crowd out the others: it has a quadratic number of pairs.
_MAX_PAIRS_PER_THREAD = 50
_NEGATIVE_DRAWS = 20


class TrainingDataGenerator:
    """Generate contrastive training triplets from an email archive."""

    def __init__(self, db: ArchiveDatabase, seed: int = 42) -> None:
        """Bind the source database and deterministic random generator for training examples."""
        self._db = db
        self._rng = random.Random(seed)  # nosec B311

    def generate_triplets(
        self,
        max_triplets: int = 10000,
        min_thread_size: int = 2,
        max_query_len: int = 512,
        max_passage_len: int = 512,
    ) -> list[dict[str, str]]:
        """Generate contrastive triplets from email threads.

        Returns:
            List of {"query": str, "pos": str, "neg": str} dicts.
        """
        threads, sender_index, all_emails = self._load_email_data(min_thread_size)
        if not threads:
            logger.warning("No threads with >= %d emails found", min_thread_size)
            return []

        triplets: list[dict[str, str]] = []
        conversations = list(threads)
        self._rng.shuffle(conversations)
        for conv_id in conversations:
            for query_email, pos_email in self._thread_pairs(threads[conv_id]):
                triplet = self._build_triplet(
                    query_email,
                    pos_email,
                    conv_id,
                    sender_index,
                    all_emails,
                    max_query_len,
                    max_passage_len,
                )
                if triplet is None:
                    continue
                triplets.append(triplet)

                if len(triplets) >= max_triplets:
                    logger.info("Generated %d triplets (max reached)", len(triplets))
                    self._rng.shuffle(triplets)
                    return triplets

        self._rng.shuffle(triplets)
        logger.info("Generated %d contrastive triplets", len(triplets))
        return triplets

    def _build_triplet(
        self,
        query_email: dict,
        positive_email: dict,
        conversation_id: str,
        sender_index: dict[str, list[dict]],
        all_emails: list[dict],
        max_query_len: int,
        max_passage_len: int,
    ) -> dict[str, str] | None:
        """Create a non-empty query-positive pair and attach a hard or random cross-thread negative."""
        query = _truncate(query_email["body_text"] or query_email["subject"] or "", max_query_len)
        positive = _truncate(positive_email["body_text"] or positive_email["subject"] or "", max_passage_len)
        if not query.strip() or not positive.strip():
            return None
        negative = self._find_negative(query_email, conversation_id, sender_index, all_emails, max_passage_len)
        return {"query": query, "pos": positive, "neg": negative} if negative else None

    def export_jsonl(
        self,
        output_path: str,
        max_triplets: int = 10000,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Generate triplets and export as JSONL file.

        Returns:
            {"output_path": str, "triplet_count": int}
        """
        output = validate_new_output_path(output_path)
        triplets = self.generate_triplets(max_triplets=max_triplets, **kwargs)
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("w", encoding="utf-8") as f:
            for t in triplets:
                f.write(json.dumps(t, ensure_ascii=False) + "\n")

        return {"output_path": output_path, "triplet_count": len(triplets)}

    def _load_email_data(self, min_thread_size: int) -> tuple[dict[str, list[dict]], dict[str, list[dict]], list[dict]]:
        """Scan visible emails once to build eligible threads, sender groups, and the full negative pool.

        Returns (threads, sender_index, all_emails) - replaces three separate full-table scans.
        Both negative pools hold only emails with a body.
        """
        threads: dict[str, list[dict]] = {}
        sender_index: dict[str, list[dict]] = {}
        all_emails: list[dict] = []

        rows = [SearchResult(chunk_id="", text="", metadata=row, distance=0.0) for row in self._db.queries.training_email_rows()]
        for result in self._db.visibility.active_results(rows):
            email = result.metadata
            if (email["body_text"] or "").strip():
                all_emails.append(email)
                sender = (email.get("sender_email") or "").lower()
                if sender:
                    sender_index.setdefault(sender, []).append(email)

            conv_id = email.get("conversation_id")
            if conv_id:
                threads.setdefault(conv_id, []).append(email)

        # Filter to threads with enough emails
        threads = {k: v for k, v in threads.items() if len(v) >= max(min_thread_size, 2)}

        return threads, sender_index, all_emails

    def _thread_pairs(self, emails: list[dict]) -> list[tuple[dict, dict]]:
        """Return the ordered pairs of one thread, sampled when a long thread has more than its share."""
        others = len(emails) - 1
        total = len(emails) * others
        chosen = range(total) if total <= _MAX_PAIRS_PER_THREAD else self._rng.sample(range(total), _MAX_PAIRS_PER_THREAD)
        pairs: list[tuple[dict, dict]] = []
        for number in chosen:
            first, second = divmod(number, others)
            pairs.append((emails[first], emails[second + (second >= first)]))
        return pairs

    def _find_negative(
        self,
        query_email: dict,
        query_conv_id: str,
        sender_index: dict[str, list[dict]],
        all_emails: list[dict],
        max_len: int,
    ) -> str | None:
        """Find a hard or random negative for a query email.

        Tries hard negative first (same sender, different thread), then random.
        """
        sender = (query_email.get("sender_email") or "").lower()
        negative = self._draw_negative(sender_index.get(sender, []), query_conv_id) or self._draw_negative(
            all_emails, query_conv_id
        )
        return _truncate(negative["body_text"], max_len) if negative else None

    def _draw_negative(self, emails: list[dict], conversation_id: str) -> dict | None:
        """Draw an email from another conversation, scanning the list only when random draws keep missing."""
        if not emails:
            return None
        for _ in range(_NEGATIVE_DRAWS):
            email = self._rng.choice(emails)
            if email["conversation_id"] != conversation_id:
                return email
        candidates = [email for email in emails if email["conversation_id"] != conversation_id]
        return self._rng.choice(candidates) if candidates else None


def _truncate(text: str, max_len: int) -> str:
    """Truncate text to max_len characters."""
    if len(text) <= max_len:
        return text
    return text[:max_len]
