"""Export evidence collection as HTML report or CSV for legal review.

Renders the evidence table with verification status, category breakdown,
and an appendix containing the full source email text for each finding.
"""

from __future__ import annotations

import csv
import hashlib
import io
from datetime import UTC
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jinja2 import Environment, FileSystemLoader

from mailarium.platform.repo_paths import validate_new_output_path
from mailarium.platform.sanitization import csv_safe_cell

from .formatting import render_html_or_pdf, resolve_body_for_render, visible_controls, write_new_file

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase


_TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
_SURFACE_LABELS = {
    "forensic_body_text": "original message text",
    "body_text": "cleaned message text",
    "raw_body_text": "raw message text",
    "subject": "subject",
    "attachment": "attachment text",
    "segment": "message section",
}


def quote_match(db: ArchiveDatabase, item: dict[str, Any]) -> dict[str, Any]:
    """Check one stored quote and return a sentence on where it was found, with the label and text of that place."""
    match = db.evidence.quote_verification_state(
        email_uid=str(item.get("email_uid") or ""),
        quote=str(item.get("key_quote") or ""),
        candidate_kind=str(item.get("candidate_kind") or ""),
        document_locator=item.get("document_locator"),
    )
    label = _SURFACE_LABELS.get(match["matched_surface"], match["matched_surface"])
    literal = match["state"] == "exact_verified"
    if literal:
        note = f"Quote found literally in the {label}."
    elif label:
        note = f"Quote not found literally; similar wording is in the {label}."
    else:
        note = "Quote not found in the stored message."
    outdated = literal != bool(item.get("verified"))
    if outdated:
        note += " The stored status comes from an earlier check; run the evidence verification again to update it."
    text = match["matched_text"] if match["matched_surface"] != "subject" else ""
    return {"note": note, "label": label, "text": text, "outdated": outdated}


def source_texts(email: dict[str, Any], matches: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Return the stored message text, followed by every other text in which a quote was found."""
    has_original = bool((email.get("forensic_body_text") or "").strip())
    body = resolve_body_for_render(email, "forensic")[0]
    texts = [{"label": _SURFACE_LABELS["forensic_body_text" if has_original else "body_text"], "text": body}]
    for match in matches:
        if match["text"] and not any(match["text"] in shown["text"] for shown in texts):
            texts.append({"label": match["label"], "text": match["text"]})
    return texts


def write_logged_file(
    db: ArchiveDatabase, action: str, output: Path, data: bytes, *, target: str, details: dict[str, Any]
) -> str:
    """Write one export together with its custody event and return the SHA-256 of the written bytes."""
    content_hash = hashlib.sha256(data).hexdigest()
    db.custody.log_file_export(action, target, lambda: write_new_file(output, data), details=details, content_hash=content_hash)
    return content_hash


class EvidenceExporter:
    """Export evidence items as HTML reports or CSV files."""

    def __init__(self, email_db: ArchiveDatabase) -> None:
        """Bind the database supplying evidence records and source metadata."""
        self._db = email_db
        self._env = Environment(
            loader=FileSystemLoader(str(_TEMPLATE_DIR)),
            autoescape=True,
        )
        self._env.filters["visible"] = visible_controls

    # ── Public API ────────────────────────────────────────────

    def export_html(
        self,
        min_relevance: int | None = None,
        category: str | None = None,
    ) -> dict[str, Any]:
        """Export evidence as a styled HTML report.

        Returns:
            {"html": str, "item_count": int}
            or {"error": str} on failure.
        """
        items = self._get_filtered_items(min_relevance, category)
        if not items:
            return {"html": "<html><body><p>No evidence items match the specified filters.</p></body></html>", "item_count": 0}

        # Gather full email bodies for the appendix (batch)
        all_uids = list({item["email_uid"] for item in items if item.get("email_uid")})
        batch = self._db.queries.get_emails_full_batch(all_uids)
        appendix_emails = []
        for item in items:
            full = batch.get(item.get("email_uid", ""))
            if full:
                match = quote_match(self._db, item)
                appendix_emails.append(
                    {
                        "evidence_id": item["id"],
                        "email": full,
                        "key_quote": item.get("key_quote", ""),
                        "category": item.get("category", ""),
                        "match_note": match["note"],
                        "outdated": match["outdated"],
                        "source_texts": source_texts(full, [match]),
                    }
                )

        stats = self._db.evidence.evidence_stats(category=category, min_relevance=min_relevance)
        verified_count = sum(1 for i in items if i.get("verified"))
        total_count = len(items)

        dates = [i["date"] for i in items if i.get("date")]
        date_range = {}
        if dates:
            date_range = {"earliest": min(dates)[:10], "latest": max(dates)[:10]}

        from datetime import datetime

        generated_at = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")

        template = self._env.get_template("evidence_report.html")
        html = template.render(
            items=items,
            stats=stats,
            appendix_emails=appendix_emails,
            verified_count=verified_count,
            outdated_count=sum(entry["outdated"] for entry in appendix_emails),
            total_count=total_count,
            date_range=date_range,
            generated_at=generated_at,
        )
        return {"html": html, "item_count": total_count}

    def export_csv(
        self,
        min_relevance: int | None = None,
        category: str | None = None,
    ) -> dict[str, Any]:
        """Export evidence as CSV text.

        Formulas are made harmless in every field, also behind a semicolon or line break. The text starts with a
        byte-order mark, so that spreadsheet software reads it as UTF-8.

        Returns:
            {"csv": str, "item_count": int}
        """
        items = self._get_filtered_items(min_relevance, category)

        output = io.StringIO()
        output.write("\ufeff")
        writer = csv.writer(output, quoting=csv.QUOTE_ALL)
        writer.writerow(
            [
                "id",
                "date",
                "sender_name",
                "sender_email",
                "recipients",
                "subject",
                "category",
                "key_quote",
                "summary",
                "relevance",
                "verified",
                "notes",
                "email_uid",
                "created_at",
                "updated_at",
            ]
        )
        for item in items:
            writer.writerow(
                [
                    csv_safe_cell(item.get("id", "")),
                    csv_safe_cell(item.get("date", "")),
                    csv_safe_cell(item.get("sender_name", "")),
                    csv_safe_cell(item.get("sender_email", "")),
                    csv_safe_cell(item.get("recipients", "")),
                    csv_safe_cell(item.get("subject", "")),
                    csv_safe_cell(item.get("category", "")),
                    csv_safe_cell(item.get("key_quote", "")),
                    csv_safe_cell(item.get("summary", "")),
                    csv_safe_cell(item.get("relevance", "")),
                    csv_safe_cell("yes" if item.get("verified") else "no"),
                    csv_safe_cell(item.get("notes", "")),
                    csv_safe_cell(item.get("email_uid", "")),
                    csv_safe_cell(item.get("created_at", "")),
                    csv_safe_cell(item.get("updated_at", "")),
                ]
            )

        return {"csv": output.getvalue(), "item_count": len(items)}

    def export_file(
        self,
        output_path: str,
        fmt: str = "html",
        min_relevance: int | None = None,
        category: str | None = None,
    ) -> dict[str, Any]:
        """Write evidence report to a file.

        Args:
            output_path: Destination file path.
            fmt: 'html', 'csv', or 'pdf'.
            min_relevance: Optional minimum relevance filter.
            category: Optional category filter.

        Returns:
            {"output_path": str, "format": str, "item_count": int}
        """
        if fmt.lower() == "csv":
            result = self.export_csv(min_relevance=min_relevance, category=category)
            output, data = validate_new_output_path(output_path), result["csv"].encode("utf-8")
            result_meta: dict[str, Any] = {"output_path": output_path, "format": "csv"}
        else:  # HTML or PDF
            result = self.export_html(min_relevance=min_relevance, category=category)
            output, data, result_meta = render_html_or_pdf(result["html"], output_path, fmt)
        result_meta["item_count"] = result["item_count"]
        details = {"format": result_meta["format"], "item_count": result["item_count"]}
        write_logged_file(self._db, "export", output, data, target=result_meta["output_path"], details=details)
        return result_meta

    # ── Internal ──────────────────────────────────────────────

    def _get_filtered_items(
        self,
        min_relevance: int | None = None,
        category: str | None = None,
    ) -> list[dict]:
        """Fetch evidence items with optional filters."""
        result = self._db.evidence.list_evidence(
            min_relevance=min_relevance,
            category=category,
            limit=-1,  # SQLite LIMIT -1 returns every matching row; exports must not drop items
        )
        return result["items"]
