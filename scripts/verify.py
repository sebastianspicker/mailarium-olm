#!/usr/bin/env python3
"""Run Mailarium's source, release, or post-PR packaging verification profiles."""

from __future__ import annotations

import argparse
import os
import subprocess  # nosec B404
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
OFFLINE_INGEST_ENV = {
    "RUNTIME_PROFILE": "offline-test",
    "EMBEDDING_LOAD_MODE": "local_only",
    "DISABLE_SAFETENSORS_CONVERSION": "1",
    "SPACY_AUTO_DOWNLOAD_DURING_INGEST": "0",
}


def _run(label: str, command: list[str], *, cwd: Path = ROOT, env: dict[str, str] | None = None) -> None:
    """Run one named verification step from the repository root."""
    print(f"\n==> {label}", flush=True)
    subprocess.run(command, cwd=cwd, env=env, check=True)  # nosec B603


def _run_static_checks() -> None:
    """Run deterministic lint, format, and architecture-policy checks."""
    _run("Lint", [sys.executable, "-m", "ruff", "check", "."])
    _run("Format check", [sys.executable, "-m", "ruff", "format", "--check", "."])
    _run("Architecture dependencies", [sys.executable, "scripts/check_architecture.py"])
    _run("Design assets", [sys.executable, "scripts/design_assets.py", "--check"])
    _run("Static demo", [sys.executable, "scripts/smoke/pages_demo.py"])


def _run_fast() -> None:
    """Run the fast, deterministic source checks."""
    _run_static_checks()


def _run_private_tests(env: dict[str, str]) -> None:
    """Run the private regression suite when this checkout has one; the public repository ships without tests/."""
    if not (ROOT / "tests").is_dir():
        print("\n==> Private tests: tests/ not present; skipped", flush=True)
        return
    _run("Private tests", [sys.executable, "-m", "pytest", "-q", "tests", "-p", "no:cacheprovider"], env=env)


def _run_pull_request() -> None:
    """Run pull-request checks, including offline and security-sensitive lanes."""
    _run_static_checks()
    _run("Type check", [sys.executable, "-m", "mypy", "mailarium"])
    ingest_env = os.environ | OFFLINE_INGEST_ENV
    _run_private_tests(ingest_env | {"SPACY_AUTO_DOWNLOAD": "0"})
    _run("Offline ingest smoke", [sys.executable, "scripts/smoke/ingest.py"], env=ingest_env)
    _run("Workflow smoke", [sys.executable, "scripts/smoke/workflows.py"], env=ingest_env)
    _run("Native SQLite storage ingest smoke", [sys.executable, "scripts/smoke/native_storage_ingest.py"])
    _run(
        "Security scan",
        [sys.executable, "-m", "bandit", "-r", "mailarium", "scripts/release/privacy", "-q", "-ll", "-ii"],
    )
    _run("Dependency audit", [sys.executable, "scripts/release/dependency_audit.py"])
    _run("Publication privacy scan", [sys.executable, "scripts/release/privacy_scan.py", "--tracked-only", "--json"])


def _build_release_artifacts() -> None:
    """Build and inspect the release archives exported from the canonical lockfile."""
    _run("Build release artifacts", ["uv", "build", "--out-dir", str(DIST)])
    _run(
        "Export locked runtime requirements",
        [
            "uv",
            "export",
            "--locked",
            "--format",
            "requirements-txt",
            "--no-emit-project",
            "--no-dev",
            "--extra",
            "nlp",
            "--extra",
            "training",
            "--extra",
            "ews-ntlm",
            "--no-hashes",
            "--output-file",
            str(DIST / "requirements.locked.txt"),
        ],
    )
    _run("Inspect release artifacts", [sys.executable, "scripts/release/check_artifacts.py", str(DIST)])


def _run_installed_wheel_smoke() -> None:
    """Install the built wheel, then verify package entry points from outside the checkout."""
    wheels = sorted(DIST.glob("*.whl"))
    if len(wheels) != 1:
        raise RuntimeError(f"expected exactly one built wheel in {DIST}, found {len(wheels)}")

    entrypoint = Path(sys.executable).parent / "mailarium"
    with (
        tempfile.TemporaryDirectory(prefix="mailarium-wheel-smoke-") as runtime_home,
        tempfile.TemporaryDirectory(prefix="mailarium-wheel-site-") as install_root,
    ):
        install_site = Path(install_root) / "site-packages"
        _run(
            "Install built wheel",
            ["uv", "pip", "install", "--python", sys.executable, "--target", str(install_site), "--no-deps", str(wheels[0])],
        )
        existing_pythonpath = os.environ.get("PYTHONPATH", "")
        smoke_env = os.environ | {
            "MAILARIUM_RUNTIME_HOME": runtime_home,
            "MAILARIUM_INSTALLED_WHEEL_ROOT": str(install_site),
            "PYTHONPATH": os.pathsep.join(item for item in (str(install_site), existing_pythonpath) if item),
        }
        _run("Installed mailarium CLI", [str(entrypoint), "--version"], cwd=Path("/tmp"), env=smoke_env)
        _run(
            "Installed MCP entry point",
            [sys.executable, "-m", "mailarium.mcp_server", "--version"],
            cwd=Path("/tmp"),
            env=smoke_env,
        )
        _run(
            "Installed wheel and Streamlit AppTest smoke",
            [sys.executable, str(ROOT / "scripts" / "smoke" / "installed_wheel.py")],
            cwd=Path("/tmp"),
            env=smoke_env,
        )


def _run_release() -> None:
    """Run the complete release-style profile, including an installed-wheel smoke."""
    _run_pull_request()
    _run_package()


def _run_package() -> None:
    """Verify release artifacts after CI has independently passed the PR profile."""
    _run("Streamlit AppTest smoke", [sys.executable, "scripts/smoke/streamlit.py"])
    _build_release_artifacts()
    _run_installed_wheel_smoke()


def main(argv: list[str] | None = None) -> int:
    """Select and run one canonical verification profile."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=("fast", "pr", "release", "package"), nargs="?", default="fast")
    args = parser.parse_args(argv)

    try:
        _run("Check lockfile", ["uv", "lock", "--check"])
        if args.profile == "fast":
            _run_fast()
        elif args.profile == "pr":
            _run_pull_request()
        elif args.profile == "package":
            _run_package()
        else:
            _run_release()
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"Verification profile '{args.profile}' failed: {exc}", file=sys.stderr)
        return 1

    print(f"\nVerification profile '{args.profile}' passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
