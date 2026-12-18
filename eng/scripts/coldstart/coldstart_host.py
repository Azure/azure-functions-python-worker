# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
"""Host process supervision and evidence for the Linux cold-start sample."""

import csv
import json
import os
from pathlib import Path
import platform
import re
import select
import signal
import subprocess
import sys
import sysconfig
import threading
import time


LOG_FILES = ("host.stdout.log", "host.stderr.log")
PROC_ROOT = Path("/proc")
GUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
HOST_MANAGER = "Microsoft.Azure.WebJobs.Script.Workers.Rpc.WebHostRpcWorkerChannelManager"
DISPATCHER = "Microsoft.Azure.WebJobs.Script.Workers.Rpc.RpcFunctionInvocationDispatcher"
WORKER_PROCESS = "Worker.rpcWorkerProcess.python."
WORKER_CHANNEL = "Worker.LanguageWorkerChannel.python."
COMPLETED = "Completed language worker channel specialization"
FAILURE = re.compile(
    r"App will not use placeholder channel|Shutting down placeholder worker|"
    r"Disposing standby channel for runtime:\s*python\b|"
    r"Reloading environment variables failed|Worker warmup failed|Assign failed|"
    r"Host startup operation has been canceled|Host initialization has failed",
    re.IGNORECASE,
)
SIMPLE_LOG = re.compile(
    r"^(trce|dbug|info|warn|fail|crit):\s+([^[]+)\[\d+\]\s*(.*)$"
)
LINUX_TRACE = "MS_FUNCTION_LOGS "


class EvidenceError(Exception):
    """A safe, fixed diagnostic; never includes process output or input values."""


def process_record(pid):
    proc = PROC_ROOT / str(pid)
    # comm is parenthesized and can contain spaces or parentheses. Field 22
    # (starttime in clock ticks) protects against a recycled numeric PID.
    stat = (proc / "stat").read_text().rsplit(")", 1)[1].split()
    if stat[0] in ("Z", "X"):
        raise ProcessLookupError
    return {
        "pid": pid,
        "parentPid": int(stat[1]),
        "startTicks": stat[19],
        "executable": os.readlink(proc / "exe"),
    }


def check_host(work):
    try:
        recorded = json.loads((work / "host.identity.json").read_text())
        current = process_record(recorded["pid"])
    except (OSError, ValueError, KeyError) as exc:
        raise EvidenceError("The recorded Host process is not running.") from exc
    if (current["startTicks"], current["executable"]) != (
        recorded["startTicks"], recorded["executable"]
    ):
        raise EvidenceError("The recorded Host process identity changed.")
    return current


def check_worker(pid, channel, host, config):
    try:
        record = process_record(pid)
        proc = PROC_ROOT / str(pid)
        args = (proc / "cmdline").read_bytes().split(b"\0")
        # Require the live process to be the Host child with the same RPC ID,
        # not merely another Python with the same version on the agent.
        index = args.index(b"--workerId")
        if (record["parentPid"] != host["pid"]
                or args[index + 1] != channel.encode("ascii")
                or record["executable"] != config["workerExecutable"]):
            raise EvidenceError("The live worker did not match the Host, channel and selected executable.")
        if config["native"]:
            mappings = (proc / "maps").read_text().splitlines()
            libraries = {line.split(maxsplit=5)[-1] for line in mappings}
            if config["pythonLibrary"] not in libraries:
                raise EvidenceError("The native worker did not map the selected interpreter's libpython.")
    except (OSError, ValueError, IndexError) as exc:
        raise EvidenceError("The worker process identity could not be verified.") from exc
    return {**record, "channelId": channel}


def read_events(work):
    """Read complete records. Flex telemetry includes debug/trace console omits."""
    events = []
    for name in LOG_FILES:
        with (work / name).open("rb") as stream:
            data = stream.read(16 * 1024 * 1024 + 1)
        if len(data) > 16 * 1024 * 1024:
            raise EvidenceError("Host console logs exceeded the evidence size limit.")
        text = data[:data.rfind(b"\n") + 1].decode("utf-8", errors="replace")
        if FAILURE.search(text):
            raise EvidenceError("Host logs show a placeholder discard or lifecycle failure.")
        telemetry, console = [], []
        header = None
        for index, line in enumerate(text.splitlines()):
            if line.startswith(LINUX_TRACE):
                row = next(csv.reader([line.removeprefix(LINUX_TRACE)]))
                if len(row) >= 8:
                    telemetry.append((index, row[5], row[0], row[7]))
                header = None
            elif line.startswith("{"):
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict) and {"Category", "LogLevel", "Message"} <= item.keys():
                    console.append((index, item["Category"], item["LogLevel"], item["Message"]))
                header = None
            elif match := SIMPLE_LOG.match(line):
                level, category, message = match.groups()
                header = (category.strip(), level)
                if message or level in ("fail", "crit"):
                    console.append((index, *header, message))
                if message:
                    header = None
            elif header and line.startswith((" ", "\t")):
                console.append((index, *header, line.strip()))
                header = None
            else:
                header = None
        if any(level in ("1", "2", "fail", "crit", "Error", "Critical")
               for _, _, level, _ in telemetry + console):
            raise EvidenceError("Host logs contain an error or critical event.")
        # Prefer Linux telemetry for duplicates; some JobHost trace events
        # (notably first invocation dispatch) are only in the regular console.
        seen_in_telemetry = {(category, message) for _, category, _, message in telemetry}
        records = telemetry + [record for record in console
                               if (record[1], record[3]) not in seen_in_telemetry]
        events.extend((name, category, level, message)
                      for _, category, level, message in sorted(records))
    return events


def find_warmed_channel(events, config):
    starts = [(category, message) for _, category, _, message in events
              if category.startswith(WORKER_PROCESS) and message.startswith("Starting worker process ")]
    if len(starts) > 1:
        raise EvidenceError("Host started more than one Python worker during the sample.")
    if not starts:
        return None
    category, command = starts[0]
    channel = category.removeprefix(WORKER_PROCESS)
    argv = re.fullmatch(r"Starting worker process with FileName:(.+?) WorkingDirectory:.* Arguments:(.*)", command)
    if (not re.fullmatch(GUID, channel)
            or not argv or argv[1] not in (config["pythonExecutable"], "python")
            or not any(f" {quote}{config['workerPath']}{quote} " in " " + argv[2]
                       for quote in ("'", '"'))
            or f" --workerId {channel} " not in argv[2] + " "):
        raise EvidenceError("Host did not log the expected Python worker launch command.")
    start_pids = [int(match[1]) for _, source, _, message in events if source == category
                  and (match := re.fullmatch(
                      re.escape(argv[1]) + r" process with Id=([1-9]\d*) started", message))]
    if len(start_pids) > 1:
        raise EvidenceError("Host logged a repeated Python worker process start.")
    added = [message for _, source, _, message in events
             if source == HOST_MANAGER
             and message.startswith("Adding WebHost language worker channel for runtime: python.")]
    if added and added != [f"Adding WebHost language worker channel for runtime: python. workerId:{channel}"]:
        raise EvidenceError("The initialized WebHost channel did not match the launched Python worker.")
    initialized = any(source == WORKER_CHANNEL + channel and
                      message == "Received WorkerInitResponse. Worker process initialized"
                      for _, source, _, message in events)
    if start_pids and added and initialized:
        return start_pids[0], channel
    return None


def check_runtime_metadata(events, channel, version):
    for _, source, _, message in events:
        if source != WORKER_CHANNEL + channel or not message.startswith("Worker metadata: "):
            continue
        # Flex telemetry renders the protobuf JSON with single quotes.
        match = re.search(r"""["']runtimeVersion["']\s*:\s*["']([^"']*)["']""", message)
        reported = match[1] if match else None
        # Classic/proxy workers can report major.minor only. The live process
        # executable (and the native library, if applicable) proves the patch.
        if reported and reported not in (version, version.rsplit(".", 1)[0]):
            raise EvidenceError("Host worker runtime metadata did not match the selected Python.")


def reload_and_invoke_observed(events, worker):
    pid, channel = worker["pid"], worker["channelId"]
    request, response = (f"{direction} FunctionEnvironmentReload{kind} "
                         f"{preposition} WorkerProcess with Pid: '{pid}'"
                         for direction, kind, preposition in
                         (("Sending", "Request", "to"), ("Received", "Response", "from")))
    reload, invoke, completed = [], [], []
    for index, (_, source, _, message) in enumerate(events):
        if source.startswith(WORKER_CHANNEL) and message.startswith((
            "Sending FunctionEnvironmentReloadRequest to WorkerProcess",
            "Received FunctionEnvironmentReloadResponse from WorkerProcess",
        )):
            if source != WORKER_CHANNEL + channel or message not in (request, response):
                raise EvidenceError("Environment reload did not target the warmed worker.")
            reload.append((index, message))
        if source == HOST_MANAGER and message == COMPLETED:
            completed.append(index)
        if source == DISPATCHER and message.startswith("Posting invocation id:"):
            if not re.fullmatch(rf"Posting invocation id:{GUID} on workerId:{channel}", message):
                raise EvidenceError("Host dispatched the first invocation to a different worker.")
            invoke.append(index)
    if ([message for _, message in reload] not in ([], [request], [request, response])
            or len(invoke) > 1 or len(completed) > 1):
        raise EvidenceError("Host logged a repeated or out-of-order specialization or invocation.")
    return bool(len(reload) == 2 and completed and invoke
                and reload[1][0] < completed[0] < invoke[0])


def wait_for_evidence(config, warmed=None, observation_seconds=6.0):
    work = Path(config["workDirectory"])
    if not Path(config["workerPath"]).resolve().is_relative_to(Path(config["workerRoot"]).resolve()):
        raise EvidenceError("The selected worker script resolves outside the explicit worker root.")
    deadline = time.monotonic() + config["timeoutSeconds"]
    stable_since = None
    while time.monotonic() < deadline:
        host = check_host(work)
        events = read_events(work)
        candidate = find_warmed_channel(events, config)
        if candidate:
            check_runtime_metadata(events, candidate[1], config["version"])
            worker = check_worker(*candidate, host, config)
            if warmed is None:
                # Don't accept the post-assignment path unless all required logs
                # are new. In particular a warmup is not an environment reload.
                if any("FunctionEnvironmentReload" in msg or msg == COMPLETED
                       for _, _, _, msg in events):
                    raise EvidenceError("Environment reload was observed before assignment.")
                worker["logOffsets"] = {name: sum(event[0] == name for event in events)
                                        for name in LOG_FILES}
                (work / "worker.pid").write_text(f"{worker['pid']}\n", encoding="ascii")
                return worker
            if any(worker[key] != warmed[key] for key in ("pid", "startTicks", "executable", "channelId")):
                raise EvidenceError("The warmed worker process or channel changed after assignment.")
            post = [event for name in LOG_FILES
                    for event in [e for e in events if e[0] == name][warmed["logOffsets"][name]:]]
            if reload_and_invoke_observed(post, worker):
                now = time.monotonic()
                if stable_since is None:
                    stable_since = now
                elif now - stable_since >= observation_seconds:
                    # The pinned Host debounces standby shutdown by five seconds.
                    return worker
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))
    raise EvidenceError(
        "Timed out waiting for positive same-worker reload and invocation evidence."
        if warmed else "Timed out waiting for positive placeholder worker readiness evidence."
    )


def probe():
    libdir = sysconfig.get_config_var("LIBDIR")
    libname = sysconfig.get_config_var("LDLIBRARY")
    library = Path(libdir, libname).resolve() if libdir and libname else None
    return {
        "implementation": sys.implementation.name,
        "machine": platform.machine(),
        "executable": str(Path(sys.executable).resolve()),
        "version": platform.python_version(),
        "numericVersion": ".".join(map(str, sys.version_info[:3])),
        "library": str(library) if library and library.is_file() else None,
    }


def copy_log(source, destination, replacements):
    for line in iter(source.readline, b""):
        for secret in replacements:
            line = line.replace(secret, b"[REDACTED]")
        destination.write(line)


def launch(config):
    # The pipeline's always-run cleanup owns the Host PID. Keep draining its
    # two pipes after the invoking pwsh step exits; never persist the raw pipes.
    os.setsid()
    os.umask(0o077)
    work = Path(config["workDirectory"])
    secrets = sorted({variant.encode("utf-8") for secret in config["redact"]
                      for variant in (secret, secret.replace("+", r"\u002B"),
                                      secret.replace('"', "'"))},
                     key=len, reverse=True)
    with (work / LOG_FILES[0]).open("xb", buffering=0) as stdout, \
            (work / LOG_FILES[1]).open("xb", buffering=0) as stderr, \
            subprocess.Popen(
                [config["hostExecutable"], "--urls", config["url"]],
                cwd=Path(config["hostExecutable"]).parent,
                env=config["environment"], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ) as host:
        pumps = [threading.Thread(target=copy_log, args=(source, destination, secrets))
                 for source, destination in ((host.stdout, stdout), (host.stderr, stderr))]
        for pump in pumps:
            pump.start()
        try:
            (work / "host.pid").write_text(f"{host.pid}\n", encoding="ascii")
            try:
                record = process_record(host.pid)
            except OSError:
                record = None  # The Host may have already exited. Still drain its logs.
            if record:
                partial = work / "host.identity.partial"
                partial.write_text(json.dumps(record), encoding="utf-8")
                partial.replace(work / "host.identity.json")
            host.wait()
        finally:
            if host.poll() is None:
                host.kill()
            for pump in pumps:
                pump.join()


def cleanup(work):
    identity = work / "host.identity.json"
    if not identity.is_file():
        return
    recorded = json.loads(identity.read_text())
    pid = recorded["pid"]
    if type(pid) is not int or pid < 2:
        raise EvidenceError("Invalid recorded Host PID.")
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return
    try:
        try:
            current = process_record(pid)
        except (FileNotFoundError, ProcessLookupError):
            return
        if current != recorded:
            raise EvidenceError("Refusing to stop a process that does not match the recorded Host.")
        poll = select.poll()
        poll.register(fd, select.POLLIN)
        signal.pidfd_send_signal(fd, signal.SIGTERM)
        if not poll.poll(5000):
            signal.pidfd_send_signal(fd, signal.SIGKILL)
            if not poll.poll(5000):
                raise EvidenceError("The recorded Host did not stop.")
    except ProcessLookupError:
        pass
    finally:
        os.close(fd)


def main():
    try:
        action = sys.argv[1]
        config = json.load(sys.stdin)
        if action == "launch":
            launch(config)
            return 0
        if action == "cleanup":
            cleanup(Path(config["workDirectory"]))
            return 0
        if action == "probe":
            result = probe()
        elif action == "warm":
            result = wait_for_evidence(config)
        elif action == "reuse":
            result = wait_for_evidence(config, warmed=config["warmed"])
        else:
            raise EvidenceError("Invalid benchmark helper action.")
        print(json.dumps(result, ensure_ascii=True))
    except EvidenceError as exc:
        print(json.dumps({"error": str(exc)}))
        return 1
    except Exception:
        # Process/IO exceptions can include untrusted environment or log text.
        print('{"error":"Cold-start helper could not complete its operation."}')
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
