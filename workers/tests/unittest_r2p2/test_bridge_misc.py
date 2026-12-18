# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
#
# Small pure-function tests: log-level mapping, System-vs-User category routing,
# and the worker version fallback. These mirror proxy_worker/logging.py behavior
# the R2P2 bridge reproduces.

import builtins
import importlib.util
import logging
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import bridge


def test_level_to_rpc_mapping():
    assert bridge._level_to_rpc(logging.CRITICAL) == bridge._LOG_LEVEL_CRITICAL
    assert bridge._level_to_rpc(logging.ERROR) == bridge._LOG_LEVEL_ERROR
    assert bridge._level_to_rpc(logging.WARNING) == bridge._LOG_LEVEL_WARNING
    assert bridge._level_to_rpc(logging.INFO) == bridge._LOG_LEVEL_INFO
    assert bridge._level_to_rpc(logging.DEBUG) == bridge._LOG_LEVEL_DEBUG
    # Below DEBUG still maps to the lowest (Debug) level.
    assert bridge._level_to_rpc(1) == bridge._LOG_LEVEL_DEBUG


def test_is_system_log_category():
    assert bridge._is_system_log_category("azure_functions_runtime")
    assert bridge._is_system_log_category("azure_functions_runtime.dispatcher")
    assert bridge._is_system_log_category("azure.functions")
    assert bridge._is_system_log_category("azure.functions.something")
    # Customer code logs (root or their own names) are User logs.
    assert not bridge._is_system_log_category("root")
    assert not bridge._is_system_log_category("my_app.module")


def test_worker_version_unknown_without_runtime(monkeypatch):
    monkeypatch.setattr(bridge, "_rt", None)
    assert bridge._worker_version() == "unknown"


def test_worker_version_reads_runtime_version(monkeypatch):
    fake_rt = SimpleNamespace(version=SimpleNamespace(VERSION="9.9.9"))
    monkeypatch.setattr(bridge, "_rt", fake_rt)
    assert bridge._worker_version() == "9.9.9"


def test_restored_python_executable_allows_multiprocessing_spawn(tmp_path):
    script = """
import os
import sys

python_executable = sys.executable
sys.executable = 'r2p2'
sys._base_executable = 'r2p2'
import multiprocessing
import multiprocessing.spawn
import bridge
os.environ['AZURE_FUNCTIONS_WORKER_PYTHON_EXECUTABLE'] = python_executable
bridge._restore_python_executable()

assert sys.executable == python_executable
assert sys._base_executable == python_executable
assert multiprocessing.spawn.get_executable() == python_executable
assert 'AZURE_FUNCTIONS_WORKER_PYTHON_EXECUTABLE' not in os.environ
process = multiprocessing.get_context('spawn').Process(target=os.getpid)
process.start()
process.join(30)
if process.is_alive():
    process.kill()
    process.join()
assert process.exitcode == 0, process.exitcode
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(Path(bridge.__file__).parent),
                    env.get("PYTHONPATH")) if p)
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=tmp_path,
        env=env,
    )
    assert result.returncode == 0, (
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}")


def test_tuple_to_datum_wraps_typed_data_collections(monkeypatch):
    monkeypatch.setattr(
        bridge, "_Datum",
        lambda value, kind: SimpleNamespace(value=value, type=kind))

    string_datum = bridge._tuple_to_datum(
        ("collection_string", ["first", "second"]))
    bytes_datum = bridge._tuple_to_datum(
        ("collection_bytes", [b"first", b"second"]))

    assert string_datum.value.string == ["first", "second"]
    assert string_datum.value.bytes == []
    assert bytes_datum.value.bytes == [b"first", b"second"]
    assert bytes_datum.value.string == []


def test_invoke_native_forwards_retry_context(monkeypatch):
    captured = {}

    def run_invocation_sync(*args):
        captured["args"] = args
        return (True, True, None, [], None, None)

    native = SimpleNamespace(run_invocation_sync=run_invocation_sync)
    monkeypatch.setattr(bridge, "_ensure_native", lambda: native)

    result = bridge.invoke_native(
        "function-id", "invocation-id", [], {}, "trace-parent", "trace-state",
        {"retry_count": 2, "max_retry_count": 3,
         "exception": {"message": "previous attempt failed",
                       "stack_trace": "stack", "source": "host",
                       "type": "ExampleError"}})

    assert result == (True, None, [], None, None)
    assert captured["args"][6:8] == (2, 3)
    retry_exception = captured["args"][8]
    assert retry_exception.message == "previous attempt failed"
    assert retry_exception.stack_trace == "stack"
    assert retry_exception.source == "host"
    assert retry_exception.type == "ExampleError"


def test_nullable_timestamp_uses_r2p2_adapter_without_protobuf(monkeypatch):
    real_import = builtins.__import__

    def import_without_protobuf(name, *args, **kwargs):
        if name.startswith("google.protobuf"):
            raise AssertionError("R2P2 must not import protobuf")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_protobuf)

    repo_root = Path(__file__).resolve().parents[3]
    converter_paths = (
        repo_root.joinpath("runtimes", "v1", "azure_functions_runtime_v1",
                           "bindings", "nullable_converters.py"),
        repo_root.joinpath("runtimes", "v2", "azure_functions_runtime",
                           "bindings", "nullable_converters.py"),
    )

    for index, converter_path in enumerate(converter_paths):
        spec = importlib.util.spec_from_file_location(
            f"r2p2_nullable_converters_{index}", converter_path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        converted = module.to_nullable_timestamp(
            1234, "cookie.expires", bridge.protos)

        assert converted.to_dict() == {"seconds": 1234}
