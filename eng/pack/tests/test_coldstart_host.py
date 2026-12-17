# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
"""Assignment format, evidence gates, and CLI contract without Azure services."""

import base64
from decimal import Decimal
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess
import sys
import threading

import pytest


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "coldstart"
PWSH = shutil.which("pwsh")
requires_pwsh = pytest.mark.skipif(not PWSH, reason="PowerShell 7 is required")
requires_linux = pytest.mark.skipif(
    sys.platform != "linux" or platform.machine() != "x86_64",
    reason="the end-to-end entrypoint requires Linux x64 and /proc",
)
spec = importlib.util.spec_from_file_location("coldstart_host", SCRIPTS / "coldstart_host.py")
host = importlib.util.module_from_spec(spec)
spec.loader.exec_module(host)

CHANNEL = "12345678-9abc-4def-89ab-0123456789ab"
OTHER_CHANNEL = "12345678-9abc-4def-89ab-0123456789ac"
WORKER_PID = 1234


def invoke_powershell(code):
    env = os.environ | {"COLDSTART_TEST_SCRIPTS": str(SCRIPTS)}
    return subprocess.run(
        [PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", code],
        capture_output=True, encoding="utf-8", timeout=15, env=env, check=True,
    )


@requires_pwsh
def test_assignment_round_trip_and_exact_wire_format():
    result = invoke_powershell(r"""
        $ErrorActionPreference = 'Stop'
        . (Join-Path $env:COLDSTART_TEST_SCRIPTS 'encrypt-coldstart-assignment.ps1')
        $key = New-ColdstartAssignmentKey
        $key2 = New-ColdstartAssignmentKey
        $hex = [Convert]::ToHexString($key)
        $base64 = [Convert]::ToBase64String($key)
        $fromHex = ConvertFrom-ColdstartAssignmentKey $hex.ToLowerInvariant()
        $fromBase64 = ConvertFrom-ColdstartAssignmentKey $base64
        $context = '{"siteId":1,"siteName":"coldstart-python","environment":{"AzureWebJobsScriptRoot":"/tmp/app",' +
            '"PYTHON_ENABLE_INIT_INDEXING":"1","SETTING":"' + [char]0x03bb + '"}}'
        $token = Protect-ColdstartAssignmentContext $context $fromHex
        $another = Protect-ColdstartAssignmentContext $context $fromBase64
        $aligned = Protect-ColdstartAssignmentContext '0123456789abcdef' $key
        function Unprotect([string]$wire, [bool]$rawPadding) {
            $parts = $wire.Split('.')
            $cipher = [Convert]::FromBase64String($parts[1])
            $aes = [Security.Cryptography.Aes]::Create()
            $aes.Key = $key
            $aes.IV = [Convert]::FromBase64String($parts[0])
            if ($rawPadding) { $aes.Padding = [Security.Cryptography.PaddingMode]::None }
            $decryptor = $aes.CreateDecryptor()
            try {
                return [Convert]::ToBase64String($decryptor.TransformFinalBlock($cipher, 0, $cipher.Length))
            } finally { $decryptor.Dispose(); $aes.Dispose() }
        }
        @{
            key = $base64; otherKey = [Convert]::ToBase64String($key2)
            tokens = @($token, $another); aligned = $aligned
            equal = $token -cne $another -and
                [Convert]::ToBase64String($fromHex) -ceq [Convert]::ToBase64String($fromBase64)
            context = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($context))
            decrypted = Unprotect $token $false
            unpaddedBlock = Unprotect $aligned $true
        } | ConvertTo-Json -Compress
    """)
    values = json.loads(result.stdout)
    key, second_key = (base64.b64decode(values[k], validate=True) for k in ("key", "otherKey"))
    assert len(key) == len(second_key) == 32
    assert key != second_key
    assert values["equal"] and values["context"] == values["decrypted"]
    context = json.loads(base64.b64decode(values["decrypted"]))
    assert context["environment"]["SETTING"] == "\u03bb"
    assert context["environment"]["PYTHON_ENABLE_INIT_INDEXING"] == "1"
    ivs = []
    for token in [*values["tokens"], values["aligned"]]:
        iv, ciphertext, digest = (base64.b64decode(part, validate=True) for part in token.split("."))
        assert len(iv) == 16 and len(ciphertext) >= 16 and len(ciphertext) % 16 == 0
        assert digest == hashlib.sha256(key).digest()
        ivs.append(iv)
    assert len(set(ivs)) == 3
    assert base64.b64decode(values["unpaddedBlock"]) == b"0123456789abcdef" + b"\x10" * 16


@requires_pwsh
def test_assignment_rejects_bad_keys_and_reserved_overrides():
    result = invoke_powershell(r"""
        $ErrorActionPreference = 'Stop'
        . (Join-Path $env:COLDSTART_TEST_SCRIPTS 'encrypt-coldstart-assignment.ps1')
        . (Join-Path $env:COLDSTART_TEST_SCRIPTS 'coldstart-host.ps1')
        foreach ($badKey in @('', '!not-base64!', ('Z' * 64), ('0' * 48),
                [Convert]::ToBase64String([byte[]]::new(31)),
                [Convert]::ToBase64String([byte[]]::new(33)))) {
            try { $null = ConvertFrom-ColdstartAssignmentKey $badKey }
            catch { continue }
            throw 'Invalid key was accepted.'
        }
        foreach ($case in @(@{text='{}'; size=31}, @{text=''; size=32}, @{text='   '; size=32})) {
            try { $null = Protect-ColdstartAssignmentContext $case.text ([byte[]]::new($case.size)) }
            catch { continue }
            throw 'Invalid encryption input was accepted.'
        }
        foreach ($bad in @('null', '[]', 'not json', '{"languageWorkers__python__arguments":"-X"}',
                '{"AzureWebJobsScriptRoot":"/other"}', '{"WEBSITE_RUN_FROM_PACKAGE":"0"}',
                '{"PYTHONPROFILEIMPORTTIME":"1"}', '{"PYTHON_ENABLE_INIT_INDEXING":1}')) {
            try { $null = New-ColdstartAssignmentEnvironment '/tmp/app' $bad }
            catch { continue }
            throw 'Invalid override was accepted.'
        }
        New-ColdstartAssignmentEnvironment '/tmp/app' '{"PYTHON_ENABLE_INIT_INDEXING":"1"}' |
            ConvertTo-Json -Compress
    """)
    assert json.loads(result.stdout) == {
        "AzureWebJobsScriptRoot": "/tmp/app",
        "WEBSITE_RUN_FROM_PACKAGE": "1",
        "PYTHON_ENABLE_INIT_INDEXING": "1",
    }


def event(category, message, level="Debug"):
    return host.LOG_FILES[0], category, level, message


@pytest.fixture
def evidence(tmp_path):
    config = {
        "workDirectory": str(tmp_path),
        "workerRoot": "/artifact path",
        "workerPath": "/artifact path/3.12/LINUX/X64/worker.py",
        "pythonExecutable": "/selected python/bin/python",
        "timeoutSeconds": 0.6,
        "version": "3.12.8",
    }
    worker = {"pid": WORKER_PID, "startTicks": "123", "channelId": CHANNEL, "executable": "/selected python"}
    launch = [
        event(host.WORKER_PROCESS + CHANNEL,
              f'Starting worker process with FileName:{config["pythonExecutable"]} WorkingDirectory:/tmp '
              f'Arguments:-X no_debug_ranges "{config["workerPath"]}" --host 127.0.0.1 --workerId {CHANNEL}'),
        event(host.WORKER_PROCESS + CHANNEL,
              f'{config["pythonExecutable"]} process with Id={WORKER_PID} started'),
        event(host.WORKER_CHANNEL + CHANNEL, "Received WorkerInitResponse. Worker process initialized"),
        event(host.HOST_MANAGER, f"Adding WebHost language worker channel for runtime: python. workerId:{CHANNEL}"),
        event(host.WORKER_CHANNEL + CHANNEL, 'Worker metadata: {"runtimeVersion":"3.12"}'),
    ]
    specialization = [
        event(host.WORKER_CHANNEL + CHANNEL,
              f"Sending FunctionEnvironmentReloadRequest to WorkerProcess with Pid: '{WORKER_PID}'"),
        event(host.WORKER_CHANNEL + CHANNEL, "Received FunctionEnvironmentReloadRequest, request ID: fixture"),
        event(host.WORKER_CHANNEL + CHANNEL,
              f"Received FunctionEnvironmentReloadResponse from WorkerProcess with Pid: '{WORKER_PID}'"),
        event(host.HOST_MANAGER, host.COMPLETED),
        event(host.DISPATCHER, f"Posting invocation id:{OTHER_CHANNEL} on workerId:{CHANNEL}", "Trace"),
    ]
    return config, worker, launch, specialization


def install_events(tmp_path, events):
    for name in host.LOG_FILES:
        (tmp_path / name).write_text(
            "".join(json.dumps({"Category": category, "LogLevel": level, "Message": message}) + "\n"
                    for stream, category, level, message in events if stream == name),
            encoding="utf-8",
        )


def test_same_worker_requires_positive_warm_reload_and_invocation(tmp_path, evidence, monkeypatch):
    config, worker, launch, specialization = evidence
    monkeypatch.setattr(host, "check_host", lambda _: {"pid": 42})
    monkeypatch.setattr(host, "check_worker", lambda *args: dict(worker))
    install_events(tmp_path, launch)
    warmed = host.wait_for_evidence(config)
    assert (tmp_path / "worker.pid").read_text().strip() == str(WORKER_PID)
    install_events(tmp_path, launch + specialization)
    assert host.wait_for_evidence(config, warmed, observation_seconds=0.01) == worker

    install_events(tmp_path, launch + specialization[:-1])
    with pytest.raises(host.EvidenceError, match="Timed out"):
        host.wait_for_evidence(config, warmed, observation_seconds=0)


@pytest.mark.parametrize("event_index", [0, 1, 2, 3])
def test_missing_warm_evidence_is_rejected(evidence, event_index):
    config, _, launch, _ = evidence
    assert host.find_warmed_channel(launch[:event_index] + launch[event_index + 1:], config) is None


def test_native_worker_requires_selected_library_parent_and_channel(tmp_path, monkeypatch):
    proc = tmp_path / str(WORKER_PID)
    proc.mkdir()
    monkeypatch.setattr(host, "PROC_ROOT", tmp_path)
    record = {"pid": WORKER_PID, "startTicks": "123", "parentPid": 42, "executable": "/worker/r2p2"}
    monkeypatch.setattr(host, "process_record", lambda _: record)
    config = {"native": True, "pythonLibrary": "/selected/libpython3.15.so", "workerExecutable": "/worker/r2p2"}
    (proc / "cmdline").write_bytes(b"r2p2\0--workerId\0" + CHANNEL.encode("ascii") + b"\0")
    (proc / "maps").write_text("00400000-004ad000 r-xp 00000000 08:02 173521 /other/libpython3.15.so\n")
    with pytest.raises(host.EvidenceError, match="libpython"):
        host.check_worker(WORKER_PID, CHANNEL, {"pid": 42}, config)
    (proc / "maps").write_text("00400000-004ad000 r-xp 00000000 08:02 173521 /selected/libpython3.15.so\n")
    with pytest.raises(host.EvidenceError, match="live worker did not match"):
        host.check_worker(WORKER_PID, CHANNEL, {"pid": 43}, config)
    with pytest.raises(host.EvidenceError, match="live worker did not match"):
        host.check_worker(WORKER_PID, OTHER_CHANNEL, {"pid": 42}, config)
    assert host.check_worker(WORKER_PID, CHANNEL, {"pid": 42}, config) == record | {"channelId": CHANNEL}


def test_restart_or_wrong_pid_channel_version_rejected(evidence):
    config, worker, launch, specialization = evidence
    with pytest.raises(host.EvidenceError, match="more than one"):
        host.find_warmed_channel([*launch, launch[0]], config)
    with pytest.raises(host.EvidenceError, match="reload did not target"):
        wrong_reload = event(host.WORKER_CHANNEL + CHANNEL,
                             "Received FunctionEnvironmentReloadResponse from WorkerProcess with Pid: '4567'")
        host.reload_and_invoke_observed([*specialization[:2], wrong_reload, *specialization[3:]], worker)
    with pytest.raises(host.EvidenceError, match="different worker"):
        wrong_worker = event(host.DISPATCHER, f"Posting invocation id:{CHANNEL} on workerId:{OTHER_CHANNEL}")
        host.reload_and_invoke_observed([*specialization[:-1], wrong_worker], worker)
    with pytest.raises(host.EvidenceError, match="runtime metadata"):
        host.check_runtime_metadata(
            [event(host.WORKER_CHANNEL + CHANNEL, 'Worker metadata: {"runtimeVersion":"3.13"}')],
            CHANNEL, config["version"],
        )
    with pytest.raises(host.EvidenceError, match="out-of-order"):
        host.reload_and_invoke_observed(specialization[1:], worker)
    assert not host.reload_and_invoke_observed(
        [*specialization[:2], specialization[3], specialization[2], specialization[4]], worker,
    )


def test_flex_telemetry_and_console_only_dispatch_are_combined(tmp_path, evidence):
    _, worker, _, specialization = evidence
    install_events(tmp_path, [])
    trace = []
    for _, category, _, message in specialization[:-1]:
        trace.append(f'MS_FUNCTION_LOGS 5,,coldstart-python,,,{category},"","{message}",42.42.42.4242\n')
        trace.append(f"dbug: {category}[0]\n      {message}\n")  # duplicate provider
    _, category, _, message = specialization[-1]
    trace.append(f"trce: {category}[0]\n      {message}\n")
    (tmp_path / host.LOG_FILES[0]).write_text("".join(trace))
    assert host.reload_and_invoke_observed(host.read_events(tmp_path), worker)


@pytest.mark.parametrize("message", [
    "App will not use placeholder channel - ReadOnly: False. NoCompat: True.",
    "Shutting down placeholder worker. Worker is not compatible for runtime: python",
    "Reloading environment variables failed",
])
def test_forbidden_logs_from_either_stream(tmp_path, message):
    install_events(tmp_path, [])
    (tmp_path / host.LOG_FILES[1]).write_text(f"dbug: {host.HOST_MANAGER}[0]\n      {message}\n")
    with pytest.raises(host.EvidenceError, match="discard or lifecycle failure"):
        host.read_events(tmp_path)


def test_delayed_shutdown_and_same_pid_replacement(tmp_path, evidence, monkeypatch):
    config, worker, launch, specialization = evidence
    monkeypatch.setattr(host, "check_host", lambda _: {"pid": 42})
    monkeypatch.setattr(host, "check_worker", lambda *args: dict(worker))
    install_events(tmp_path, launch)
    warmed = host.wait_for_evidence(config)
    install_events(tmp_path, launch + specialization)

    def emit_discard():
        with (tmp_path / host.LOG_FILES[1]).open("a") as stream:
            stream.write("Disposing standby channel for runtime:python\n")

    delayed = threading.Timer(0.15, emit_discard)
    delayed.start()
    try:
        with pytest.raises(host.EvidenceError, match="discard"):
            host.wait_for_evidence(config, warmed, observation_seconds=0.45)
    finally:
        delayed.join()
    install_events(tmp_path, launch + specialization)
    monkeypatch.setattr(host, "check_worker", lambda *args: worker | {"startTicks": "999"})
    with pytest.raises(host.EvidenceError, match="process or channel changed"):
        host.wait_for_evidence(config, warmed, observation_seconds=0)


def exercise_sample(tmp_path, mode, *options):
    fixture = Path(__file__).with_name("test_coldstart_host_fixture.py")
    app = tmp_path / "app"
    app.mkdir()
    (app / "host.json").write_text("{}")
    workers = tmp_path / "worker tree"
    worker = workers / f"{sys.version_info.major}.{sys.version_info.minor}" / "LINUX" / "X64"
    worker.mkdir(parents=True)
    (workers / "worker.config.json").write_text("{}")
    (worker / "worker.py").write_text("import time; time.sleep(120)\n")
    exe = tmp_path / "fake Host"
    exe.write_text(f"#!{sys.executable}\n" + fixture.read_text(encoding="utf-8"), encoding="utf-8")
    exe.chmod(0o755)
    (tmp_path / "mode.txt").write_text(mode)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    work = tmp_path / "sample"
    site = tmp_path / "site"
    site.mkdir()
    args = [
        PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(SCRIPTS / "invoke-coldstart.ps1"),
        "-HostExecutable", str(exe), "-WorkerRoot", str(workers), "-PythonExecutable", sys.executable,
        "-PythonVersion", platform.python_version(), "-AppRoot", str(app), "-SiteRoot", str(site),
        "-WorkDirectory", str(work),
        "-InstanceId", "1", "-Port", str(port), "-WarmupTimeoutSeconds", "5", "-RequestTimeoutSeconds", "1",
        "-OverallTimeoutSeconds", "22", "-AssignmentEnvironmentJson", '{"PYTHON_ENABLE_INIT_INDEXING":"1"}',
    ]
    if "profile" not in mode:
        args += ["-ResultFile", str(tmp_path / "result" / "sample.json")]
    if "profile" in mode:
        collector = tmp_path / "fake py-spy"
        shutil.copy(exe, collector)
        args += ["-ProfileOnly", "-PySpyExecutable", str(collector), "-ProfileDurationSeconds", "10"]
    env = {k: v for k, v in os.environ.items()
           if k not in ("TF_BUILD", "BUILD_SOURCEVERSION", "COLDSTART_HOST_COMMIT")}
    # Confirm the sample ignores ambient argument overrides.
    env["languageWorkers__python__arguments"] = "-m not_a_worker"
    try:
        result = subprocess.run(args + list(options), capture_output=True, encoding="utf-8", timeout=30, env=env)
    finally:
        host.cleanup(work)
        host.cleanup(work)
    outputs = dict(re.findall(r"^##vso\[task\.setvariable variable=(\w+);isOutput=true\](.*)$",
                              result.stdout, re.MULTILINE))
    return result, outputs, work


@requires_pwsh
@requires_linux
@pytest.mark.parametrize("mode", ["ok", "accepted"])
def test_linux_sample_outputs_match_exact_decimal_sum(tmp_path, mode):
    result, outputs, work = exercise_sample(tmp_path, mode)
    assert result.returncode == 0, result.stderr
    assert outputs["placeholderHit"] == "true"
    values = [outputs[k] for k in ("assignLatency", "coldStartLatency", "totalLatency")]
    assert all(re.fullmatch(r"\d+\.\d{6,}", value) for value in values)
    assign, get, total = map(Decimal, values)
    assert assign > 0 and get > 0 and total == assign + get
    metadata = json.loads(outputs["sampleMetadata"])
    assert metadata["latencyUnit"] == "ms" and metadata["pythonVersion"] == platform.python_version()
    assert metadata["agentImage"] == outputs["agentImage"] and metadata["cpuCount"] == int(outputs["cpuCount"])
    assert metadata["workerChannelId"] == CHANNEL and metadata["workerPid"] == int((work / "worker.pid").read_text())
    assert metadata["hostPid"] == int((work / "host.pid").read_text())
    assert (tmp_path / "site" / "host.json").read_text() == "{}"
    if "profile" not in mode:
        stored = json.loads((tmp_path / "result" / "sample.json").read_text())
        keys = ("coldStartLatency", "assignLatency", "totalLatency", "placeholderHit", "cpuCount")
        assert {k: stored[k] for k in keys} == {k: outputs[k] for k in keys}
    assert (work / "host.stderr.log").is_file()
    logs = (work / "host.stdout.log").read_text()
    assert "secret test fixture key [REDACTED]" in logs
    assert "secret test fixture context [REDACTED]" in logs
    assert not list(work.glob("py-spy*"))


@requires_pwsh
@requires_linux
@pytest.mark.parametrize(("mode", "error"), [
    ("assignment-status", "Assignment returned HTTP 204; expected 200 or 202"),
    ("assignment-timeout", "Assignment request timed out"),
    ("invocation-status", "First Hello GET returned HTTP 302; expected 200"),
    ("invocation-timeout", "First Hello GET request timed out"),
    ("delayed-discard", "discard or lifecycle failure"),
])
def test_linux_sample_rejects_invalid_requests_and_reuse(tmp_path, mode, error):
    result, outputs, _ = exercise_sample(tmp_path, mode)
    assert result.returncode != 0 and error in result.stderr, result.stderr
    assert outputs == {"placeholderHit": "false"}
    assert not (tmp_path / "result").exists()


@requires_pwsh
@requires_linux
@pytest.mark.parametrize("mode", ["profile-ok", "profile-attach-error", "profile-collection-error"])
def test_linux_profile_never_emits_latency(tmp_path, mode):
    result, outputs, work = exercise_sample(tmp_path, mode)
    assert not (work / "worker.speedscope.partial").exists()
    if mode == "profile-ok":
        assert result.returncode == 0, result.stderr
        assert outputs == {"profilePath": str(work / "worker.speedscope.json")}
        assert (work / "worker.speedscope.json").is_file()
    else:
        assert result.returncode != 0 and "py-spy" in result.stderr, result.stderr
        if mode == "profile-attach-error":
            assert "Linux denied py-spy access" in result.stderr
        assert not outputs and not (work / "worker.speedscope.json").exists()
