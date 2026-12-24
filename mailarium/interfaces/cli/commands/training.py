"""The ``training`` command family: training-data generation and embedding fine-tuning."""

from __future__ import annotations

import argparse
import sys
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase
    from mailarium.interfaces.cli.dependencies import CliDependencies


def run(args: argparse.Namespace, dependencies: CliDependencies) -> None:
    """Handle `training` subcommand."""
    action = getattr(args, "training_action", None)
    if action == "generate-data":
        run_generate_training_data(dependencies.archive_database, args.output_path)
    elif action == "fine-tune":
        run_fine_tune_command(args)
    else:
        print("Usage: mailarium training {generate-data,fine-tune}")
        sys.exit(2)
    sys.exit(0)


def run_fine_tune_command(args: argparse.Namespace) -> None:
    """Handle `training fine-tune`, which reads only its data file and needs no archive."""
    run_fine_tune(
        args.data_path,
        output_dir=getattr(args, "output_dir", "models/fine-tuned"),
        epochs=getattr(args, "epochs", 3),
        mode=getattr(args, "mode", "dense"),
    )


def run_generate_training_data(db: ArchiveDatabase, output_path: str) -> None:
    """Generate contrastive training triplets from email data.

    Args:
        db: The runtime-owned ArchiveDatabase instance.
        output_path: Path to save the generated training data JSONL file.
    """
    from mailarium.retrieval.training_data_generator import TrainingDataGenerator

    gen = TrainingDataGenerator(db)
    result = gen.export_jsonl(output_path)
    print(f"Training data generated: {output_path} ({result['triplet_count']} triplets)")


def run_fine_tune(
    data_path: str,
    output_dir: str,
    epochs: int,
    *,
    mode: Literal["dense", "sparse"] = "dense",
) -> None:
    """Fine-tune the embedding model on training data.

    Args:
        data_path: Path to the training data JSONL file.
        output_dir: Directory to save the fine-tuned model.
        epochs: Number of training epochs.
    """
    from mailarium.platform.settings import get_settings
    from mailarium.retrieval.fine_tuner import FineTuner

    settings = get_settings()
    ft = FineTuner(
        settings.embedding_model,
        settings.device,
        sparse_base_model=settings.sparse_model,
        base_model_revision=settings.embedding_model_revision,
        sparse_base_model_revision=settings.sparse_model_revision,
        load_mode=settings.embedding_load_mode,
    )
    try:
        result = ft.fine_tune(
            training_data_path=data_path,
            output_dir=output_dir,
            epochs=epochs,
            mode=mode,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}")
        sys.exit(1)
    print(f"Fine-tuning result: {result['status']}")
    print(f"  Triplets: {result['triplet_count']}, Epochs: {result['epochs']}")
    if result.get("config_path"):
        print(f"  Config: {result['config_path']}")
    if result.get("manifest_path"):
        print(f"  Manifest: {result['manifest_path']}")
    if result["status"] != "completed":
        sys.exit(1)
