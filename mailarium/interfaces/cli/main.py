"""Entry point for the ``mailarium`` archive CLI: parse, compose one runtime, and dispatch."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from typing import NoReturn

from dotenv import load_dotenv

from mailarium.archive import ArchiveVersionError
from mailarium.interfaces.cli.commands import admin, analytics, browse, evidence, export, mailbox, search, topics, training
from mailarium.interfaces.cli.dependencies import CliDependencies
from mailarium.interfaces.cli.parser import build_parser
from mailarium.interfaces.runtime import ApplicationRuntime
from mailarium.platform.repo_paths import PathPolicyError
from mailarium.platform.settings import SettingsError, configure_logging
from mailarium.platform.validation import validate_date_window

COMMANDS: dict[str, Callable[[argparse.Namespace, CliDependencies], None]] = {
    "search": search.run,
    "browse": browse.run,
    "export": export.run,
    "evidence": evidence.run,
    "analytics": analytics.run,
    "training": training.run,
    "topics": topics.run,
    "admin": admin.run,
    "mailbox": mailbox.run,
}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse subcommands and normalize search's positional or flagged query."""
    if argv is None:
        argv = sys.argv[1:]
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.subcommand == "search":
        _normalize_search_args(args, parser)
    return args


def _normalize_search_args(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    """Resolve query aliases and reject conflicting dates or output formats."""
    query_pos = getattr(args, "query_positional", None)
    query_flag = getattr(args, "query", None)
    if query_pos and query_flag:
        parser.error("Provide query as positional argument or --query, not both.")
    args.query = query_pos or query_flag
    if args.query is None:
        parser.error("search requires a query (positional or --query).")
    try:
        validate_date_window(getattr(args, "date_from", None), getattr(args, "date_to", None))
    except ValueError:
        parser.error("--date-from cannot be later than --date-to")
    if getattr(args, "json", False) and getattr(args, "format", None) is not None:
        parser.error("--json cannot be combined with --format; use only --format {text,json}")


def main(argv: list[str] | None = None) -> None:
    """Main entry point for the CLI.

    Args:
        argv: Command-line arguments. If None, uses sys.argv[1:].
    """
    try:
        _main(argv)
    except (PathPolicyError, SettingsError, ArchiveVersionError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(2)


def _main(argv: list[str] | None) -> None:
    """Load configuration, compose the runtime, and dispatch one subcommand."""
    load_dotenv()
    args = parse_args(argv)
    configure_logging(getattr(args, "log_level", None))
    try:
        if args.subcommand == "training" and args.training_action == "fine-tune":
            training.run_fine_tune_command(args)
            sys.exit(0)
        with ApplicationRuntime(
            vector_index_path=getattr(args, "vector_index_path", None),
            sqlite_path=getattr(args, "sqlite_path", None),
            sparse_enabled=True if getattr(args, "learned_sparse", False) else None,
            image_search_enabled=True if getattr(args, "image_search", False) else None,
        ) as runtime:
            if _configures_account(args) and not args.sqlite_path:
                runtime.open_archive_database()  # First-run setup; a --sqlite-path must already exist.
            archive_database = runtime.archive_database
            if archive_database is None:
                _missing_archive_error()
            mailbox_service = runtime.mailbox_service()
            if mailbox_service is None:  # pragma: no cover - archive_database is present
                _missing_archive_error()
            dependencies = CliDependencies(
                archive_database=archive_database,
                search_engine=runtime.search_engine,
                mailbox_service=mailbox_service,
            )
            command = COMMANDS.get(args.subcommand)
            if command is None:
                print("A subcommand is required. Run `mailarium --help` for usage.")
                sys.exit(2)
            command(args, dependencies)
    except ModuleNotFoundError as exc:
        print("Missing runtime dependency. Install project dependencies first:")
        print("  uv sync --all-extras")
        print(f"Details: {exc}")
        sys.exit(2)


def _configures_account(args: argparse.Namespace) -> bool:
    """Return whether the command only stores mailbox settings and reads no mail."""
    return args.subcommand == "mailbox" and args.mailbox_action == "accounts" and args.mailbox_accounts_action == "configure"


def _missing_archive_error() -> NoReturn:
    """Exit without creating a database when the configured archive is absent."""
    print("SQLite database not found. Run ingestion first:")
    print("  mailarium-ingest private/ingest/archive.olm")
    sys.exit(1)
