# Design

## Context

The repository's `eng/ci/integration-tests.yml` uses the 1ES unofficial
pipeline and `eng/templates/official/jobs/ci-e2e-tests.yml` uses the standard
Linux pool. The Host reference reviewed at commit `60c858c0136393504ab5e99556b74426a6d67eaf`
builds the Host and apps once, distributes tar archives, runs fresh-agent
samples, and uses nearest-rank percentiles. Its Linux timing reports only the
GET after encrypted assignment.

The Host checks `languageWorkers:python:arguments`, not the Python
`worker.config.json`'s built-in `-X no_debug_ranges`, when deciding whether
custom arguments prevent placeholder reuse. The Host substitutes the runtime
version in `defaultWorkerPath` before testing for the worker file. Its warmup
response does not itself wait for the worker warmup response.

The existing Linux packaging templates authenticate
`public/PythonWorker_PublicPackages`, not the requested
`public/upstream-public`. They stage a flat payload. The NuGet layout adds
`worker.config.json` and nests it below `<version>/LINUX/X64`. For 3.13 and
3.14, `workers/pyproject.toml` pins both runtime packages in the worker payload;
the proxy selects a runtime by programming model and promotes app dependencies
during environment reload. The R2P2 script stages both pinned runtime packages
and overlays this commit's native invocation and executor modules.

## Goals / Non-Goals

**Goals:**

- Compare commit-specific worker builds using the Host's Linux measurement
  boundary while making worker reuse and provenance verifiable.
- Keep independent build, sample, and processing units reusable and bounded.

**Non-Goals:**

- Azure infrastructure provisioning latency, Windows, IIS, PerfView, JIT
  tracing, worker runtime changes, or changes to release pipelines.
- A production deployment or a claim that CI timings match Azure production.

## Decisions

### Build once, sample independently

Add `eng/ci/coldstart.yml` with the 1ES and engineering resources, nightly
`dev` schedule, disabled CI/PR triggers, and reusable job/step templates under
`eng/templates`. Build the selected Host ref in one job using the Host checkout's
SDK requirements and `dotnet publish` with
`-c Release -r linux-x64 -p:PlaceholderSimulation=true`; record its SHA.
For each Python version, use the existing Linux or R2P2 build template, stage
the nuspec-compatible worker tree and version-matched apps, and archive Host
and per-version payloads as tar.gz artifacts. This avoids repeated restore/feed
traffic and preserves execute bits.

Use the Host's 20-instance list by default; expose a configurable instance
list and reject empty, invalid, or duplicate entries. Default to HelloHttp on
3.12/3.13/3.14; 3.15 is opt-in. Include the v1 variant as opt-in and add the
streaming variant only after its extension is verified compatible, disabled by
default. Define stable, collision-free job/output keys for version, app, and
instance so the Process stage can reference `stageDependencies`.

The requested benchmarking pool/image is preferred. The ADO MCP returned
`TF400813` while listing projects, so access is **not verified**. Confirm the
actual target project's queue permissions before selecting it; only if the
pool/image is unavailable or unauthorized use the repository's existing
`1es-pool-azfunc` / `1es-ubuntu-24.04-min` and flag increased noise in the PR
and summary. Do not silently interpret an unrelated build failure as a pool
access failure.

### Reuse packaging and control dependencies

Select each interpreter with `UsePythonVersion@0`, ensure the Host resolves
that interpreter, and set `FUNCTIONS_WORKER_RUNTIME_VERSION` before startup.
Set `languageWorkers__python__workerDirectory` to the artifact's explicit
worker root, without setting `languageWorkers__python__arguments`. Validate
the resolved `worker.py`, executable and version with Host logs and process
evidence; account for the R2P2 shim replacing itself with a native executable
and for its matching CPython shared-library requirement.

Use the package templates rather than rebuilding an approximation. To honor the
requested `public/upstream-public` feed without altering existing release
behavior, make feed selection an optional parameter on shared packaging
templates with their existing feed as the default, and select the requested
feed only in this pipeline. Use the approved PyPI proxy only when no feed is
authenticated. Keep app SDK requirements explicitly pinned, with interpreter
markers where necessary. Verify package availability and import origins in
each version: proxy worker payloads already contain both runtime packages, so
do not vendor duplicate runtime packages into the app unless a validated
version/model needs them. In particular, avoid replacing R2P2's overlaid
runtime modules with app copies.

### Warm, assign, and prove reuse

Each sample gets an isolated agent and matching interpreter. Start the
published Host on port 5000 with `FUNCTIONS_WORKER_RUNTIME=python`,
`WEBSITE_RUN_FROM_PACKAGE=1`, a stable site name, per-sample instance ID,
isolated `HOME`, Flex Consumption settings, and a fresh random 32-byte
`WEBSITE_AUTH_ENCRYPTION_KEY`. Register that value as a secret before use.

Retry `/api/warmup?restart=1` until HTTP 200 within a deadline. Because this
HTTP response is not a worker warmup completion barrier, additionally wait
for positive Host channel/worker readiness and capture worker identity before
assignment. Encode `HostAssignmentContext` with a fresh IV, AES-CBC/PKCS7 and
SHA-256 key hash in the Host's `<IV>.<ciphertext>.<hash>` base64 format, then
POST `/admin/instance/assign` with `x-functions-key: test`. Use the same key
for encryption and Host configuration; never print it or assignment plaintext
containing secrets.

Confirm successful environment reload and correlate worker identity before and
after specialization; do not infer a hit merely from the absence of the two
known negative log messages. Fail closed if identity cannot be established, if
either negative message appears, or if Host/environment reload fails. Capture
stdout/stderr and terminate only the recorded Host process in always-run
cleanup. Account for the Host's delayed placeholder shutdown when determining
the observation window.

The Host reference uses Key Vault storage, but it does not prove storage is
necessary for this anonymous app. First validate no-storage assignment and
invocation with file-backed secrets; if that does not work, start an isolated
local Azurite instance and verify again. Use an existing Key Vault connection
only if neither works, document the concrete requirement, and never put the
random assignment key in Key Vault.

### Keep metrics honest

Use separate monotonic stopwatches around the assignment POST and first Hello
GET, with request and overall deadlines. Accept HTTP 200 or 202 for assignment
and require HTTP 200 for the first GET. The current Host returns 202 when it
accepts an asynchronous assignment, so the GET may include remaining
specialization work; accepted status alone does not establish worker reuse.
`coldStartLatency` is GET-only; `assignLatency` is POST-only; `totalLatency`
is their sum, not a broader elapsed interval. Output metrics, placeholder-hit
status and per-agent metadata under named job outputs. Processing must inspect
every expected instance, reject missing/invalid/failed samples rather than
coercing them to zero, and calculate nearest-rank P50/P75/P99 for each metric.
Publish JSON and a headings-and-bullets summary, including per-sample agent
image and CPU count when heterogeneous.

Optional SQL writes require an explicit parameter and an existing supplied
connection; publication of the JSON and summary does not require SQL.
Profiling is a separate, bounded diagnostic execution for instance 1, using
py-spy, import-time tracing, or both only when supported by the actual worker.
It publishes a profile artifact but never feeds latency aggregation. A
separate diagnostic execution avoids contaminating a required sample; a
profiling failure is visible and must not silently produce fabricated data.

### Scripts and validation

Place encryption, orchestration, validation, and aggregation logic in focused
`eng/scripts/coldstart/` scripts rather than large YAML blocks. Add
standard-library-style tests alongside `eng/pack/tests` covering assignment
format/decryption, percentile edge cases, and missing/failed sample handling.
Document queuing, interpretation, storage, feeds, profiling, and the explicit
measurement boundaries in `docs/` and its navigation.

## Risks / Trade-offs

- [Pool authorization or Host checkout permissions unavailable] -> Verify
  project permissions; use the documented pool fallback only when justified
  and record the choice. Manual-run acceptance remains blocked without access.
- [Warmup 200 precedes worker readiness] -> Gate assignment on positive
  readiness and identity evidence, not only the HTTP response.
- [Host changes alter logs, environment reload, or encryption] -> Pin the Host
  SHA in each result, fail closed, and test against the selected Host revision.
- [App dependencies override bundled runtimes or R2P2 overlays] -> Pin and
  validate import origins and only vendor runtime packages when proven needed.
- [No-storage simulation fails] -> Try isolated Azurite before using any
  existing external secret; document the validated configuration.
- [Agent noise or profiling biases percentiles] -> Fresh sample agents,
  captured hardware/image provenance, and a separate profiling-only execution.

## Migration Plan

Add the opt-in manual pipeline first and validate one Python version end to
end before enabling the nightly schedule. Roll back by disabling the pipeline;
there is no worker or production data migration. Leave optional SQL disabled
unless an existing connection is deliberately configured.
