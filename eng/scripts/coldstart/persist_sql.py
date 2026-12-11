# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
"""Optionally persist a published cold-start result using the Host writer."""

import argparse
import os
from pathlib import Path
import subprocess
import sys


SUCCESS_MARKER = "Cold start persisted successfully at "
CONNECTION_SETTING = "COLDSTART_SQL_CONNECTION"


def has_connection(environ):
    value = environ.get(CONNECTION_SETTING, "").strip()
    return bool(value) and not value.startswith("$(")


def persist(writer, document, description, environ):
    if not has_connection(environ):
        print("No existing SQL connection was supplied; persistence was skipped.")
        return 0
    try:
        completed = subprocess.run(
            [
                str(writer), "--os", "Linux", "--description", description,
                "--sql-connection-setting", CONNECTION_SETTING,
                "--document-file-path", str(document),
            ],
            env=environ,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        print("Cold-start SQL persistence could not complete.", file=sys.stderr)
        return 1
    # This writer reports some failures in its output despite exiting with zero.
    if completed.returncode != 0 or SUCCESS_MARKER not in completed.stdout:
        print("Cold-start SQL persistence failed.", file=sys.stderr)
        return 1
    print("Cold-start result persisted successfully.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--writer", required=True, type=Path)
    parser.add_argument("--document", required=True, type=Path)
    parser.add_argument("--description", required=True)
    args = parser.parse_args(argv)
    return persist(args.writer, args.document, args.description, os.environ.copy())


if __name__ == "__main__":
    sys.exit(main())
