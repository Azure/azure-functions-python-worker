# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
"""Verify that a downloaded benchmark payload belongs to this run."""

import json
import os
from pathlib import Path
import platform
import sys


def main(root, version, app, commit):
    root = Path(root)
    manifest = json.loads((root / "worker-manifest.json").read_text(encoding="utf-8"))
    actual = f"{sys.version_info.major}.{sys.version_info.minor}"
    if (actual != version or manifest["pythonVersion"] != version
            or manifest["pythonFullVersion"] != platform.python_version()
            or manifest["workerCommit"] != commit or app not in manifest["apps"]):
        raise ValueError("Benchmark payload provenance or selected interpreter did not match.")
    worker = root / "worker" / version / "LINUX" / "X64"
    if not (worker / "worker.py").is_file():
        raise ValueError("Benchmark worker launcher is missing.")
    if sys.version_info.minor >= 15 and not (
        (worker / "r2p2").is_file() and os.access(worker / "r2p2", os.X_OK)
    ):
        raise ValueError("Benchmark native worker is missing or is not executable.")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (OSError, ValueError, KeyError) as exc:
        sys.exit(f"Unable to verify benchmark payload: {exc}")
