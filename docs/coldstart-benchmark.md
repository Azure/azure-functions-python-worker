# Python cold-start benchmark

The Azure DevOps pipeline at `eng/ci/coldstart.yml` measures **warmed
placeholder specialization and the first request on a Linux CI agent**. It
does not measure Azure resource provisioning or production cold-start latency.

## Queue a run

In Azure DevOps, open the pipeline configured for `eng/ci/coldstart.yml`,
select **Run pipeline**, and choose a branch containing the pipeline.
For a smoke run, set `pythonVersions` to `3.12` and `runInstances` to `1`.
The YAML also schedules `dev` nightly at 05:00 UTC; CI and PR triggers are off.

Benchmark jobs inherit `1es-pool-azfunc` with the Linux image
`1es-ubuntu-24.04-min` from `eng/ci/coldstart.yml`. The 1ES SDL source analysis
stage uses `1es-windows-2022` in the same pool. Verify that the pipeline is
authorized to use the pool before relying on the schedule. Results report
the benchmark image; account for image differences when comparing timings.

## Parameters

- `hostRepoRef`: Host branch, tag, or commit; defaults to `dev`. Results
  record the exact checked-out Host SHA and the worker commit.
- `pythonVersions`: comma-separated versions; defaults to `3.12,3.14,3.15`.
  Python `3.15` benchmarks R2P2. Python `3.13` can still be selected manually.
- `runInstances`: distinct positive sample IDs, comma-separated; defaults
  to `1` through `20`. Each version/app gets one job whose matrix runs every
  sample on its own agent (`sample_<id>` legs).
- `includeHelloHttp`: anonymous v2 GET/POST app, enabled by default.
- `includeHelloHttpStream`: off by default. Adds an anonymous FastAPI
  `StreamingResponse` app (`azurefunctions-extensions-http-fastapi`). Its
  assignment enables `PYTHON_ENABLE_INIT_INDEXING`, which HTTP streaming needs.
- `useAuthenticatedFeed`: use `public/upstream-public` by default. Switch
  it off to use the approved PyPI proxy when feed authentication is unavailable.
  Every job configures the index before `UsePythonVersion`, because installing
  an uncached interpreter upgrades pip and agents cannot reach `pypi.org`.
- `collectPyTrace`: off by default. Profiles instance `1` of each selected
  version/app in a separate job, even if sample `1` isn't in `runInstances`.
  The agent must permit py-spy to attach to the actual worker. An attach or
  collection failure fails the diagnostic job without affecting sample results.
- `persistSql`: off by default. Writes already-published results only when
  explicitly enabled and an existing `ColdStartResultsSqlConnectionString`
  is supplied. No connection is needed to publish JSON or the summary.

The anonymous apps use file-backed Host secrets and do not require external
storage for the verified Linux placeholder scenario. Each job creates and
masks a fresh assignment encryption key; do not configure one as a variable.

As on the platform, workers load app packages from the fixed path
`/home/site/wwwroot/.python_packages`. Each sample job creates an empty
`/home/site/wwwroot` with `sudo` and copies the app into it after placeholder
warmup and before assignment, simulating the content mount. For local runs,
pass `-SiteRoot` an empty directory or empty `/home/site/wwwroot` first.

## Interpret the results

- `assignLatency`: the encrypted assignment POST. HTTP 200 and 202 are
  accepted. For 202, some specialization work may still be pending.
- `coldStartLatency`: the first Hello GET, which must return HTTP 200. This
  interval can include pending specialization. It does not include the POST.
- `totalLatency`: the sum of those two request durations, not a stopwatch
  covering warmup or the later worker-reuse checks.

All timings are in milliseconds. Results require positive evidence that the
warmed worker handled the first request. Missing, failed, or unverified
samples fail their version/app group rather than contributing zeroes; the
group's summary is then marked FAILED and lists each invalid sample.

Look for `coldstart_py<major>_<minor>_<app>` and the run summary for raw
samples, independent nearest-rank P50/P75/P99 values, and provenance. Each
successful sample also publishes a small `sample_py<major>_<minor>_<app>_<id>`
artifact, which Process reads instead of cross-job output variables.
Optional `profile_py<major>_<minor>_<app>` artifacts contain a Speedscope
file; profiled timings are never aggregated. Redacted Host stdout and stderr
appear in the sample job's cleanup step, including on failure.
