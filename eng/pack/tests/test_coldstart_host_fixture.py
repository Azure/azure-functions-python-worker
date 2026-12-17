# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
"""Executable fake Host and collector for test_coldstart_host's Linux CLI tests."""

import argparse
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from urllib.parse import urlparse


CHANNEL = "12345678-9abc-4def-89ab-0123456789ab"
MANAGER = "Microsoft.Azure.WebJobs.Script.Workers.Rpc.WebHostRpcWorkerChannelManager"
DISPATCHER = "Microsoft.Azure.WebJobs.Script.Workers.Rpc.RpcFunctionInvocationDispatcher"
PROCESS = "Worker.rpcWorkerProcess.python." + CHANNEL
WORKER = "Worker.LanguageWorkerChannel.python." + CHANNEL


def log(category, message):
    print(json.dumps({"Category": category, "LogLevel": "Debug", "Message": message}), flush=True)


def fake_host(mode):
    python = os.environ["languageWorkers__python__defaultExecutablePath"]
    version = os.environ["FUNCTIONS_WORKER_RUNTIME_VERSION"]
    worker = Path(os.environ["languageWorkers__python__workerDirectory"], version, "LINUX", "X64", "worker.py")
    key = os.environ["WEBSITE_AUTH_ENCRYPTION_KEY"]
    assert os.environ["WEBSITE_PLACEHOLDER_MODE"] == os.environ["WEBSITE_RUN_FROM_PACKAGE"] == "1"
    assert "languageWorkers__python__arguments" not in os.environ and "PYTHON_ENABLE_INIT_INDEXING" not in os.environ
    log(PROCESS, f'Starting worker process with FileName:{python} WorkingDirectory:/tmp '
                 f'Arguments:-X no_debug_ranges "{worker}" --workerId {CHANNEL}')
    log(PROCESS, f"secret test fixture key {key}")
    running = subprocess.Popen([python, str(worker), "--workerId", CHANNEL],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    pid = running.pid
    log(PROCESS, f"{python} process with Id={pid} started")
    log(WORKER, "Received WorkerInitResponse. Worker process initialized")
    log(MANAGER, f"Adding WebHost language worker channel for runtime: python. workerId:{CHANNEL}")

    class Handler(BaseHTTPRequestHandler):
        assigned = False

        def respond(self, status, body=b""):
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/api/warmup?restart=1")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except BrokenPipeError:
                pass

        def log_message(self, *_):
            pass

        def do_GET(self):
            if self.path == "/api/warmup?restart=1":
                self.respond(200)
                return
            assert self.path == "/api/Hello" and self.assigned
            if mode == "invocation-timeout":
                time.sleep(2.5)
            log(DISPATCHER, f"Posting invocation id:{CHANNEL} on workerId:{CHANNEL}")
            self.respond(302 if mode == "invocation-status" else 200, b"Hello, World!")
            if mode == "delayed-discard":
                threading.Timer(0.35, lambda: log(MANAGER, "Shutting down placeholder worker")).start()

        def do_POST(self):
            assert self.path == "/admin/instance/assign" and self.headers["x-functions-key"] == "test"
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            token = body["encryptedContext"]
            iv, data, digest = (base64.b64decode(part, validate=True) for part in token.split("."))
            assert len(iv) == 16 and data and digest == hashlib.sha256(bytes.fromhex(key)).digest()
            log(PROCESS, f"secret test fixture context {token}")
            if mode == "assignment-timeout":
                time.sleep(2.5)
            log(WORKER, f"Sending FunctionEnvironmentReloadRequest to WorkerProcess with Pid: '{pid}'")
            log(WORKER, f"Received FunctionEnvironmentReloadResponse from WorkerProcess with Pid: '{pid}'")
            log(MANAGER, "Completed language worker channel specialization")
            type(self).assigned = True
            self.respond({"accepted": 202, "assignment-status": 204}.get(mode, 200))

    def stop(*_):
        raise SystemExit

    signal.signal(signal.SIGTERM, stop)
    url = urlparse(sys.argv[2])
    try:
        with HTTPServer((url.hostname, url.port), Handler) as server:
            server.serve_forever()
    finally:
        running.terminate()
        running.wait(timeout=2)


def fake_profiler(mode):
    parser = argparse.ArgumentParser()
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--duration", type=int, required=True)
    parser.add_argument("--format", required=True)
    parser.add_argument("--idle", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(sys.argv[2:])
    assert args.format == "speedscope" and args.duration == 10
    assert CHANNEL.encode("ascii") in Path("/proc", str(args.pid), "cmdline").read_bytes()
    if mode == "profile-attach-error":
        print("Error: Permission denied", file=sys.stderr, flush=True)
        sys.exit(1)
    # The profiler is not the worker's ancestor. This open requires the
    # same worker-side ptrace permission that py-spy needs under Yama.
    with Path("/proc", str(args.pid), "mem").open("rb"):
        pass
    print("py-spy> Sampling process 100 times a second. Press Control-C to exit.", file=sys.stderr, flush=True)
    if mode == "profile-collection-error":
        time.sleep(0.8)
        print("Error: recording interrupted", file=sys.stderr, flush=True)
        sys.exit(1)
    time.sleep(args.duration)
    args.output.write_text(json.dumps({
        "$schema": "https://www.speedscope.app/file-format-schema.json",
        "shared": {"frames": [{"name": "worker"}]},
        "profiles": [{"type": "sampled", "samples": [[0]], "weights": [1]}],
    }))


if __name__ == "__main__":
    selected_mode = Path(__file__).with_name("mode.txt").read_text()
    if sys.argv[1] == "record":
        fake_profiler(selected_mode)
    else:
        fake_host(selected_mode)
