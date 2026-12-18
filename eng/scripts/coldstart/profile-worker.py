# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
"""Allow the benchmark profiler to trace this worker under Linux Yama."""

import ctypes
import os
import sys


def main():
    tracer = int(os.environ.pop("COLDSTART_PROFILE_TRACER"))
    os.environ.pop("COLDSTART_PROFILE_PYTHON")
    os.environ.pop("COLDSTART_PROFILE_HELPER")
    # PR_SET_PTRACER permits the harness and its descendants (including py-spy)
    # to attach to this process. The exemption survives the worker's exec.
    if tracer <= 1:
        sys.exit("Invalid cold-start profiler tracer PID.")
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(0x59616D61, ctypes.c_ulong(tracer), 0, 0, 0) != 0:
        sys.exit(f"Could not grant cold-start profiler access (errno {ctypes.get_errno()}).")
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])


if __name__ == "__main__":
    main()
