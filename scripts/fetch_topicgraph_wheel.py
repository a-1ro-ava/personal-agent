#!/usr/bin/env python3
# Copyright (c) 2026 a-1ro-ava
# SPDX-License-Identifier: MIT
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Download the pinned topic-graph-build CLI wheel into src/functions/vendor.

The Function App runs the foundry-iq-skills `topic-graph-build` CLI to refresh the topic graph.
The wheel (MIT, Microsoft) is fetched from a pinned commit of the public plugin source and
verified against its SHA-256 instead of being committed to this repository.

Usage:
    uv run scripts/fetch_topicgraph_wheel.py          # download when missing or stale
    uv run scripts/fetch_topicgraph_wheel.py --check  # exit 1 when missing or stale
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import urllib.request
from pathlib import Path

EXIT_SUCCESS = 0
EXIT_FAILURE = 1

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_COMMIT = "b405cdbeac3e52ae20baa152e7672bc7b6e3dd6e"
WHEEL_NAME = "topicgraph_skills-0.1.0-py3-none-any.whl"
WHEEL_SHA256 = "b714ff1f180fa9ff1e25a209552e91c3b9df8256e58a4328b9e209de24f342ec"
WHEEL_URL = (
    "https://raw.githubusercontent.com/microsoft/GitHub-Copilot-for-Azure/"
    f"{PLUGIN_COMMIT}/plugins/foundry-iq-skills/graph/runtime/wheels/{WHEEL_NAME}"
)
TARGET = REPO_ROOT / "src" / "functions" / "vendor" / WHEEL_NAME


def sha256_of(path: Path) -> str:
    """Return the hex SHA-256 of a file."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def is_current(path: Path) -> bool:
    """Return True when the pinned wheel is already in place."""
    return path.is_file() and sha256_of(path) == WHEEL_SHA256


def download(path: Path) -> None:
    """Download the pinned wheel and verify its digest before replacing the target."""
    with urllib.request.urlopen(WHEEL_URL, timeout=60) as response:  # noqa: S310 - fixed https URL
        data = response.read()
    actual = hashlib.sha256(data).hexdigest()
    if actual != WHEEL_SHA256:
        raise RuntimeError(f"digest mismatch for {WHEEL_NAME}: expected {WHEEL_SHA256}, got {actual}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def create_parser() -> argparse.ArgumentParser:
    """Create and configure argument parser."""
    parser = argparse.ArgumentParser(description="Fetch the pinned topic-graph-build wheel for the Function App.")
    parser.add_argument("--check", action="store_true", help="Only report whether the wheel is in place.")
    return parser


def main() -> int:
    """Main entry point."""
    args = create_parser().parse_args()
    if is_current(TARGET):
        return EXIT_SUCCESS
    if args.check:
        print(f"missing or stale: {TARGET.relative_to(REPO_ROOT)}", file=sys.stderr)
        return EXIT_FAILURE
    try:
        download(TARGET)
    except Exception as e:  # noqa: BLE001
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_FAILURE
    print(f"fetched {TARGET.relative_to(REPO_ROOT)}")
    return EXIT_SUCCESS


if __name__ == "__main__":
    sys.exit(main())
