# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
"""
FFI bridge between the R2P2 and the Python v2 runtime.

The Rust side owns the gRPC transport (tonic) and embeds CPython (PyO3). It
decodes/encodes every ``StreamingMessage`` with prost and calls into this module
with plain Python values (dicts / datum tuples), getting plain values back. NO
protobuf or gRPC toolchain runs in the Python process; request routing lives on
the Rust side (see src/bridge.rs + src/control.rs).

This mirrors what ``proxy_worker/dispatcher.py`` does, minus the console<->gRPC
logging switch and OpenTelemetry (out of scope here). Dependency handling:

* **Customer dependency priority.** ``configure`` orders ``sys.path`` so the
  customer's installed packages (``.python_packages``) take precedence over the
  worker's bundled deps -- the same search order the proxy worker's
  ``DependencyManager.prioritize_customer_dependencies`` produces (customer deps
  -> worker runtime deps -> app dir). This lets an app pin its own
  ``azure-functions`` (etc.) and actually have it loaded.
* **No protobuf.** The worker links NO ``google.protobuf`` and no gRPC
  toolchain. Rust (prost/tonic) owns every byte on the wire; this bridge speaks
  to the runtime through ``protos_adapter`` -- a pure-Python stand-in for the
  ``protos`` object the runtime expects. That removes the descriptor-pool
  version coupling the classic worker carried (an app may ship any protobuf, or
  none, without affecting the worker). See protos_adapter.py.

Contract exposed to Rust (Rust owns all prost encoding/decoding):
    configure(workers_dir, function_app_directory, host, request_id, sink)
    handle_control(request_type, req: dict) -> dict | None   # control-plane
    handle_invocation_control(req: dict) -> dict | None  # deferred / http-v2
    invoke_native(function_id, invocation_id, inputs, meta) -> tuple  # hot path
    requires_control_path(function_id) -> bool
    log_unhandled(desc) -> None
    shutdown() -> None
"""
import asyncio
import concurrent.futures
import importlib
import json
import logging
import os
import re
import sys
import threading
import traceback
from types import ModuleType, SimpleNamespace

# Protobuf-free ``protos`` stand-in (see protos_adapter.py). The runtime
# handlers are transport-agnostic: they read request fields off
# ``request.request.<request_type>`` and build responses through a ``protos``
# injected at worker_init. The classic worker injects the ``google.protobuf``
# gencode; the R2P2 injects THIS pure-Python module, so nothing in the
# worker process links ``google.protobuf`` or the gRPC toolchain. Rust (prost)
# owns all wire encoding; the adapter objects only carry the shapes + a
# ``to_dict()`` Rust maps back onto the wire. Imported at module load (before
# configure() prepends the customer app dir) so it always resolves to the
# package next to this module and never to a same-named module the app ships.
import protos_adapter as protos  # noqa: E402

# RpcLog level + category enum values (resolved once from the bridge's protos).
_RpcLog = protos.RpcLog
_LOG_LEVEL_CRITICAL = _RpcLog.Critical
_LOG_LEVEL_ERROR = _RpcLog.Error
_LOG_LEVEL_WARNING = _RpcLog.Warning
_LOG_LEVEL_INFO = _RpcLog.Information
_LOG_LEVEL_DEBUG = _RpcLog.Debug
_LOG_CATEGORY_SYSTEM = _RpcLog.RpcLogCategory.Value("System")
_LOG_CATEGORY_USER = _RpcLog.RpcLogCategory.Value("User")


def _level_to_rpc(levelno):
    if levelno >= logging.CRITICAL:
        return _LOG_LEVEL_CRITICAL
    if levelno >= logging.ERROR:
        return _LOG_LEVEL_ERROR
    if levelno >= logging.WARNING:
        return _LOG_LEVEL_WARNING
    if levelno >= logging.INFO:
        return _LOG_LEVEL_INFO
    return _LOG_LEVEL_DEBUG


_rt = None
# The runtime's ``bindings.context._invocation_id_local`` (a threading.local),
# cached in configure(). This is the SAME object returned by
# ``Context.thread_local_storage``; customer code stamps the invocation id onto
# it inside user-spawned threads (``context.thread_local_storage.invocation_id =
# context.invocation_id``). Reading it back in _current_invocation_id restores
# user-thread log correlation (parity with the classic azure_functions_worker,
# where get_context and the log handler shared one threading.local). None until
# configure() selects a runtime.
_rt_tls = None
# Fully-qualified package name of the selected runtime, set in configure().
# "azure_functions_runtime" (v2, default) or "azure_functions_runtime_v1" (v1).
# Used to import runtime-specific submodules (native_invocation, datumdef,
# handle_event) from whichever programming model the app targets.
_rt_name = "azure_functions_runtime"
_host = ""
_function_app_directory = ""

# Worker runtime deps dir (where ``azure_functions_runtime`` lives), captured in
# configure() so the customer-dependency prioritization can be re-applied on
# ``function_environment_reload_request`` (placeholder specialization / Flex).
_workers_dir = ""

# Rust-owned LogSink + worker request id, set in configure(). The bridge routes
# both worker/system logs and user function logs to the Host as RpcLog
# StreamingMessages through this sink.
_log_sink = None
_request_id = ""
# Worker id (startup CLI arg, plumbed from Rust). Logged alongside request_id to
# match the classic proxy worker's dispatcher log lines. Both are startup-scoped
# in the proxy worker too (DispatcherMeta.__init__), not per-message.
_worker_id = ""
_rpc_logging_installed = False

# Persistent asyncio loop running on a dedicated thread. The runtime handlers are
# coroutines; we drive them exactly like the real dispatcher's event loop.
_loop = None
_loop_thread = None


_CONSOLE_LOG_PREFIX = "LanguageWorkerConsoleLog"

# System-log namespaces (App Insights vs Kusto routing): a logger whose name
# starts with one of these is a System log; everything else (customer code logs
# under `root`/their own names) is a User log. Mirrors
# proxy_worker/logging.py:is_system_log_category.
_SYSTEM_LOG_PREFIX = "azure_functions_runtime"
_SDK_LOG_PREFIX = "azure.functions"

# Logger used for the worker's own per-message/system logs (System category).
_syslog = logging.getLogger(_SYSTEM_LOG_PREFIX)


def _log(msg, *args, level="INFO"):
    # Match the Python proxy worker's console format
    # (`LanguageWorkerConsoleLog <LEVEL>: <message>`) and stream split
    # (errors -> stderr, everything else -> stdout). See
    # proxy_worker/logging.py.
    if args:
        msg = msg % args
    stream = sys.stderr if level == "ERROR" else sys.stdout
    print(f"{_CONSOLE_LOG_PREFIX} {level}: {msg}", file=stream, flush=True)


def _is_system_log_category(name):
    return (name.startswith(_SYSTEM_LOG_PREFIX)
            or name.startswith(_SDK_LOG_PREFIX))


def _current_invocation_id():
    """Current invocation id for log correlation.

    Resolution order:

    1. The runtime ``invocation_id_cv`` contextvar -- set by run_sync_func
       (sync handler thread) and by invocation_request_native around the async
       await (see native_invocation.py). Covers logs emitted on the thread that
       runs the handler.
    2. The runtime's ``bindings.context._invocation_id_local`` threading.local
       (== ``context.thread_local_storage``) -- customer code sets this inside
       user-spawned threads. Contextvars are NOT copied into a manually started
       ``threading.Thread``, so without this a log emitted from a user thread
       (e.g. a ThreadPoolExecutor task) would carry no invocation_id and the
       Host would drop it. Mirrors the classic azure_functions_worker, where
       get_context and get_current_invocation_id shared one threading.local.

    Returns None outside an invocation. Both runtimes (v2 and v1) export
    ``invocation_id_cv`` and ``bindings.context._invocation_id_local``.
    """
    try:
        if _rt is not None:
            val = _rt.invocation_id_cv.get()
            if val is not None:
                return val
    except Exception:
        pass
    try:
        if _rt_tls is not None:
            val = getattr(_rt_tls, "invocation_id", None)
            if val is not None:
                return val
    except Exception:
        pass
    return None


def _worker_version():
    try:
        return _rt.version.VERSION
    except Exception:
        return "unknown"


class _RpcLogHandler(logging.Handler):
    """Root-logger handler: LogRecord -> RpcLog StreamingMessage -> Rust sink.

    Direct port of proxy_worker dispatcher.on_logging, but the transport is the
    Rust LogSink (one outbound gRPC stream) instead of an in-process gRPC queue.
    User records carry the current invocation_id so the Host can correlate them
    in Application Insights.
    """

    def emit(self, record):
        sink = _log_sink
        if sink is None:
            return
        try:
            msg = self.format(record)
            level = _level_to_rpc(record.levelno)
            if _is_system_log_category(record.name):
                log_category = _LOG_CATEGORY_SYSTEM
            else:
                log_category = _LOG_CATEGORY_USER
            fields = dict(
                level=level,
                message=msg,
                category=record.name,
                log_category=log_category,
            )
            inv = _current_invocation_id()
            if inv is not None:
                fields["invocation_id"] = inv
            sink.emit_log(fields)
        except Exception as e:  # never recurse into logging
            print(f"{_CONSOLE_LOG_PREFIX} ERROR: rpc-log emit failed: {e}",
                  file=sys.stderr, flush=True)


def _install_rpc_logging():
    """Attach the RpcLog handler to the root logger (idempotent)."""
    global _rpc_logging_installed
    if _rpc_logging_installed or _log_sink is None:
        return
    debug = os.environ.get(
        "PYTHON_ENABLE_DEBUG_LOGGING", "0").strip().lower() in ("1", "true")
    level = logging.DEBUG if debug else logging.INFO
    root = logging.getLogger()
    root.setLevel(level)
    root.addHandler(_RpcLogHandler())
    _rpc_logging_installed = True


def _start_loop():
    global _loop, _loop_thread
    if _loop is not None:
        return
    _loop = asyncio.new_event_loop()

    def _run():
        asyncio.set_event_loop(_loop)
        _loop.run_forever()

    _loop_thread = threading.Thread(
        target=_run, name="bridge-asyncio", daemon=True)
    _loop_thread.start()


def _run_coro(coro):
    """Submit a coroutine to the bridge loop and block for its result.

    ``concurrent.futures.Future.result()`` waits on a threading primitive, which
    releases the GIL, so the loop thread can make progress while Rust's calling
    thread is parked here. No deadlock.

    The result is set from inside the coroutine rather than by
    ``run_coroutine_threadsafe``'s done-callback: that callback is queued behind
    any task the handler scheduled (e.g. the HTTP v2 server started on
    environment reload), which would otherwise run before Rust gets the
    response.
    """
    result = concurrent.futures.Future()

    async def run():
        try:
            value = await coro
        except asyncio.CancelledError:
            # Match run_coroutine_threadsafe: callers see
            # concurrent.futures.CancelledError (an Exception).
            result.cancel()
            raise
        except BaseException as exc:
            result.set_exception(exc)
            raise
        result.set_result(value)

    outer = asyncio.run_coroutine_threadsafe(run(), _loop)
    outer.add_done_callback(lambda done: _copy_outcome(done, result))
    return result.result()


def _copy_outcome(source, target):
    """Propagate *source*'s outcome if the coroutine never completed *target*
    (e.g. it was cancelled before it started)."""
    if target.done():
        return
    if source.cancelled():
        target.cancel()
    elif source.exception() is not None:
        target.set_exception(source.exception())
    else:
        target.set_result(source.result())


def _reprioritize_path(path, front):
    """Place *path* on ``sys.path`` at a defined priority.

    De-dupes (removes any existing occurrences first) and clears the importer
    cache for the path so a freshly ordered entry is honoured on the next
    import. ``front=True`` gives highest priority; ``front=False`` lowest.
    """
    if not path:
        return
    sys.path[:] = [p for p in sys.path if p != path]
    if front:
        sys.path.insert(0, path)
    else:
        sys.path.append(path)
    sys.path_importer_cache.pop(path, None)


def _customer_deps_path(function_app_directory):
    """Locate the customer's installed-deps dir (``.python_packages``).

    Mirrors the Azure layout the Host provisions
    (``<app>/.python_packages/lib/site-packages``); falls back to any matching
    entry the Host already placed on ``sys.path``. Returns ``""`` if none
    exists (e.g. an app with no third-party deps, or local dev).
    """
    suffix = os.path.join(".python_packages", "lib", "site-packages")
    candidates = []
    if function_app_directory:
        candidates.append(os.path.join(function_app_directory, suffix))
    candidates.extend(p for p in sys.path if p.endswith(suffix))
    for c in candidates:
        if os.path.isdir(c):
            return c
    return ""


_PROTECTED_MODULE_PREFIXES = (
    "bridge",
    "protos_adapter",
    "azure_functions_runtime",
    "azure_functions_runtime_v1",
)


def _is_protected_module(module_name):
    return any(module_name == prefix or module_name.startswith(prefix + ".")
               for prefix in _PROTECTED_MODULE_PREFIXES)


def _relative_module_path(path, normalized_root, dir_cache=None):
    """``path`` relative to an already-normalized root (posix), else None.

    With *dir_cache*, each parent directory is resolved once; a file that is
    itself a symlink is still resolved on its own, so results are unchanged.
    """
    try:
        path = os.fspath(path)
        head, tail = os.path.split(path)
        if dir_cache is not None and tail and not os.path.islink(path):
            head = head or os.curdir
            real_dir = dir_cache.get(head)
            if real_dir is None:
                real_dir = dir_cache[head] = os.path.realpath(head)
            real = os.path.join(real_dir, tail)
        else:
            real = os.path.realpath(path)
        normalized = os.path.normcase(real)
        if os.path.commonpath((normalized, normalized_root)) != normalized_root:
            return None
        return os.path.relpath(normalized, normalized_root).replace(os.sep, "/")
    except (OSError, TypeError, ValueError):
        return None


def _is_retained(relative_path, retained_roots):
    return any(relative_path == root or relative_path.startswith(root + "/")
               for root in retained_roots)


# --- Version-aware isolation ---------------------------------------------
#
# Packaging writes ``worker_dependencies.json`` next to the bundled deps (the
# artifact drops ``*.dist-info``): each bundled third-party distribution's
# normalized name, version, bundled requirements and module roots. On
# specialization a worker-loaded distribution is evicted only if the customer
# ships a different version of it (or of a bundled dependency); otherwise the
# already-imported modules are kept instead of re-imported from the customer's
# identical copy. Without a readable manifest every worker module is evicted.
_DEPENDENCY_MANIFEST = "worker_dependencies.json"
_dependency_manifests = {}


def _normalize_dist_name(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def _load_dependency_manifest(workers_dir):
    """Validated manifest dict for *workers_dir*, or None. Cached per dir."""
    if workers_dir in _dependency_manifests:
        return _dependency_manifests[workers_dir]
    manifest = None
    try:
        with open(os.path.join(workers_dir, _DEPENDENCY_MANIFEST),
                  encoding="utf-8") as file:
            data = json.load(file)
        distributions = data["distributions"]
        if data.get("schema") != 1 or not isinstance(distributions, list):
            raise ValueError("unsupported manifest")
        for dist in distributions:
            if not (isinstance(dist["name"], str)
                    and isinstance(dist["version"], str)
                    and isinstance(dist["requires"], list)
                    and isinstance(dist["roots"], list)
                    and all(isinstance(r, str) for r in dist["requires"])
                    and all(isinstance(r, str) and r and not r.startswith("/")
                            and ".." not in r.split("/")
                            for r in dist["roots"])):
                raise ValueError("invalid distribution entry")
        manifest = data
    except (OSError, ValueError, KeyError, TypeError) as e:
        _log("worker dependency manifest unavailable (%s); evicting all "
             "worker dependencies", e)
    _dependency_manifests[workers_dir] = manifest
    return manifest


def _customer_distributions(cx_deps):
    """{normalized name: version} from ``*.dist-info``/``*.egg-info`` names.

    A name with several metadata versions (stale upgrade leftovers) maps to
    ``"conflicting versions"`` so it never matches a bundled version.
    """
    found = {}
    try:
        with os.scandir(cx_deps) as entries:
            for entry in entries:
                name = entry.name
                if name.endswith(".dist-info"):
                    dist, _, version = name[:-len(".dist-info")].partition("-")
                elif name.endswith(".egg-info"):
                    parts = name[:-len(".egg-info")].split("-")
                    dist, version = parts[0], parts[1] if len(parts) > 1 else ""
                else:
                    continue
                if dist:
                    dist = _normalize_dist_name(dist)
                    if found.get(dist, version) != version:
                        version = "conflicting versions"
                    found[dist] = version
    except OSError:
        pass
    return found


def _isolation_plan(manifest, cx_deps):
    """Return ``(retained, evicted)``.

    ``retained``: {name: worker version}. ``evicted``: {name: reason}, where
    the reason is the customer's version, ``"unversioned"`` (vendored without
    metadata) or ``"requires <dist>"`` (a bundled dependency is evicted).
    """
    customer = _customer_distributions(cx_deps)
    bundled = {d["name"]: d for d in manifest["distributions"]}
    evicted = {}
    for name, dist in bundled.items():
        if name in customer:
            if customer[name] != dist["version"]:
                evicted[name] = customer[name]
        elif any(os.path.exists(os.path.join(cx_deps, *root.split("/")))
                 for root in dist["roots"]):
            evicted[name] = "unversioned"
    changed = True
    while changed:
        changed = False
        for name, dist in bundled.items():
            if name in evicted:
                continue
            for required in dist["requires"]:
                if required in evicted:
                    evicted[name] = f"requires {required}"
                    changed = True
                    break
    retained = {name: dist["version"] for name, dist in bundled.items()
                if name not in evicted}
    return retained, evicted


def _clear_modules_from_path(path, retained_roots=()):
    """Clear imports under *path* without orphaning namespace children.

    Modules under any of *retained_roots* (posix paths relative to *path*) are
    kept, along with their importer-cache entries.
    """
    if not path:
        return
    try:
        normalized_root = os.path.normcase(os.path.realpath(os.fspath(path)))
    except (OSError, TypeError, ValueError):
        return

    for cache_path in list(sys.path_importer_cache):
        relative = _relative_module_path(cache_path, normalized_root)
        if relative is not None and not _is_retained(relative, retained_roots):
            sys.path_importer_cache.pop(cache_path, None)

    cached_modules = {
        name: module for name, module in sys.modules.copy().items()
        if isinstance(module, ModuleType) and not _is_protected_module(name)
    }
    modules_to_clear = set()
    dir_cache = {}
    for module_name, module in cached_modules.items():
        # Namespace parents have no initializer to reload. Their search paths
        # follow sys.path, so keep them attached to surviving customer children.
        module_file = vars(module).get("__file__")
        if not module_file:
            continue
        relative = _relative_module_path(module_file, normalized_root, dir_cache)
        if relative is not None and not _is_retained(relative, retained_roots):
            modules_to_clear.add(module_name)

    # A file-backed package must be removed with all its cached descendants.
    for module_name in cached_modules:
        parent_name = module_name
        while "." in parent_name:
            parent_name = parent_name.rpartition(".")[0]
            if parent_name in modules_to_clear:
                modules_to_clear.add(module_name)
                break

    for module_name in sorted(
            modules_to_clear, key=lambda name: name.count("."), reverse=True):
        module = cached_modules[module_name]
        if sys.modules.get(module_name) is not module:
            continue
        parent_name, _, child_name = module_name.rpartition(".")
        parent = sys.modules.get(parent_name)
        if parent_name not in modules_to_clear and isinstance(parent, ModuleType):
            parent_dict = vars(parent)
            # Otherwise "from parent import child" can reuse the old module.
            if parent_dict.get(child_name) is module:
                parent_dict.pop(child_name, None)
        sys.modules.pop(module_name, None)


def _retained_roots(manifest, retained):
    """Roots of retained distributions, case-normalized like module paths.

    A root equal to, inside, or containing an evicted distribution's root is
    dropped so shared packages never keep an evicted distribution's modules.
    """
    def norm(root):
        return os.path.normcase(root.replace("/", os.sep)).replace(os.sep, "/")

    kept, evicted = [], []
    for dist in manifest["distributions"]:
        target = kept if dist["name"] in retained else evicted
        target.extend(norm(root) for root in dist["roots"])
    return [root for root in kept
            if not any(_is_retained(root, (other,)) or _is_retained(other, (root,))
                       for other in evicted)]


def _isolate_worker_dependencies(cx_deps):
    """Evict worker-loaded modules the customer's deps override (see above)."""
    manifest = _load_dependency_manifest(_workers_dir)
    bundled = {}
    if manifest is None:
        _clear_modules_from_path(_workers_dir)
        retained, evicted, mode = {}, {}, "fallback"
    else:
        bundled = {d["name"]: d["version"] for d in manifest["distributions"]}
        retained, evicted = _isolation_plan(manifest, cx_deps)
        _clear_modules_from_path(_workers_dir,
                                 _retained_roots(manifest, retained))
        mode = "version-aware"
    try:
        _syslog.info(
            "R2P2 dependency isolation: retained=[%s] evicted=[%s] mode=%s",
            ", ".join(f"{name}=={version}"
                      for name, version in sorted(retained.items())),
            ", ".join(f"{name}=={bundled[name]}->{reason}"
                      for name, reason in sorted(evicted.items())),
            mode)
    except Exception:  # logging must never break dependency setup
        pass


def _prioritize_customer_dependencies(function_app_directory):
    """Order ``sys.path`` so the CUSTOMER's dependencies win over the worker's
    bundled deps -- mirroring proxy_worker
    ``DependencyManager.prioritize_customer_dependencies``. Final search order
    (highest first):

      1. customer deps (``.python_packages``) -- so an app can pin azure-functions
      2. worker runtime deps (``_workers_dir``) -- azure_functions_runtime lives here
      3. customer app dir                     -- function_app.py for indexing

    Called from ``configure()`` at startup AND from ``handle_control`` on
    ``function_environment_reload_request`` so placeholder specialization
    (Flex Consumption) re-prioritizes the newly mounted customer deps
    -- the v2 runtime's reload handler only ``sys.path.append``s the app dir and
    would otherwise leave customer packages at the back. Returns the resolved
    customer deps path (``""`` if none). Before promoting customer deps, cached
    file-backed modules loaded from the worker path are cleared while namespace
    parents, bridge and runtime modules remain pinned. With a dependency
    manifest, bundled distributions the customer does not override (absent, or
    the same version, with no evicted bundled dependency) stay loaded.

    Emits the same ``Finished prioritize_customer_dependencies: ...`` System log
    as the classic proxy worker's ``DependencyManager`` so existing Kusto
    queries and tests (e.g. test_flex_consumption) keep matching unchanged.
    """
    cx_deps = _customer_deps_path(function_app_directory)
    if cx_deps and _workers_dir:
        _isolate_worker_dependencies(cx_deps)
    if _workers_dir:
        _reprioritize_path(_workers_dir, front=True)
    if cx_deps:
        _reprioritize_path(cx_deps, front=True)
    if function_app_directory:
        _reprioritize_path(function_app_directory, front=False)
    importlib.invalidate_caches()
    try:
        placeholder = os.getenv("WEBSITE_PLACEHOLDER_MODE", "") == "1"
        _syslog.info(
            "Finished prioritize_customer_dependencies: "
            "worker_dependencies_path: %s, customer_dependencies_path: %s, "
            "working_directory: %s, Placeholder: %s, sys.path: %s",
            _workers_dir, cx_deps, function_app_directory, placeholder,
            sys.path)
    except Exception:  # logging must never break dependency setup
        pass
    return cx_deps


def _select_runtime(function_app_directory, environment_variables=None):
    """Select the runtime for the app currently mounted at *directory*."""
    global _rt, _rt_name, _rt_tls, _function_app_directory, \
        _native, _Datum

    settings = (os.environ if environment_variables is None
                else environment_variables)
    script_file = settings.get(
        "PYTHON_SCRIPT_FILE_NAME", "function_app.py")
    v2_scriptfile = os.path.join(function_app_directory or "", script_file)
    if os.path.exists(v2_scriptfile):
        import azure_functions_runtime as rt  # noqa
        runtime_name = "azure_functions_runtime"
    else:
        import azure_functions_runtime_v1 as rt  # noqa
        runtime_name = "azure_functions_runtime_v1"

    runtime_changed = _rt is not rt or _rt_name != runtime_name
    app_changed = _function_app_directory != function_app_directory
    if runtime_changed and _rt is not None:
        try:
            _rt.stop_threadpool_executor()
        except AttributeError:
            pass
        except Exception as e:
            _log("WARNING: could not stop previous runtime threadpool: %s", e)
    _rt = rt
    _rt_name = runtime_name
    _function_app_directory = function_app_directory

    if runtime_changed:
        _native = None
        _Datum = None
    if runtime_changed or app_changed:
        _control_path_cache.clear()

    if runtime_changed or _rt_tls is None:
        try:
            import importlib
            _rt_tls = importlib.import_module(
                f"{_rt_name}.bindings.context")._invocation_id_local
        except Exception as e:
            _rt_tls = None
            _log("WARNING: could not cache runtime thread-local for log "
                 "correlation: %s", e)


def configure(workers_dir, function_app_directory, host, request_id="",
              log_sink=None, worker_id=""):
    """Wire up imports and the runtime. Called once from Rust before use."""
    global _host, _log_sink, _request_id, _workers_dir, _worker_id
    _host = host or ""
    _log_sink = log_sink
    _request_id = request_id or ""
    _worker_id = worker_id or ""
    _workers_dir = workers_dir or ""

    # ``protos_adapter`` was imported at module load, so the runtime's
    # protobuf-free control-plane surface is fixed before this reordering.
    cx_deps = _prioritize_customer_dependencies(function_app_directory)

    # Select the runtime by programming model, mirroring
    # proxy_worker/dispatcher.reload_library_worker: if the app ships the v2
    # script file (``function_app.py`` by default, overridable via
    # PYTHON_SCRIPT_FILE_NAME) it targets the v2 runtime; otherwise it is a
    # classic v1 (function.json) app and uses the v1 runtime. Both runtimes
    # expose the same public API + a ``native_invocation`` fast path, so the
    # rest of the bridge is runtime-agnostic.
    _select_runtime(function_app_directory)

    _start_loop()
    # Route worker/system + user logs to the Host as RpcLog now that the runtime
    # (and its invocation_id contextvar) is importable and the sink is set.
    _install_rpc_logging()
    _log("Bridge configured. runtime=%r host=%r app_dir=%r cx_deps=%r "
         "python=%s", _rt_name, _host, function_app_directory, cx_deps,
         sys.version.split()[0])
    if os.getenv("WEBSITE_PLACEHOLDER_MODE", "") == "1":
        _preload_runtimes()


_RUNTIME_PACKAGES = ("azure_functions_runtime", "azure_functions_runtime_v1")


def _preload_runtimes():
    """Import the runtime ``configure`` did not select (placeholder only).

    In a placeholder no app is mounted, so v1 is selected and specialization
    would import v2 for the first time on the critical path. Runtimes are
    protected from dependency eviction, so the preloaded modules stay valid.
    Outside placeholders the app is already mounted and selection is final,
    so preloading would only add startup cost.
    """
    for name in _RUNTIME_PACKAGES:
        if name == _rt_name or name in sys.modules:
            continue
        try:
            importlib.import_module(name)
        except Exception as e:
            _log("could not preload runtime %s: %s", name, e,
                 level="WARNING")


class _WorkerRequest:
    """Same shape the dispatcher passes to the runtime."""
    __slots__ = ("name", "request", "properties")

    def __init__(self, name, request, properties=None):
        self.name = name
        self.request = request
        self.properties = properties


def _binding_ns(b):
    """One BindingInfo (v1 function.json binding) as an attribute object."""
    return SimpleNamespace(
        type=b.get("type", ""),
        direction=int(b.get("direction", 0)),
        data_type=int(b.get("data_type", 0)),
    )


def _metadata_ns(m):
    """RpcFunctionMetadata (v1 function_load) as an attribute object."""
    if m is None:
        return None
    return SimpleNamespace(
        name=m.get("name", ""),
        directory=m.get("directory", ""),
        script_file=m.get("script_file", ""),
        entry_point=m.get("entry_point", ""),
        bindings={k: _binding_ns(v)
                  for k, v in (m.get("bindings") or {}).items()},
    )


def _build_control_message(request_type, req):
    """Turn Rust's decoded request dict into the ``request.request.<type>``
    attribute shape the (unchanged) runtime handlers read. String maps
    (capabilities/env vars) stay dicts; nested messages become namespaces."""
    if request_type == "worker_init_request":
        msg = SimpleNamespace(
            capabilities=dict(req.get("capabilities") or {}),
            function_app_directory=req.get("function_app_directory", ""),
            host_version=req.get("host_version", ""))
    elif request_type == "functions_metadata_request":
        msg = SimpleNamespace()
    elif request_type == "function_load_request":
        msg = SimpleNamespace(
            function_id=req.get("function_id", ""),
            metadata=_metadata_ns(req.get("metadata")))
    elif request_type == "function_environment_reload_request":
        msg = SimpleNamespace(
            function_app_directory=req.get("function_app_directory", ""),
            environment_variables=dict(req.get("environment_variables") or {}))
    else:
        return None
    return SimpleNamespace(**{request_type: msg})


def _log_using_library():
    """`Using library: <module>, library version: <ver>` — matches the proxy
    worker dispatcher line emitted after (re)loading the runtime library."""
    try:
        _syslog.info("Using library: %s, library version: %s",
                     _rt, _worker_version())
    except Exception:  # logging must never break dispatch
        pass


def _log_control_received(request_type, req):
    """System log line per inbound control request. Text matches the classic
    proxy worker's dispatcher verbatim -- including request ID and worker id --
    so existing Kusto queries keep parsing without a Python-3.15-specific
    variant. request_id/worker_id are startup-scoped (as in the proxy worker)."""
    try:
        if request_type == "worker_init_request":
            _syslog.info(
                "Received WorkerInitRequest, python version %s, "
                "worker version %s, request ID %s. To enable debug level "
                "logging, please refer to "
                "https://aka.ms/python-enable-debug-logging",
                sys.version, _worker_version(), _request_id)
        elif request_type == "functions_metadata_request":
            _syslog.info(
                "Received WorkerMetadataRequest, request ID %s, worker id: %s",
                _request_id, _worker_id)
        elif request_type == "function_load_request":
            meta = req.get("metadata") or {}
            _syslog.info(
                "Received WorkerLoadRequest, request ID %s, function_id: %s, "
                "function_name: %s, worker_id: %s",
                _request_id, req.get("function_id", ""),
                meta.get("name", ""), _worker_id)
        elif request_type == "function_environment_reload_request":
            _syslog.info(
                "Received FunctionEnvironmentReloadRequest, request ID: %s, "
                "To enable debug level logging, please refer to "
                "https://aka.ms/python-enable-debug-logging",
                _request_id)
        else:
            name = "".join(p.capitalize() for p in request_type.split("_"))
            _syslog.info("Received %s.", name)
    except Exception as e:  # logging must never break dispatch
        print(f"{_CONSOLE_LOG_PREFIX} ERROR: received-log failed: {e}",
              file=sys.stderr, flush=True)


def handle_control(request_type, req):
    """Run one control-plane request. Rust prost-decodes it into ``req`` (a
    dict); we shape it for the runtime handler, run it, and return the response
    as a flat dict Rust maps back to a prost message. Returns None for an
    unknown request type."""
    msg = _build_control_message(request_type, req)
    if msg is None:
        _log("unknown control request: %r", request_type, level="WARNING")
        return None

    _log_control_received(request_type, req)

    if request_type == "worker_init_request":
        # The Host supplies the function app directory in the init message (not
        # via CLI). The v2 runtime imports ``function_app`` during indexing but
        # does NOT add that directory to sys.path, so do it before init runs.
        # Runtime selection must also use this authoritative directory because
        # the optional CLI app directory is normally empty at configure time.
        app_dir = req.get("function_app_directory", "")
        if app_dir:
            if app_dir not in sys.path:
                sys.path.insert(0, app_dir)
                _log("added function_app_directory to sys.path: %r", app_dir)
            _select_runtime(app_dir)
        _log_using_library()
        try:
            _rt.start_threadpool_executor()
        except AttributeError:
            pass
    elif request_type == "function_environment_reload_request":
        # Flex Consumption placeholder specialization: the customer
        # app and its ``.python_packages`` are only mounted now, so re-run the
        # dependency prioritization -- the v2 runtime's reload handler merely
        # ``sys.path.append``s the app dir and would otherwise leave customer
        # packages at the back. Mirrors proxy_worker's
        # DependencyManager.prioritize_customer_dependencies and
        # reload_library_worker calls on env reload.
        app_dir = req.get("function_app_directory", "")
        _prioritize_customer_dependencies(app_dir)
        _select_runtime(app_dir, req.get("environment_variables") or {})
        _log_using_library()

    # worker_init / env_reload set the runtime's module-global ``protos`` from
    # properties; pass it (harmless for the others, which reuse the global).
    props = {"protos": protos, "host": _host}
    req_obj = _WorkerRequest(request_type, msg, props)
    handler = getattr(_rt, request_type)
    try:
        resp = _run_coro(handler(req_obj))
    except Exception:  # pragma: no cover - surfaced to Rust as a log
        _log("%s handler error:\n%s", request_type, traceback.format_exc(),
             level="ERROR")
        raise
    if request_type == "function_environment_reload_request":
        try:
            _rt.start_threadpool_executor()
        except AttributeError:
            pass
    if resp is None:
        return None
    return resp.to_dict()


def handle_invocation_control(req):
    """Run an invocation on the pure-Python control path (deferred / http-v2).

    Native invocations go through ``invoke_native``; only deferred (SDK-type)
    bindings and http-v2 streaming reach here, running the runtime's standard
    ``invocation_request``. Rust passes datum tuples (see convert.rs); we rebuild
    the adapter ``ParameterBinding``/``TypedData`` inputs, run the handler, and
    return the ``InvocationResponse`` as a flat dict Rust maps to prost.
    """
    invocation_id = req.get("invocation_id", "")
    function_id = req.get("function_id", "")
    try:
        _syslog.info(
            "Received FunctionInvocationRequest, request ID %s, "
            "function_id: %s, invocation_id: %s, worker_id: %s",
            _request_id, function_id, invocation_id, _worker_id)
    except Exception:
        pass

    input_data = [
        protos.ParameterBinding(
            name=name, data=protos.TypedData.from_tuple(t))
        for name, t in (req.get("input_data") or [])
    ]
    trigger_metadata = {
        k: protos.TypedData.from_tuple(t)
        for k, t in (req.get("trigger_metadata") or {}).items()
    }

    tc = req.get("trace_context") or {}
    trace_context = SimpleNamespace(
        trace_parent=tc.get("trace_parent", ""),
        trace_state=tc.get("trace_state", ""),
        attributes=dict(tc.get("attributes") or {}))

    rc = req.get("retry_context") or {}
    exc = rc.get("exception")
    retry_context = SimpleNamespace(
        retry_count=int(rc.get("retry_count", 0)),
        max_retry_count=int(rc.get("max_retry_count", 0)),
        exception=(SimpleNamespace(**exc) if exc else
                   SimpleNamespace(message="", stack_trace="", source="")))

    invoc = SimpleNamespace(
        invocation_id=invocation_id,
        function_id=function_id,
        input_data=input_data,
        trigger_metadata=trigger_metadata,
        trace_context=trace_context,
        retry_context=retry_context)
    shim = SimpleNamespace(invocation_request=invoc)

    # The runtime reuses its module-global ``protos`` set at worker_init; the
    # dispatcher intentionally omits properties on invocations.
    req_obj = _WorkerRequest("FunctionInvocationRequest", shim)
    try:
        resp = _run_coro(_rt.invocation_request(req_obj))
    except Exception:  # pragma: no cover - surfaced to Rust as a log
        _log("invocation handler error:\n" + traceback.format_exc(),
             level="ERROR")
        raise
    if resp is None:
        return None
    return resp.to_dict()


def log_unhandled(desc):
    """Rust routes an unrecognized StreamingMessage content type here."""
    _log("unhandled content type: %s", desc, level="WARNING")


# --- Native invocation path (no Python protobuf on the hot path) -------------
#
# Rust decodes the InvocationRequest with prost and passes us "datum tuples":
#   scalar  -> (type_str, primitive)
#   http in -> ("http", {method,url,headers,params,query,body:<datum tuple|None>})
#   empty   -> None
# We turn those into real ``Datum`` objects (the runtime's protobuf-free
# currency), run the native runtime invocation, then turn the resulting
# ``Datum`` outputs back into datum tuples for Rust to encode with prost.

_native = None
_Datum = None
_control_path_cache = {}


def requires_control_path(function_id):
    """Whether an invocation for *function_id* must take the pure-Python control
    path (``handle`` -> ``_rt.invocation_request``) instead of the native prost
    path.

    The native path (native_invocation.py) intentionally does NOT support
    deferred (SDK-type) bindings or the http-v2 streaming path; both are handled
    only by the runtime's standard ``invocation_request``. So a function is
    routed to the control path when it has deferred bindings enabled, or when it
    is an HTTP function and http-v2 streaming is enabled for the app. Result is
    cached per function_id (the answer is fixed once indexing completes).
    """
    cached = _control_path_cache.get(function_id)
    if cached is not None:
        return cached
    result = False
    try:
        import importlib
        _functions = importlib.import_module(
            f"{_rt_name}.handle_event")._functions
        fi = _functions.get_function(function_id)
        if fi is not None:
            if getattr(fi, "deferred_bindings_enabled", False):
                result = True
            elif getattr(fi, "is_http_func", False):
                # http-v2 streaming lives only in the v2 runtime; v1 has no
                # such module, so this import (and thus the control path) only
                # ever triggers for v2 apps.
                try:
                    http_v2 = importlib.import_module(f"{_rt_name}.http_v2")
                    if http_v2.HttpV2Registry.http_v2_enabled():
                        result = True
                except ImportError:
                    pass
    except Exception as e:
        _log("requires_control_path check failed for %r: %s", function_id, e,
             level="WARNING")
        result = False
    _control_path_cache[function_id] = result
    return result


def _ensure_native():
    """Lazily import the selected runtime's native invocation entry + Datum type.

    Safe to call only after worker_init (which populates the runtime's function
    registry via the pure-Python control path in ``handle``). Resolves against
    the runtime chosen in ``configure`` (v2 ``azure_functions_runtime`` or v1
    ``azure_functions_runtime_v1``), so v1 apps get the native fast path too."""
    global _native, _Datum
    if _native is None:
        import importlib
        _native = importlib.import_module(f"{_rt_name}.native_invocation")
        _Datum = importlib.import_module(
            f"{_rt_name}.bindings.datumdef").Datum
    return _native


def _tuple_to_datum(t):
    """datum tuple (from Rust) -> runtime ``Datum`` (nested for http input)."""
    if t is None:
        return None
    type_str, value = t
    if type_str in ('collection_string', 'collection_bytes',
                    'collection_sint64', 'collection_double'):
        typed_data = protos.TypedData.from_tuple(t)
        return _Datum(getattr(typed_data, type_str), type_str)
    if type_str == 'http':
        body = value.get('body')
        return _Datum(dict(
            method=_Datum(value.get('method'), 'string'),
            url=_Datum(value.get('url'), 'string'),
            headers={k: _Datum(v, 'string')
                     for k, v in (value.get('headers') or {}).items()},
            params={k: _Datum(v, 'string')
                    for k, v in (value.get('params') or {}).items()},
            query={k: _Datum(v, 'string')
                   for k, v in (value.get('query') or {}).items()},
            body=(_tuple_to_datum(body) or _Datum(b'', 'bytes')),
        ), 'http')
    return _Datum(value, type_str)


def _flatten_cookies(cookies):
    """Flatten the runtime's ``List[SimpleCookie]`` into plain dicts of
    primitives so Rust (convert.rs) can build ``RpcHttpCookie`` prost messages
    without any Python protobuf on the native path.

    Mirrors the runtime's ``parse_to_rpc_http_cookie_list`` semantics: ``domain``
    and ``path`` are always emitted (possibly empty), ``secure``/``http_only`` are
    always booleans, ``same_site`` is pre-resolved to the RpcHttpCookie.SameSite
    enum integer (None=0, Lax=1, Strict=2, 'none'->ExplicitNone=3), ``expires`` is
    epoch seconds (or None) and ``max_age`` is a float (or None).
    """
    import datetime as _dt
    out = []
    for cookie in (cookies or []):
        for name, morsel in cookie.items():
            raw_ss = (morsel['samesite'] or '').lower()
            if raw_ss == 'lax':
                same_site = 1
            elif raw_ss == 'strict':
                same_site = 2
            elif raw_ss == 'none':
                same_site = 3
            else:
                same_site = 0

            expires = None
            exp_raw = morsel['expires']
            if exp_raw:
                try:
                    expires = int(_dt.datetime.strptime(
                        exp_raw, "%a, %d %b %Y %H:%M:%S GMT").timestamp())
                except Exception:
                    expires = None

            max_age = None
            ma_raw = morsel['max-age']
            if ma_raw not in (None, ''):
                try:
                    max_age = float(ma_raw)
                except Exception:
                    max_age = None

            out.append({
                'name': name,
                'value': morsel.value,
                'domain': morsel['domain'] or '',
                'path': morsel['path'] or '',
                'secure': bool(morsel['secure']),
                'http_only': bool(morsel['httponly']),
                'same_site': same_site,
                'expires': expires,
                'max_age': max_age,
            })
    return out


def _datum_to_tuple(d):
    """runtime ``Datum`` -> datum tuple (for Rust to prost-encode)."""
    if d is None or d.type is None:
        return None
    if d.type in ('dict', 'list'):
        return ('json', json.dumps(d.value))
    if d.type == 'bool':
        return ('int', int(d.value))
    if d.type == 'http':
        v = d.value
        return ('http', {
            'status_code': str(v['status_code'].value),
            'headers': {k: str(hv.value) for k, hv in v['headers'].items()},
            'cookies': _flatten_cookies(v.get('cookies')),
            'body': _datum_to_tuple(v['body']),
        })
    return (d.type, d.value)


def invoke_native(function_id, invocation_id, inputs, trigger_metadata,
                  trace_parent="", trace_state="", retry_context=None):
    """Entry called by Rust for the native invocation hot path.

    Returns ``(ok, return_datum_tuple, output_data_tuples, exception_text,
    exception_traceback)``.
    ``trace_parent``/``trace_state`` are the W3C trace context from the Host,
    forwarded to the native runtime so customer OpenTelemetry spans are parented
    correctly (parity with the control path's ``configure_opentelemetry``).
    """
    ni = _ensure_native()
    if not getattr(invoke_native, "_marked", False):
        _log("NATIVE-INVOKE-PATH active (prost in Rust, no Python protobuf on "
             "the invocation hot path)")
        invoke_native._marked = True
    # Per-invocation System log (parity with the proxy worker's
    # `Received FunctionInvocationRequest`). The invocation travels the native
    # prost path, so it never reaches _dispatch -- log it here.
    try:
        _syslog.info(
            "Received FunctionInvocationRequest, request ID %s, "
            "function_id: %s, invocation_id: %s, worker_id: %s",
            _request_id, function_id, invocation_id, _worker_id)
    except Exception:
        pass
    in_datums = [(name, _tuple_to_datum(t)) for name, t in inputs]
    meta = {k: _tuple_to_datum(t)
            for k, t in (trigger_metadata or {}).items()}
    retry_context = retry_context or {}
    retry_exception_data = retry_context.get("exception")
    retry_exception = None
    if retry_exception_data:
        retry_exception = protos.RpcException(
            message=retry_exception_data.get("message", ""),
            stack_trace=retry_exception_data.get("stack_trace", ""),
            source=retry_exception_data.get("source", ""),
            type=retry_exception_data.get("type", ""))
    retry_count = int(retry_context.get("retry_count", 0))
    max_retry_count = int(retry_context.get("max_retry_count", 0))
    # Prefer the synchronous native path: it runs the handler directly on THIS
    # (Rust-dispatched) thread with no event-loop funnel. async handlers are
    # not "handled" here and fall through to the single-loop coroutine path.
    handled, ok, ret, outputs, exc, stack_trace = ni.run_invocation_sync(
        invocation_id, function_id, in_datums, meta,
        trace_parent, trace_state, retry_count, max_retry_count,
        retry_exception)
    if not handled:
        ok, ret, outputs, exc, stack_trace = _run_coro(
            ni.invocation_request_native(
                invocation_id, function_id, in_datums, meta,
                trace_parent, trace_state, retry_count, max_retry_count,
                retry_exception))
    if not ok:
        return (False, None, [], exc, stack_trace)
    try:
        ret_tuple = _datum_to_tuple(ret)
        out_tuples = [(name, _datum_to_tuple(d)) for name, d in outputs]
    except Exception as ex:
        return (False, None, [], repr(ex), traceback.format_exc())
    return (True, ret_tuple, out_tuples, None, None)


def shutdown():
    try:
        if _rt is not None:
            _rt.stop_threadpool_executor()
    except Exception:
        pass
    if _loop is not None:
        _loop.call_soon_threadsafe(_loop.stop)
