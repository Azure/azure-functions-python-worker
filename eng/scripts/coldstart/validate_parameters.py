# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
"""Validate cold-start pipeline inputs before building benchmark artifacts."""

import os
import re
import sys


def validate(python_versions, instances, host_ref, app_flags):
    versions = [item.strip() for item in python_versions.split(",")]
    if (not versions or len(set(versions)) != len(versions)
            or any(not re.fullmatch(r"3\.(?:1[0-9]|[2-9][0-9])", item)
                   for item in versions)):
        raise ValueError("pythonVersions must contain distinct Python 3.10+ major.minor values")

    sample_ids = [item.strip() for item in instances.split(",")]
    if (not sample_ids or len(set(sample_ids)) != len(sample_ids)
            or any(not re.fullmatch(r"[1-9][0-9]*", item) for item in sample_ids)):
        raise ValueError("runInstances must contain distinct positive integer IDs")

    if (not host_ref or host_ref.startswith("-")
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", host_ref)
            or ".." in host_ref):
        raise ValueError("hostRepoRef is not a valid Git ref or commit")
    if not any(flag.lower() == "true" for flag in app_flags):
        raise ValueError("at least one benchmark app must be enabled")


def main():
    try:
        if os.environ.get("COLDSTART_INCLUDE_HELLOHTTPSTREAM", "").lower() == "true":
            raise ValueError("HelloHttpStream is not yet validated for this benchmark")
        validate(
            os.environ.get("COLDSTART_PYTHON_VERSIONS", ""),
            os.environ.get("COLDSTART_RUN_INSTANCES", ""),
            os.environ.get("COLDSTART_HOST_REF", ""),
            [os.environ.get(f"COLDSTART_INCLUDE_{app}", "")
             for app in ("HELLOHTTP", "HELLOHTTPV1", "HELLOHTTPSTREAM")],
        )
    except ValueError as exc:
        print(f"Invalid cold-start parameters: {exc}", file=sys.stderr)
        return 1
    print("Cold-start pipeline parameters are valid.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
