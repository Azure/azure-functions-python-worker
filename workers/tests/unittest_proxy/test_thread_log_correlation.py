# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.

import asyncio
import contextlib
import contextvars
import gc
import importlib
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import types
import weakref
from concurrent.futures import ThreadPoolExecutor

import pytest

from proxy_worker import dispatcher, protos


pytestmark = pytest.mark.skipif(
    sys.version_info < (3, 13), reason="The proxy runtimes require Python 3.13+")


@contextlib.contextmanager
def _isolated_harness(runtime_name, monkeypatch):
    runtime = importlib.import_module(runtime_name)
    context_module = importlib.import_module(
        f"{runtime_name}.bindings.context")
    events = importlib.import_module(f"{runtime_name}.handle_event")
    functions = importlib.import_module(f"{runtime_name}.functions")

    # Do not let another test's invocation, thread registry, or runtime TLS
    # influence these results (or leave our own state behind).
    monkeypatch.setattr(dispatcher, "_library_worker", runtime)
    monkeypatch.setattr(
        dispatcher, "_library_worker_has_cv",
        hasattr(runtime, "invocation_id_cv"))
    monkeypatch.setattr(dispatcher, "_current_invocation_id", None)
    monkeypatch.setattr(dispatcher, "_thread_invocation_registry", {})
    monkeypatch.setattr(dispatcher, "_invocation_id_local", threading.local())
    # Keep the runtime's actual TLS behavior, including per-write provenance,
    # while giving each test its own isolated instance.
    runtime_tls = type(context_module._invocation_id_local)()
    monkeypatch.setattr(context_module, "_invocation_id_local", runtime_tls)

    context_vars = [
        cv for cv in (
            getattr(runtime, "invocation_id_cv", None),
            getattr(dispatcher, "_invocation_id_cv", None),
        ) if cv is not None
    ]
    tokens = [(cv, cv.set(None)) for cv in context_vars]
    loop = asyncio.new_event_loop()
    worker = dispatcher.Dispatcher(loop, "localhost", 7071,
                                   "worker", "request", 5.0)
    monkeypatch.setattr(dispatcher.DispatcherMeta,
                        "__current_dispatcher__", worker)
    handler = dispatcher.AsyncLoggingHandler()
    # A standalone customer logger exercises the real logging handler without
    # adding or removing handlers on the process-wide root logger.
    logger = logging.Logger("customer.issue1860", logging.INFO)
    logger.addHandler(handler)

    try:
        yield types.SimpleNamespace(
            runtime=runtime, context=context_module, events=events,
            functions=functions, worker=worker, logger=logger, loop=loop,
            monkeypatch=monkeypatch)
    finally:
        logger.removeHandler(handler)
        handler.close()
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()
        for cv, token in reversed(tokens):
            cv.reset(token)


@pytest.fixture(params=[
    "azure_functions_runtime_v1",
    "azure_functions_runtime",
], ids=["v1", "v2"])
def harness(request, monkeypatch):
    with _isolated_harness(request.param, monkeypatch) as state:
        yield state


@contextlib.contextmanager
def _child_harness(runtime_name):
    with pytest.MonkeyPatch.context() as monkeypatch:
        with _isolated_harness(runtime_name, monkeypatch) as state:
            yield state


def _context(harness, invocation_id):
    request = protos.InvocationRequest(invocation_id=invocation_id)
    return harness.context.get_context(request, "function", "/function")


def _unversioned_runtime(invocation_id_cv=None):
    # Do not copy the current runtime's capability into this older/custom
    # runtime: its original fallback behavior is intentionally unchanged.
    runtime = types.ModuleType("issue1860_unversioned_runtime")
    if invocation_id_cv is not None:
        runtime.invocation_id_cv = invocation_id_cv
    return runtime


def _rpc_logs(harness):
    logs = []
    while True:
        try:
            message = harness.worker._grpc_resp_queue.get_nowait()
        except queue.Empty:
            return logs
        assert message.HasField("rpc_log")
        logs.append((message.rpc_log.message, message.rpc_log.invocation_id))


def _run_threads(*functions):
    errors = queue.Queue()

    def run(function):
        try:
            function()
        except BaseException as exc:
            errors.put(exc)

    threads = [threading.Thread(target=run, args=(function,), daemon=True)
               for function in functions]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads)
    if not errors.empty():
        raise errors.get_nowait()


def _register_async_function(harness, function):
    # Use the runtime's real invocation handler and context construction; only
    # supply a function registry and the protos normally supplied at worker init.
    fields = {
        "func": function,
        "name": "issue1860",
        "directory": "/function",
        "function_id": "function-id",
        "requires_context": True,
        "is_async": True,
        "has_return": False,
        "is_http_func": False,
        "deferred_bindings_enabled": False,
        "settlement_client_arg": None,
        "input_types": {},
        "output_types": {},
        "return_type": None,
        "trigger_metadata": None,
    }
    info = harness.functions.FunctionInfo(
        **{name: fields[name] for name in harness.functions.FunctionInfo._fields})
    registry = harness.functions.Registry()
    registry._functions["function-id"] = info
    harness.monkeypatch.setattr(harness.events, "_functions", registry)
    harness.monkeypatch.setattr(harness.events, "protos", protos)
    harness.monkeypatch.setattr(
        harness.events.otel_manager, "get_azure_monitor_available", lambda: False)
    harness.monkeypatch.setattr(
        harness.events.otel_manager, "get_otel_libs_available", lambda: False)


def _request(invocation_id):
    return protos.StreamingMessage(
        request_id="request-" + invocation_id,
        invocation_request=protos.InvocationRequest(
            invocation_id=invocation_id, function_id="function-id"))


def _run_with_dispatcher_tasks(harness, scenario):
    async def run():
        loop = asyncio.get_running_loop()
        previous_factory = loop.get_task_factory()
        loop.set_task_factory(
            lambda loop, coro, context=None, **kwargs:
            dispatcher.ContextEnabledTask(coro, loop=loop, context=context,
                                          **kwargs))
        try:
            return await scenario(loop)
        finally:
            loop.set_task_factory(previous_factory)

    return harness.loop.run_until_complete(run())


def test_documented_manual_thread_correlates_runtime_context(harness):
    context = _context(harness, "manual-invocation")

    def customer_thread():
        # The documented customer pattern; this is the runtime's real TLS.
        context.thread_local_storage.invocation_id = context.invocation_id
        harness.logger.info("manual thread")

    _run_threads(customer_thread)
    assert _rpc_logs(harness) == [("manual thread", "manual-invocation")]


def test_thread_stamp_correlates_its_event_loop_task(harness):
    context = _context(harness, "manual-invocation")

    def customer_thread():
        context.thread_local_storage.invocation_id = context.invocation_id
        try:
            async def log():
                harness.logger.info("thread event loop")

            asyncio.run(log())
        finally:
            context.thread_local_storage.invocation_id = None

    _run_threads(customer_thread)
    assert _rpc_logs(harness) == [("thread event loop", "manual-invocation")]


def test_simultaneous_manual_threads_keep_distinct_ids(harness):
    # A process-global "most recent" ID must not override a thread's own ID.
    dispatcher.set_current_invocation_id("invocation-B")
    barrier = threading.Barrier(2)
    contexts = [_context(harness, "invocation-A"),
                _context(harness, "invocation-B")]

    def customer_thread(context):
        context.thread_local_storage.invocation_id = context.invocation_id
        barrier.wait(timeout=5)
        harness.logger.info("thread-%s", context.invocation_id)

    _run_threads(*(lambda context=context: customer_thread(context)
                   for context in contexts))
    logs = _rpc_logs(harness)
    assert len(logs) == 2
    assert dict(logs) == {
        "thread-invocation-A": "invocation-A",
        "thread-invocation-B": "invocation-B",
    }


def test_simultaneous_dispatcher_invocations_keep_distinct_ids(harness):
    barrier = threading.Barrier(2)
    thread_ids = {}
    errors = queue.Queue()

    async def customer_function(context):
        loop = asyncio.get_running_loop()
        done = asyncio.Event()
        harness.logger.info("main-before-%s", context.invocation_id)

        def customer_thread():
            try:
                context.thread_local_storage.invocation_id = context.invocation_id
                thread_ids[context.invocation_id] = threading.get_ident()
                barrier.wait(timeout=5)
                harness.logger.info("thread-%s", context.invocation_id)
            except BaseException as exc:
                errors.put(exc)
            finally:
                loop.call_soon_threadsafe(done.set)

        thread = threading.Thread(target=customer_thread, daemon=True)
        thread.start()
        await asyncio.wait_for(done.wait(), timeout=10)
        thread.join(timeout=1)
        harness.logger.info("main-after-%s", context.invocation_id)

    _register_async_function(harness, customer_function)

    async def scenario(loop):
        tasks = [loop.create_task(
            harness.worker._handle__invocation_request(_request(invocation_id)))
            for invocation_id in ("invocation-A", "invocation-B")]
        return await asyncio.gather(*tasks)

    responses = _run_with_dispatcher_tasks(harness, scenario)
    if not errors.empty():
        raise errors.get_nowait()
    assert all(
        response.invocation_response.result.status == protos.StatusResult.Success
        for response in responses)
    assert thread_ids["invocation-A"] != thread_ids["invocation-B"]
    logs = _rpc_logs(harness)
    assert len(logs) == 6
    assert dict(logs) == {
        f"{prefix}-invocation-{suffix}": f"invocation-{suffix}"
        for prefix in ("main-before", "thread", "main-after")
        for suffix in ("A", "B")
    }


@pytest.mark.parametrize("create_in_context", [False, True],
                         ids=["explicit-context", "context-run"])
def test_task_with_explicit_context_honors_fresh_tls(
        harness, create_in_context):
    b_ready = asyncio.Event()
    b_finished = asyncio.Event()
    child_ready = asyncio.Event()
    finish_child = asyncio.Event()
    captured = {}

    async def customer_function(context):
        if context.invocation_id == "invocation-B":
            captured["context"] = contextvars.copy_context()
            captured["function_context"] = context
            b_ready.set()
            await asyncio.wait_for(b_finished.wait(), timeout=10)
            harness.logger.info("B resumed")
            return

        await asyncio.wait_for(b_ready.wait(), timeout=10)
        context.thread_local_storage.invocation_id = context.invocation_id
        harness.logger.info("A before child")

        async def child():
            child_context = captured["function_context"]
            harness.logger.info("B child before stamp")
            child_context.thread_local_storage.invocation_id = (
                child_context.invocation_id)
            try:
                harness.logger.info("B child stamped")
                child_ready.set()
                await asyncio.wait_for(finish_child.wait(), timeout=10)
                harness.logger.info("B child resumed")
            finally:
                child_context.thread_local_storage.invocation_id = None

        loop = asyncio.get_running_loop()
        if create_in_context:
            child_task = captured["context"].run(loop.create_task, child())
        else:
            child_task = loop.create_task(child(), context=captured["context"])
        try:
            await asyncio.wait_for(child_ready.wait(), timeout=10)
            harness.logger.info("A resumed")
            context.thread_local_storage.invocation_id = context.invocation_id
            harness.logger.info("A restamped")
            b_finished.set()
            await asyncio.wait_for(captured["request_B"], timeout=10)
        finally:
            b_finished.set()
            finish_child.set()
            await asyncio.wait_for(child_task, timeout=10)

    _register_async_function(harness, customer_function)

    async def scenario(loop):
        tasks = [loop.create_task(
            harness.worker._handle__invocation_request(_request(invocation_id)))
            for invocation_id in ("invocation-A", "invocation-B")]
        captured["request_B"] = tasks[1]
        return await asyncio.gather(*tasks)

    responses = _run_with_dispatcher_tasks(harness, scenario)
    assert all(
        response.invocation_response.result.status == protos.StatusResult.Success
        for response in responses)
    assert _rpc_logs(harness) == [
        ("A before child", "invocation-A"),
        ("B child before stamp", "invocation-B"),
        ("B child stamped", "invocation-B"),
        ("A resumed", "invocation-A"),
        ("A restamped", "invocation-A"),
        ("B resumed", "invocation-B"),
        ("B child resumed", "invocation-B"),
    ]


def test_late_created_task_retains_tls_after_another_task_writes(harness):
    child_ready = asyncio.Event()
    finish_child = asyncio.Event()
    captured = {}

    async def customer_function(context):
        if context.invocation_id == "invocation-B":
            captured["context"] = contextvars.copy_context()
            captured["function_context"] = context
            return

        async def late_child():
            child_context = captured["function_context"]
            child_context.thread_local_storage.invocation_id = (
                child_context.invocation_id)
            try:
                harness.logger.info("late B stamped")
                child_ready.set()
                await asyncio.wait_for(finish_child.wait(), timeout=10)
                harness.logger.info("late B resumed")
            finally:
                child_context.thread_local_storage.invocation_id = None

        child_task = asyncio.get_running_loop().create_task(
            late_child(), context=captured["context"])
        try:
            await asyncio.wait_for(child_ready.wait(), timeout=10)
            context.thread_local_storage.invocation_id = context.invocation_id
            harness.logger.info("A interleaved")
        finally:
            finish_child.set()
            await asyncio.wait_for(child_task, timeout=10)

    _register_async_function(harness, customer_function)

    async def scenario(loop):
        first = await loop.create_task(
            harness.worker._handle__invocation_request(
                _request("invocation-B")))
        second = await loop.create_task(
            harness.worker._handle__invocation_request(
                _request("invocation-A")))
        return first, second

    responses = _run_with_dispatcher_tasks(harness, scenario)
    assert all(
        response.invocation_response.result.status == protos.StatusResult.Success
        for response in responses)
    assert _rpc_logs(harness) == [
        ("late B stamped", "invocation-B"),
        ("A interleaved", "invocation-A"),
        ("late B resumed", "invocation-B"),
    ]


def test_background_task_keeps_its_original_attribution(harness):
    child_ready = asyncio.Event()
    finish_child = asyncio.Event()
    children = []

    async def customer_function(context):
        async def child():
            child_ready.set()
            await asyncio.wait_for(finish_child.wait(), timeout=10)
            harness.logger.info("late background task")

        children.append(asyncio.create_task(child()))
        await asyncio.wait_for(child_ready.wait(), timeout=10)

    _register_async_function(harness, customer_function)

    async def scenario(loop):
        try:
            response = await loop.create_task(
                harness.worker._handle__invocation_request(
                    _request("invocation-A")))
        finally:
            finish_child.set()
            if children:
                await asyncio.wait_for(children[0], timeout=10)
        return response

    response = _run_with_dispatcher_tasks(harness, scenario)
    assert response.invocation_response.result.status == protos.StatusResult.Success
    assert _rpc_logs(harness) == [("late background task", "invocation-A")]


def test_copied_stamp_does_not_keep_its_task_alive(harness):
    copied_contexts = []

    async def scenario(loop):
        async def stamp():
            harness.context._invocation_id_local.invocation_id = "invocation"
            copied_contexts.append(contextvars.copy_context())
            return weakref.ref(asyncio.current_task())

        task = loop.create_task(stamp())
        task_ref = await task
        del task
        await asyncio.sleep(0)
        gc.collect()
        return task_ref

    task_ref = _run_with_dispatcher_tasks(harness, scenario)
    assert copied_contexts
    assert task_ref() is None


def _reused_to_thread_result(harness, fail_first, use_runtime_cv=False):
    thread_ids = {}
    tls_before_b = []
    runtime_cv_values = {}

    def customer_work(context):
        invocation_id = context.invocation_id
        thread_ids[invocation_id] = threading.get_ident()
        if use_runtime_cv:
            runtime_cv_values[invocation_id] = (
                harness.runtime.invocation_id_cv.get())
        if invocation_id == "invocation-A":
            context.thread_local_storage.invocation_id = invocation_id
            harness.logger.info("A stamped")
            # Deliberately do not clear the customer TLS, even on exception.
            if fail_first:
                raise ValueError("customer thread failure")
        else:
            tls_before_b.append(getattr(context.thread_local_storage,
                                        "invocation_id", None))
            harness.logger.info("B before stamping")
            context.thread_local_storage.invocation_id = invocation_id
            harness.logger.info("B stamped")

    async def customer_function(context):
        token = (harness.runtime.invocation_id_cv.set(context.invocation_id)
                 if use_runtime_cv else None)
        try:
            await asyncio.to_thread(customer_work, context)
        finally:
            if token is not None:
                harness.runtime.invocation_id_cv.reset(token)

    _register_async_function(harness, customer_function)

    async def scenario(loop):
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        first = await loop.create_task(
            harness.worker._handle__invocation_request(_request("invocation-A")))
        second = await loop.create_task(
            harness.worker._handle__invocation_request(_request("invocation-B")))
        return first, second

    first, second = _run_with_dispatcher_tasks(harness, scenario)
    return {
        "first_status": first.invocation_response.result.status,
        "first_exception": first.invocation_response.result.exception.message,
        "second_status": second.invocation_response.result.status,
        "thread_ids": thread_ids,
        "tls_before_b": tls_before_b,
        "runtime_cv_values": runtime_cv_values,
        "logs": _rpc_logs(harness),
    }


def _assert_reused_to_thread(result, fail_first, require_runtime_cv=False):
    expected_status = (protos.StatusResult.Failure if fail_first
                       else protos.StatusResult.Success)
    assert result["first_status"] == expected_status
    if fail_first:
        assert "customer thread failure" in result["first_exception"]
    assert result["second_status"] == protos.StatusResult.Success
    assert result["thread_ids"]["invocation-A"] == (
        result["thread_ids"]["invocation-B"])

    logs = result["logs"]
    assert [message for message, _ in logs] == [
        "A stamped", "B before stamping", "B stamped"]
    assert logs[0][1] == "invocation-A"
    if require_runtime_cv:
        assert result["runtime_cv_values"] == {
            "invocation-A": "invocation-A",
            "invocation-B": "invocation-B",
        }
        assert result["tls_before_b"] == ["invocation-A"]
    # An unstamped B can be uncorrelated or correctly correlated to B, but it
    # must never inherit A. A worker-side TLS cleanup is also a valid fix.
    assert logs[1][1] in ("", "invocation-B"), (
        f"B was attributed to {logs[1][1]!r}; "
        f"prior TLS was {result['tls_before_b']!r}")
    if require_runtime_cv:
        assert logs[1][1] == "invocation-B"
    assert logs[2][1] == "invocation-B"


@pytest.mark.parametrize("fail_first", [False, True], ids=["success", "exception"])
def test_reused_to_thread_never_attributes_b_to_a(harness, fail_first):
    _assert_reused_to_thread(_reused_to_thread_result(harness, fail_first),
                             fail_first)


def test_reused_to_thread_runtime_cv_overrides_stale_tls(harness):
    result = _reused_to_thread_result(harness, False, use_runtime_cv=True)
    _assert_reused_to_thread(result, False, require_runtime_cv=True)


def _inherited_to_thread_result(runtime_name, fail_first, use_runtime_cv=False):
    with _child_harness(runtime_name) as state:
        result = _reused_to_thread_result(state, fail_first, use_runtime_cv)
        result["flag"] = sys.flags.thread_inherit_context
        return result


def _inherited_context_result(runtime_name, inherit_runtime_cv=False,
                              stamp_runtime_cv=False):
    probe = contextvars.ContextVar("issue1860_thread_inheritance", default=None)
    thread_ids = {}
    inherited_values = {}
    inherited_runtime_values = {}
    runtime_values_at_log = {}
    cleaned_values = []

    with _child_harness(runtime_name) as state:
        runtime_cv = state.runtime.invocation_id_cv
        with ThreadPoolExecutor(max_workers=1) as executor:
            def customer_work(context):
                invocation_id = context.invocation_id
                thread_ids[invocation_id] = threading.get_ident()
                inherited_values[invocation_id] = probe.get()
                inherited_runtime_values[invocation_id] = runtime_cv.get()
                runtime_token = (runtime_cv.set(invocation_id)
                                 if stamp_runtime_cv else None)
                try:
                    context.thread_local_storage.invocation_id = invocation_id
                    runtime_values_at_log[invocation_id] = runtime_cv.get()
                    state.logger.info("thread-%s", invocation_id)
                finally:
                    context.thread_local_storage.invocation_id = None
                    if runtime_token is not None:
                        runtime_cv.reset(runtime_token)
                    cleaned_values.append(getattr(
                        context.thread_local_storage, "invocation_id", None))

            async def customer_function(context):
                token = probe.set(context.invocation_id)
                runtime_token = runtime_cv.set(
                    context.invocation_id if inherit_runtime_cv else None)
                try:
                    # submit(), unlike asyncio.to_thread(), does not replace
                    # the worker's inherited context with the caller's.
                    await asyncio.wrap_future(
                        executor.submit(customer_work, context))
                finally:
                    runtime_cv.reset(runtime_token)
                    probe.reset(token)

            _register_async_function(state, customer_function)

            async def scenario(loop):
                first = await loop.create_task(
                    state.worker._handle__invocation_request(
                        _request("invocation-A")))
                # A's dispatcher scope has ended before B uses the pool.
                second = await loop.create_task(
                    state.worker._handle__invocation_request(
                        _request("invocation-B")))
                return first, second

            first, second = _run_with_dispatcher_tasks(state, scenario)
            return {
                "flag": sys.flags.thread_inherit_context,
                "thread_ids": thread_ids,
                "inherited_values": inherited_values,
                "inherited_runtime_values": inherited_runtime_values,
                "runtime_values_at_log": runtime_values_at_log,
                "cleaned_values": cleaned_values,
                "statuses": [first.invocation_response.result.status,
                             second.invocation_response.result.status],
                "logs": _rpc_logs(state),
            }


_CONTEXT_CHILD = """
import importlib.util
import json
import pathlib
import sys
import proxy_worker

proto_file, dispatcher_file, test_file, runtime_name, helper, options = sys.argv[1:]
proto_dir = pathlib.Path(proto_file).parent
spec = importlib.util.spec_from_file_location(
    "proxy_worker.protos", proto_file, submodule_search_locations=[str(proto_dir)])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
proxy_worker.protos = module

spec = importlib.util.spec_from_file_location(
    "proxy_worker.dispatcher", dispatcher_file)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
proxy_worker.dispatcher = module

spec = importlib.util.spec_from_file_location("issue1860_child_tests", test_file)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
result = getattr(module, helper)(runtime_name, **json.loads(options))
print(json.dumps(result))
"""


def _run_context_child(runtime_name, helper, *, inherit=True, **options):
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(
        os.path.abspath(path or os.curdir)
        for path in sys.path if isinstance(path, str))
    result = subprocess.run(
        [sys.executable, "-X", f"thread_inherit_context={int(inherit)}",
         "-c", _CONTEXT_CHILD, protos.__file__, dispatcher.__file__,
         __file__, runtime_name, helper, json.dumps(options)],
        capture_output=True, text=True, timeout=30, env=env)
    assert result.returncode == 0, (
        f"child failed: {result.stdout}\n{result.stderr}")
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(sys.version_info < (3, 14),
                    reason="thread_inherit_context requires Python 3.14+")
@pytest.mark.parametrize("runtime_name", [
    "azure_functions_runtime_v1",
    "azure_functions_runtime",
], ids=["v1", "v2"])
@pytest.mark.parametrize("inherit_runtime_cv", [False, True],
                         ids=["proxy-cv", "runtime-cv"])
def test_inherited_pool_explicit_tls_overrides_stale_context(
        runtime_name, inherit_runtime_cv):
    output = _run_context_child(
        runtime_name, "_inherited_context_result",
        inherit_runtime_cv=inherit_runtime_cv)
    _assert_inherited_context(output, inherit_runtime_cv)


def _assert_inherited_context(output, inherit_runtime_cv):
    assert output["flag"] == 1
    assert output["thread_ids"]["invocation-A"] == (
        output["thread_ids"]["invocation-B"])
    # Prove the pool thread was created under A and still inherited A for B.
    assert output["inherited_values"] == {
        "invocation-A": "invocation-A",
        "invocation-B": "invocation-A",
    }
    inherited_runtime_id = "invocation-A" if inherit_runtime_cv else None
    assert output["inherited_runtime_values"] == {
        "invocation-A": inherited_runtime_id,
        "invocation-B": inherited_runtime_id,
    }
    assert output["cleaned_values"] == [None, None]
    assert output["statuses"] == [protos.StatusResult.Success] * 2
    assert output["logs"] == [
        ["thread-invocation-A", "invocation-A"],
        ["thread-invocation-B", "invocation-B"],
    ]


@pytest.mark.skipif(sys.version_info < (3, 14),
                    reason="thread_inherit_context requires Python 3.14+")
@pytest.mark.parametrize("runtime_name", [
    "azure_functions_runtime_v1",
    "azure_functions_runtime",
], ids=["v1", "v2"])
def test_inherited_expired_a_scope_honors_explicit_b_cv_and_tls(runtime_name):
    output = _run_context_child(
        runtime_name, "_inherited_context_result",
        inherit_runtime_cv=True, stamp_runtime_cv=True)
    _assert_inherited_context(output, inherit_runtime_cv=True)
    assert output["runtime_values_at_log"] == {
        "invocation-A": "invocation-A",
        "invocation-B": "invocation-B",
    }


@pytest.mark.skipif(sys.version_info < (3, 14),
                    reason="thread_inherit_context requires Python 3.14+")
@pytest.mark.parametrize("runtime_name", [
    "azure_functions_runtime_v1",
    "azure_functions_runtime",
], ids=["v1", "v2"])
@pytest.mark.parametrize("fail_first", [False, True], ids=["success", "exception"])
def test_inherited_to_thread_never_attributes_b_to_a(runtime_name, fail_first):
    output = _run_context_child(runtime_name, "_inherited_to_thread_result",
                                fail_first=fail_first)
    assert output["flag"] == 1
    _assert_reused_to_thread(output, fail_first)


@pytest.mark.skipif(sys.version_info < (3, 14),
                    reason="thread_inherit_context requires Python 3.14+")
@pytest.mark.parametrize("runtime_name", [
    "azure_functions_runtime_v1",
    "azure_functions_runtime",
], ids=["v1", "v2"])
def test_inherited_to_thread_runtime_cv_overrides_stale_tls(runtime_name):
    output = _run_context_child(runtime_name, "_inherited_to_thread_result",
                                fail_first=False, use_runtime_cv=True)
    assert output["flag"] == 1
    _assert_reused_to_thread(output, False, require_runtime_cv=True)


def _late_background_thread_result(runtime_name, stamp_before_return):
    probe = contextvars.ContextVar("late_thread_probe", default=None)
    release = threading.Event()
    a_returned = threading.Event()
    b_active = threading.Event()
    ready = asyncio.Event()
    done = asyncio.Event()
    b_started = asyncio.Event()
    finish_b = asyncio.Event()
    errors = queue.Queue()
    threads = []
    observations = {}

    with _child_harness(runtime_name) as state:
        async def customer_function(context):
            if context.invocation_id == "invocation-B":
                b_active.set()
                try:
                    state.logger.info("active B")
                    b_started.set()
                    await asyncio.wait_for(finish_b.wait(), timeout=10)
                finally:
                    b_active.clear()
                return

            loop = asyncio.get_running_loop()

            def customer_thread():
                try:
                    observations["inherited_probe"] = probe.get()
                    if stamp_before_return:
                        context.thread_local_storage.invocation_id = (
                            context.invocation_id)
                    loop.call_soon_threadsafe(ready.set)
                    if not release.wait(timeout=10):
                        raise TimeoutError("late thread was not released")
                    observations["after_a_returned"] = a_returned.is_set()
                    observations["while_b_active"] = b_active.is_set()
                    if not stamp_before_return:
                        context.thread_local_storage.invocation_id = (
                            context.invocation_id)
                    state.logger.info("late A")
                    context.thread_local_storage.invocation_id = None
                    state.logger.info("late A cleared")
                except BaseException as exc:
                    errors.put(exc)
                finally:
                    context.thread_local_storage.invocation_id = None
                    loop.call_soon_threadsafe(done.set)

            token = probe.set(context.invocation_id)
            try:
                thread = threading.Thread(target=customer_thread, daemon=True)
                threads.append(thread)
                thread.start()
                await asyncio.wait_for(ready.wait(), timeout=10)
            finally:
                probe.reset(token)

        _register_async_function(state, customer_function)

        async def scenario(loop):
            second_task = None
            try:
                first = await loop.create_task(
                    state.worker._handle__invocation_request(
                        _request("invocation-A")))
                assert first.invocation_response.result.status == (
                    protos.StatusResult.Success)
                a_returned.set()
                second_task = loop.create_task(
                    state.worker._handle__invocation_request(
                        _request("invocation-B")))
                await asyncio.wait_for(b_started.wait(), timeout=10)
                release.set()
                await asyncio.wait_for(done.wait(), timeout=10)
            finally:
                release.set()
                finish_b.set()
                try:
                    if second_task is not None:
                        second = await asyncio.wait_for(second_task, timeout=10)
                finally:
                    for thread in threads:
                        thread.join(timeout=10)
            assert threads and all(not thread.is_alive() for thread in threads)
            if not errors.empty():
                raise errors.get_nowait()
            return first, second

        first, second = _run_with_dispatcher_tasks(state, scenario)
        return {
            "flag": getattr(sys.flags, "thread_inherit_context", 0),
            "observations": observations,
            "statuses": [first.invocation_response.result.status,
                         second.invocation_response.result.status],
            "logs": _rpc_logs(state),
        }


@pytest.mark.parametrize("runtime_name", [
    "azure_functions_runtime_v1",
    "azure_functions_runtime",
], ids=["v1", "v2"])
@pytest.mark.parametrize("stamp_before_return", [True, False],
                         ids=["stamp-before-return", "stamp-after-return"])
@pytest.mark.parametrize("inherit", [
    pytest.param(False, id="no-inherit"),
    pytest.param(
        True, id="inherit",
        marks=pytest.mark.skipif(sys.version_info < (3, 14),
                                 reason="thread_inherit_context requires 3.14+")),
])
def test_late_background_thread_honors_explicit_a_tls(
        runtime_name, stamp_before_return, inherit):
    output = _run_context_child(
        runtime_name, "_late_background_thread_result", inherit=inherit,
        stamp_before_return=stamp_before_return)
    assert output["flag"] == int(inherit)
    assert output["statuses"] == [protos.StatusResult.Success] * 2
    assert output["observations"] == {
        "inherited_probe": "invocation-A" if inherit else None,
        "after_a_returned": True,
        "while_b_active": True,
    }
    assert output["logs"] == [
        ["active B", "invocation-B"],
        ["late A", "invocation-A"],
        ["late A cleared", ""],
    ]


@pytest.mark.parametrize("fail", [False, True], ids=["success", "exception"])
def test_completed_invocation_does_not_correlate_unrelated_logs(harness, fail):
    async def customer_function(context):
        harness.logger.info("during invocation")
        if fail:
            raise ValueError("customer invocation failure")

    _register_async_function(harness, customer_function)

    async def scenario(loop):
        response = await loop.create_task(
            harness.worker._handle__invocation_request(_request("invocation-A")))
        await asyncio.to_thread(harness.logger.info, "after invocation")
        return response

    response = _run_with_dispatcher_tasks(harness, scenario)
    expected_status = (protos.StatusResult.Failure if fail
                       else protos.StatusResult.Success)
    assert response.invocation_response.result.status == expected_status
    if fail:
        assert "customer invocation failure" in (
            response.invocation_response.result.exception.message)
    assert _rpc_logs(harness) == [
        ("during invocation", "invocation-A"),
        ("after invocation", ""),
    ]


def test_cancelled_invocation_expires_copied_scope_and_runtime_cv(harness):
    probe = contextvars.ContextVar("cancelled_invocation_probe", default=None)
    started = asyncio.Event()
    never = asyncio.Event()
    copied_contexts = []
    observations = {}

    async def customer_function(context):
        token = probe.set(context.invocation_id)
        runtime_token = harness.runtime.invocation_id_cv.set(context.invocation_id)
        try:
            copied_contexts.append(contextvars.copy_context())
            harness.logger.info("during invocation")
            started.set()
            await never.wait()
        finally:
            harness.runtime.invocation_id_cv.reset(runtime_token)
            probe.reset(token)

    _register_async_function(harness, customer_function)

    def log_with_copied_context():
        observations["probe"] = probe.get()
        observations["runtime_cv"] = harness.runtime.invocation_id_cv.get()
        harness.logger.info("copied after cancellation")

    async def log_in_expired_task():
        harness.logger.info("task after cancellation")

    async def scenario(loop):
        async def invoke_and_continue():
            try:
                await harness.worker._handle__invocation_request(
                    _request("invocation-A"))
            except asyncio.CancelledError:
                observations["runtime_cv_after_cancel"] = (
                    harness.runtime.invocation_id_cv.get())
                # This copies the cancelled task's post-cleanup context, but
                # runs without its task-specific invocation attribute.
                await asyncio.to_thread(
                    harness.logger.info, "same task after cancellation")
                await loop.create_task(
                    log_in_expired_task(), context=copied_contexts[0])
                raise

        task = loop.create_task(invoke_and_continue())
        try:
            await asyncio.wait_for(started.wait(), timeout=10)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        await asyncio.to_thread(harness.logger.info, "after cancellation")
        # Enter A's retained context on a fresh worker with no runtime TLS.
        with ThreadPoolExecutor(max_workers=1) as executor:
            await asyncio.wrap_future(executor.submit(
                copied_contexts[0].run, log_with_copied_context))

    _run_with_dispatcher_tasks(harness, scenario)
    assert observations == {
        "probe": "invocation-A",
        "runtime_cv": "invocation-A",
        "runtime_cv_after_cancel": None,
    }
    assert _rpc_logs(harness) == [
        ("during invocation", "invocation-A"),
        ("same task after cancellation", ""),
        ("task after cancellation", ""),
        ("after cancellation", ""),
        ("copied after cancellation", ""),
    ]


def test_dispatcher_exception_does_not_correlate_unrelated_logs(harness):
    async def failing_runtime(request):
        raise RuntimeError("runtime dispatch failure")

    harness.monkeypatch.setattr(
        harness.runtime, "invocation_request", failing_runtime)

    async def scenario(loop):
        with pytest.raises(RuntimeError, match="runtime dispatch failure"):
            await loop.create_task(
                harness.worker._handle__invocation_request(_request("invocation-A")))
        await asyncio.to_thread(harness.logger.info, "after dispatcher exception")

    _run_with_dispatcher_tasks(harness, scenario)
    assert _rpc_logs(harness) == [("after dispatcher exception", "")]


def test_scoped_runtime_does_not_use_stale_tls_without_a_marker(harness):
    context = _context(harness, "invocation-A")

    def stamp_and_log():
        context.thread_local_storage.invocation_id = context.invocation_id
        harness.logger.info("A stamped")

    def log_without_stamp():
        try:
            assert context.thread_local_storage.invocation_id == "invocation-A"
            harness.logger.info("unrelated work")
        finally:
            context.thread_local_storage.invocation_id = None

    async def scenario(loop):
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        await asyncio.to_thread(stamp_and_log)
        await asyncio.to_thread(log_without_stamp)

    _run_with_dispatcher_tasks(harness, scenario)
    assert _rpc_logs(harness) == [
        ("A stamped", "invocation-A"),
        ("unrelated work", ""),
    ]


@pytest.mark.parametrize(
    "has_cv, global_id, cv_id, registry_id, proxy_id, expected, expected_with_tls",
    [
        (False, "global", None, "registry", "proxy", "global", "global"),
        (False, None, None, "registry", "proxy", "registry", "registry"),
        (False, None, None, None, "proxy", "proxy", "old-runtime-tls"),
        (False, None, None, None, None, "", "old-runtime-tls"),
        (True, "global", "runtime-cv", "registry", "proxy", "runtime-cv",
         "runtime-cv"),
        (True, "global", None, "registry", "proxy", "registry", "registry"),
        (True, "global", None, None, "proxy", "proxy", "old-runtime-tls"),
        (True, "global", None, None, None, "", "old-runtime-tls"),
    ],
    ids=["no-cv-global", "no-cv-registry", "no-cv-proxy", "no-cv-empty",
         "cv", "cv-registry", "cv-proxy", "cv-empty"])
@pytest.mark.parametrize("with_old_context", [False, True],
                         ids=["custom", "old-context"])
def test_unversioned_runtime_preserves_thread_fallback_order(
        harness, has_cv, global_id, cv_id, registry_id, proxy_id, expected,
        expected_with_tls, with_old_context):
    runtime_cv = contextvars.ContextVar("legacy_invocation_id", default=None)
    runtime = _unversioned_runtime(runtime_cv if has_cv else None)
    runtime_tls = None
    if with_old_context:
        old_context = types.ModuleType(f"{runtime.__name__}.bindings.context")
        runtime_tls = old_context._invocation_id_local = threading.local()
        harness.monkeypatch.setitem(sys.modules, old_context.__name__, old_context)
    harness.monkeypatch.setattr(dispatcher, "_library_worker", runtime)
    harness.monkeypatch.setattr(dispatcher, "_library_worker_has_cv", has_cv)
    dispatcher.set_current_invocation_id(global_id)

    def customer_thread():
        token = runtime_cv.set(cv_id) if has_cv else None
        try:
            if registry_id is not None:
                dispatcher.set_thread_invocation_id(
                    threading.get_ident(), registry_id)
            if proxy_id is not None:
                dispatcher._invocation_id_local.invocation_id = proxy_id
            if runtime_tls is not None:
                runtime_tls.invocation_id = "old-runtime-tls"
            harness.logger.info("unversioned thread")
        finally:
            dispatcher.clear_thread_invocation_id(threading.get_ident())
            if runtime_tls is not None:
                runtime_tls.invocation_id = None
            if token is not None:
                runtime_cv.reset(token)

    harness.loop.run_until_complete(asyncio.to_thread(customer_thread))
    if with_old_context:
        expected = expected_with_tls
    assert _rpc_logs(harness) == [("unversioned thread", expected)]


@pytest.mark.parametrize(
    "has_cv, global_id, expected",
    [(False, "global", "global"), (False, None, "task"),
     (True, "global", "task")],
    ids=["no-cv-global-first", "no-cv-task", "cv-task"])
def test_unversioned_runtime_preserves_task_fallback_order(
        harness, has_cv, global_id, expected):
    runtime_cv = contextvars.ContextVar(
        "legacy_invocation_id", default="runtime-cv")
    runtime = _unversioned_runtime(runtime_cv if has_cv else None)
    harness.monkeypatch.setattr(dispatcher, "_library_worker", runtime)
    harness.monkeypatch.setattr(dispatcher, "_library_worker_has_cv", has_cv)
    dispatcher.set_current_invocation_id(global_id)

    async def customer_task():
        asyncio.current_task().set_azure_invocation_id("task")
        harness.logger.info("unversioned task")

    async def scenario(loop):
        await loop.create_task(customer_task())

    _run_with_dispatcher_tasks(harness, scenario)
    assert _rpc_logs(harness) == [("unversioned task", expected)]


@pytest.mark.parametrize("getter", [
    pytest.param(lambda: (_ for _ in ()).throw(RuntimeError("boom")),
                 id="raises"),
    pytest.param(lambda: types.SimpleNamespace(version=2), id="unknown-version"),
    pytest.param("not-callable", id="not-callable"),
])
def test_unusable_correlation_getter_uses_legacy_resolver(harness, getter):
    runtime = _unversioned_runtime()
    runtime.get_log_correlation = getter
    harness.monkeypatch.setattr(dispatcher, "_library_worker", runtime)
    harness.monkeypatch.setattr(dispatcher, "_library_worker_has_cv", False)

    def customer_thread():
        dispatcher.set_thread_invocation_id(threading.get_ident(), "registry")
        try:
            harness.logger.info("legacy thread")
        finally:
            dispatcher.clear_thread_invocation_id(threading.get_ident())

    _run_threads(customer_thread)
    assert _rpc_logs(harness) == [("legacy thread", "registry")]


@pytest.mark.parametrize("library_name", [None, "unknown_legacy_runtime"])
def test_proxy_thread_local_fallback_without_runtime_context(harness, library_name):
    runtime = (types.SimpleNamespace(__name__=library_name)
               if library_name is not None else None)
    harness.monkeypatch.setattr(dispatcher, "_library_worker", runtime)
    harness.monkeypatch.setattr(dispatcher, "_library_worker_has_cv", False)

    def customer_thread():
        dispatcher._invocation_id_local.invocation_id = "legacy-invocation"
        harness.logger.info("legacy fallback")

    _run_threads(customer_thread)
    assert _rpc_logs(harness) == [("legacy fallback", "legacy-invocation")]


def _copied_context_then_tls_result(runtime_name, stamp_runtime_cv=False):
    probe = contextvars.ContextVar("copied_invocation_probe", default=None)
    thread_ids = {}
    copied_values = {}
    runtime_values = {}
    runtime_values_at_log = {}
    copied_context = []

    with _child_harness(runtime_name) as state:
        runtime_cv = state.runtime.invocation_id_cv
        with ThreadPoolExecutor(max_workers=1) as executor:
            def customer_work(context):
                invocation_id = context.invocation_id
                thread_ids[invocation_id] = threading.get_ident()
                copied_values[invocation_id] = probe.get()
                runtime_values[invocation_id] = runtime_cv.get()
                runtime_token = (runtime_cv.set(invocation_id)
                                 if stamp_runtime_cv else None)
                try:
                    context.thread_local_storage.invocation_id = invocation_id
                    runtime_values_at_log[invocation_id] = runtime_cv.get()
                    state.logger.info("copied-%s", invocation_id)
                finally:
                    context.thread_local_storage.invocation_id = None
                    if runtime_token is not None:
                        runtime_cv.reset(runtime_token)

            async def customer_function(context):
                if context.invocation_id == "invocation-A":
                    probe_token = probe.set(context.invocation_id)
                    runtime_token = runtime_cv.set(context.invocation_id)
                    try:
                        copied_context.append(contextvars.copy_context())
                    finally:
                        runtime_cv.reset(runtime_token)
                        probe.reset(probe_token)

                # Both jobs explicitly enter A's copied context. Entering it
                # again for B makes the stale CV versus fresh TLS conflict real,
                # even when threads do not inherit contexts at creation.
                await asyncio.wrap_future(executor.submit(
                    copied_context[0].run, customer_work, context))

            _register_async_function(state, customer_function)

            async def scenario(loop):
                first = await loop.create_task(
                    state.worker._handle__invocation_request(
                        _request("invocation-A")))
                second = await loop.create_task(
                    state.worker._handle__invocation_request(
                        _request("invocation-B")))
                return first, second

            first, second = _run_with_dispatcher_tasks(state, scenario)
            return {
                "flag": getattr(sys.flags, "thread_inherit_context", 0),
                "thread_ids": thread_ids,
                "copied_values": copied_values,
                "runtime_values": runtime_values,
                "runtime_values_at_log": runtime_values_at_log,
                "statuses": [first.invocation_response.result.status,
                             second.invocation_response.result.status],
                "logs": _rpc_logs(state),
            }


def _inherited_sync_invocation_result(runtime_name):
    probe = contextvars.ContextVar("sync_invocation_probe", default=None)
    observations = {}

    with _child_harness(runtime_name) as state:
        with ThreadPoolExecutor(max_workers=1) as executor:
            state.monkeypatch.setattr(
                state.events, "get_threadpool_executor", lambda: executor)

            def customer_function(context):
                invocation_id = context.invocation_id
                observations[invocation_id] = {
                    "thread_id": threading.get_ident(),
                    "inherited": probe.get(),
                    "tls": getattr(context.thread_local_storage,
                                   "invocation_id", None),
                    "runtime_cv": state.runtime.invocation_id_cv.get(),
                }
                state.logger.info("sync-%s", invocation_id)

            # The runtime invocation handler takes its real sync path and
            # calls its own run_sync_func; only the function registry and the
            # single-thread executor are supplied by the test.
            _register_async_function(state, customer_function)
            registry = state.events._functions
            registry._functions["function-id"] = (
                registry._functions["function-id"]._replace(is_async=False))

            async def scenario(loop):
                async def invoke(invocation_id):
                    token = probe.set(invocation_id)
                    try:
                        return await loop.create_task(
                            state.worker._handle__invocation_request(
                                _request(invocation_id)))
                    finally:
                        probe.reset(token)

                return (await invoke("invocation-A"),
                        await invoke("invocation-B"))

            first, second = _run_with_dispatcher_tasks(state, scenario)
            return {
                "flag": sys.flags.thread_inherit_context,
                "observations": observations,
                "statuses": [first.invocation_response.result.status,
                             second.invocation_response.result.status],
                "logs": _rpc_logs(state),
            }


@pytest.mark.parametrize("runtime_name", [
    "azure_functions_runtime_v1",
    "azure_functions_runtime",
], ids=["v1", "v2"])
@pytest.mark.parametrize("stamp_runtime_cv", [False, True],
                         ids=["tls", "runtime-cv-and-tls"])
def test_copied_a_context_does_not_override_b_tls_with_inheritance_off(
        runtime_name, stamp_runtime_cv):
    output = _run_context_child(
        runtime_name, "_copied_context_then_tls_result", inherit=False,
        stamp_runtime_cv=stamp_runtime_cv)
    assert output["flag"] == 0
    assert output["statuses"] == [protos.StatusResult.Success] * 2
    assert output["thread_ids"]["invocation-A"] == (
        output["thread_ids"]["invocation-B"])
    assert output["copied_values"] == {
        "invocation-A": "invocation-A", "invocation-B": "invocation-A"}
    assert output["runtime_values"] == {
        "invocation-A": "invocation-A", "invocation-B": "invocation-A"}
    assert output["runtime_values_at_log"] == {
        "invocation-A": "invocation-A",
        "invocation-B": ("invocation-B" if stamp_runtime_cv else "invocation-A"),
    }
    assert output["logs"] == [
        ["copied-invocation-A", "invocation-A"],
        ["copied-invocation-B", "invocation-B"],
    ]


@pytest.mark.skipif(sys.version_info < (3, 14),
                    reason="thread_inherit_context requires Python 3.14+")
@pytest.mark.parametrize("runtime_name", [
    "azure_functions_runtime_v1",
    "azure_functions_runtime",
], ids=["v1", "v2"])
def test_inherited_reused_runtime_sync_thread_correlates_each_invocation(runtime_name):
    output = _run_context_child(runtime_name, "_inherited_sync_invocation_result")
    assert output["flag"] == 1
    assert output["statuses"] == [protos.StatusResult.Success] * 2
    first = output["observations"]["invocation-A"]
    second = output["observations"]["invocation-B"]
    assert first["thread_id"] == second["thread_id"]
    assert first["inherited"] == second["inherited"] == "invocation-A"
    assert (first["tls"], first["runtime_cv"]) == ("invocation-A", "invocation-A")
    assert (second["tls"], second["runtime_cv"]) == ("invocation-B", "invocation-B")
    assert output["logs"] == [
        ["sync-invocation-A", "invocation-A"],
        ["sync-invocation-B", "invocation-B"],
    ]
