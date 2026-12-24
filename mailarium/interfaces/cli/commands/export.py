"""The ``export`` command family: threads, single emails, reports, and network graphs."""

from __future__ import annotations

import argparse
import hashlib
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase
    from mailarium.interfaces.cli.dependencies import CliDependencies

# Listings print this many characters of a UID, so a prefix of at least this length selects its email.
_PRINTED_UID_LENGTH = 12


def run(args: argparse.Namespace, dependencies: CliDependencies) -> None:
    """Handle `export` subcommand."""
    db = dependencies.archive_database
    action = getattr(args, "export_action", None)
    if action == "thread":
        run_export_thread(db, args.conversation_id, args.format, getattr(args, "output", None))
    elif action == "email":
        run_export_email(db, args.uid, args.format, getattr(args, "output", None))
    elif action == "report":
        run_generate_report(db, getattr(args, "output", "private/exports/report.html"))
    elif action == "network":
        run_export_network(db, getattr(args, "output", "private/exports/network.graphml"))
    else:
        print("Usage: mailarium export {thread,email,report,network}")
        sys.exit(2)
    sys.exit(0)


def run_generate_report(db: ArchiveDatabase, output_path: str) -> None:
    """Generate a comprehensive report from the email database.

    Args:
        db: The runtime-owned ArchiveDatabase instance.
        output_path: Path where the report will be saved.
    """
    from mailarium.investigation.report_generator import ReportGenerationError, ReportGenerator

    generator = ReportGenerator(db)
    try:
        generator.generate(output_path=output_path)
    except ReportGenerationError as exc:
        print(f"Error: {exc}")
        sys.exit(1)

    warnings = getattr(generator, "last_warnings", [])
    if isinstance(warnings, list) and warnings:
        print(f"Report generated with warnings: {output_path}")
        for warning in warnings:
            print(f"  Warning: {warning}")
        return

    print(f"Report generated: {output_path}")


def run_export_thread(
    db: ArchiveDatabase,
    conversation_id: str,
    fmt: str,
    output_path: str | None,
) -> None:
    """Export a conversation thread to the specified format.

    Args:
        db: The runtime-owned ArchiveDatabase instance.
        conversation_id: The conversation/thread identifier to export.
        fmt: Output format (e.g., 'json', 'html', 'text').
        output_path: Optional path for the output file. If None, a default path is generated.
    """
    from mailarium.investigation.email_exporter import EmailExporter

    conversation_id = _thread_identifier(db, conversation_id)
    exporter = EmailExporter(db)
    if output_path:
        result = exporter.export_thread_file(
            conversation_id,
            output_path,
            fmt=fmt,
        )
    else:
        # Exchange ids share long prefixes, so the name is taken from the whole id.
        safe_id = hashlib.sha256(conversation_id.encode()).hexdigest()[:16]
        default_path = f"private/exports/thread_{safe_id}.{fmt}"
        result = exporter.export_thread_file(
            conversation_id,
            default_path,
            fmt=fmt,
        )

    if "error" in result:
        print(f"Error: {result['error']}")
        sys.exit(1)
    print(f"Thread exported: {result['output_path']} ({result['email_count']} emails)")
    if "note" in result:
        print(f"  Note: {result['note']}")


def _thread_identifier(db: ArchiveDatabase, identifier: str) -> str:
    """Resolve an email uid to its conversation or inferred thread id; other identifiers pass through."""
    if identifier and not db.queries.get_thread_emails(identifier):
        identifier = resolve_email_uid(db, identifier)
    email = db.queries.get_email_full(identifier) if identifier else None
    if not email:
        return identifier
    return str(email.get("conversation_id") or email.get("inferred_thread_id") or identifier)


def resolve_email_uid(db: ArchiveDatabase, identifier: str) -> str:
    """Expand a unique UID prefix as printed by listings; other identifiers pass through."""
    if len(identifier) < _PRINTED_UID_LENGTH or db.queries.get_email_full(identifier):
        return identifier
    matches = [uid for uid in db.queries.all_uids() if uid.startswith(identifier)]
    if len(matches) > 1:
        print(f"Error: {len(matches)} emails have a UID starting with {identifier}. Give more characters.")
        sys.exit(1)
    return matches[0] if matches else identifier


def run_export_email(
    db: ArchiveDatabase,
    uid: str,
    fmt: str,
    output_path: str | None,
) -> None:
    """Export a single email to the specified format.

    Args:
        db: The runtime-owned ArchiveDatabase instance.
        uid: The unique identifier of the email to export.
        fmt: Output format (e.g., 'json', 'html', 'text').
        output_path: Optional path for the output file. If None, a default path is generated.
    """
    from mailarium.investigation.email_exporter import EmailExporter

    uid = resolve_email_uid(db, uid)
    exporter = EmailExporter(db)
    if not output_path:
        output_path = f"private/exports/email_{uid[:12]}.{fmt}"
    result = exporter.export_single_file(uid, output_path, fmt=fmt)
    if "error" in result:
        print(f"Error: {result['error']}")
        sys.exit(1)
    print(f"Email exported: {result['output_path']}")
    if "note" in result:
        print(f"  Note: {result['note']}")


def run_export_network(db: ArchiveDatabase, output_path: str) -> None:
    """Export the communication network as a GraphML file.

    Args:
        db: The runtime-owned ArchiveDatabase instance.
        output_path: Path where the GraphML file will be saved.
    """
    from mailarium.investigation.network_analysis import CommunicationNetwork

    net = CommunicationNetwork(db)
    result = net.export_graphml(output_path)
    if "error" in result:
        print(f"Error: {result['error']}")
        sys.exit(1)
    print(f"Network exported: {output_path}")
    print(f"  Nodes: {result['total_nodes']}, Edges: {result['total_edges']}")
