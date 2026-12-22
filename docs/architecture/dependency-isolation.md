# Dependency Isolation & Placeholder Specialization

In Linux Consumption and Flex Consumption, warm standby ("placeholder") containers boot the worker process **before** any customer function app or `.python_packages` directory is mounted. When a container is specialized to a customer site via `FunctionEnvironmentReloadRequest` (or during `WorkerInitRequest` on Dedicated/Premium plans), the worker must promote customer dependencies ahead of bundled worker packages.

---

## `sys.path` Search Priority After Specialization

Across both `proxy_worker` (`3.13–3.14`) and `r2p2` (`3.15+`), specialized `sys.path` ordering guarantees customer-pinned packages take precedence:

```text
1. Customer packages        (<app_dir>/.python_packages/lib/site-packages)
2. Bundled worker runtime   (workers_dir — fallback azure_functions_runtime v2/v1)
3. Customer app directory   (function_app_directory — function_app.py & user modules)
```

---

## Evolution of Isolation Across Worker Generations

### Python ≤ 3.14 (`DependencyManager`)
In `workers/azure_functions_worker/utils/dependency.py` and `workers/proxy_worker/utils/dependency.py`:

1. **Cold Placeholder Boot (`use_worker_dependencies`)**: Forces worker dependencies first on `sys.path` so `grpcio` and `google.protobuf` C-extensions load from the worker's verified bundle rather than unverified paths.
2. **Specialization (`prioritize_customer_dependencies`)**: Reorders `sys.path` so customer `.python_packages` come first and clears previously imported worker copies of customer-overridable libraries.
3. **Structural Limitation**: Because `google.protobuf` uses a process-global C descriptor pool (`upb` / C++ extension), loading `protobuf` in the worker process at boot could still clash with incompatible `protobuf` versions pinned by customer apps.

### Python 3.15+ R2P2 (`bridge.py` + Namespace-Safe Eviction)
R2P2 eliminates transport collisions completely and hardens `sys.modules` eviction in [`workers/r2p2/bridge/bridge.py`](https://github.com/Azure/azure-functions-python-worker/blob/dev/workers/r2p2/bridge/bridge.py):

1. **Zero Transport Pollution**: Rust (`tonic` + `prost`) owns gRPC and Protobuf on the native side, while `protos_adapter.py` is pure stdlib Python. Neither `grpcio` nor `google.protobuf` is ever imported into `sys.modules`.
2. **PEP 420 Namespace-Preserving Module Eviction (`_clear_modules_from_path`)**:
   - **Retains shared namespace parents**: Namespace packages without `__file__` (such as `azure` and `azurefunctions`) have no module initializer to re-run and dynamically follow `sys.path`; keeping them preserves already-attached customer child packages.
   - **Evicts file-backed worker packages & descendants**: Any module whose `__file__` resolves under `workers_dir` is evicted together with all cached submodule descendants.
   - **Detaches stale parent attributes**: When evicting `parent.child` from a retained `parent` namespace, `parent.__dict__.pop("child", None)` removes the stale attribute so `from parent import child` cleanly re-imports from the customer's `.python_packages`.
   - **Protected bridge modules**: `bridge`, `protos_adapter`, and active runtime prefixes remain protected across specialization, followed by `importlib.invalidate_caches()`.

```mermaid
flowchart LR
    Reload["FunctionEnvironmentReloadRequest"] --> Clear["_clear_modules_from_path(workers_dir)"]
    Clear --> NS{"Module has __file__<br/>under workers_dir?"}
    NS -->|"No (PEP 420 namespace:<br/>azure, azurefunctions)"| Keep["Keep namespace parent in sys.modules<br/>(search path tracks new sys.path)"]
    NS -->|"Yes (file-backed worker pkg)"| Evict["Evict module + cached descendants<br/>& pop stale attr on retained parent"]
    Keep --> Reorder["_prioritize_customer_dependencies(app_dir)"]
    Evict --> Reorder
    Reorder --> Invalidate["importlib.invalidate_caches()<br/>+ _select_runtime(app_dir)"]
```

### Python 3.15+ Version-Aware Isolation

Unlike Python ≤ 3.12, where `PYTHON_ISOLATE_WORKER_DEPENDENCIES` gated eviction, 3.15+ R2P2 always isolates. It evicts only the bundled packages that the customer's `.python_packages` actually conflicts with. This avoids re-importing `azure.functions` and `werkzeug` on cold start when the app does not ship different versions of them.

1. **Bundled-dependency manifest**: Packaging (`eng/pack/scripts/r2p2_dependency_manifest.py`) writes `worker_dependencies.json` into the payload. It lists each bundled third-party distribution's normalized name, version, bundled requirements, and module roots, for example `azure-functions` → `azure/functions`. The worker-owned runtimes are never listed, and they stay protected.
2. **Customer versions**: At specialization, the bridge reads customer distribution names and versions from the `*.dist-info` and `*.egg-info` directory names in `.python_packages/lib/site-packages`. It never opens files.
3. **Keep or evict** (exact version strings after name normalization):
    - **Retained**: the customer does not ship the distribution, or ships the same version.
    - **Evicted**: the customer ships a different version, or ships the package roots without metadata (vendored).
    - **Evicted**: the distribution requires another bundled distribution that is evicted (transitive).
    - **Evicted**: any worker module under `workers_dir` that no manifest root covers.
4. **Fallback**: If the manifest is missing or invalid, the bridge evicts every worker-backed module, as before.
5. **Not configurable**: No app setting changes this behaviour, and `PYTHON_ISOLATE_WORKER_DEPENDENCIES` is ignored on 3.15+.
6. **Diagnostics**: Each specialization logs one system line, for example `R2P2 dependency isolation: retained=[werkzeug==3.1.9, ...] evicted=[azure-functions==2.4.0->1.24.0] mode=version-aware`. Each eviction shows the worker version followed by the customer version, `unversioned`, or `requires <dist>`. The mode is `fallback` when the manifest cannot be used.

Related cold-start measures run alongside isolation:

- **Runtime preload**: `bridge.configure()` also imports the runtime it did not select. In a placeholder it selects v1 because no `function_app.py` exists yet, so it preloads v2, and selecting the v2 runtime at reload finds it already in `sys.modules`.
- **App read-ahead**: When the environment reload request arrives, the Rust worker (`workers/r2p2/src/prefetch.rs`) starts background threads that read the app's `.py`, `.pyc`, `.so` and `.pyd` files, including `.python_packages`, so Python's imports find them in the OS page cache. It runs once per process, skips files built for other Python versions, stops at 256 MB, and logs one `R2P2 prefetch:` line. Nothing waits for it.

`validate_worker_payload.py` rejects R2P2 payloads that lack a valid manifest. The payload does not ship `.pyc` files.
