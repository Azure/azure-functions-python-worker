# Proposal

## Why

The worker repository lacks a repeatable, commit-specific measurement of Python
Function App startup through a warmed Azure Functions Host placeholder. A
nightly Linux benchmark will make specialization and first-request regressions
visible without conflating them with Azure infrastructure provisioning.

## What Changes

- Add a manually queueable, nightly Linux pipeline that builds a selected Host
  revision and this commit's matching Python worker payloads once, then runs
  independent samples for each selected Python version and benchmark app.
- Measure assignment, first HTTP request, and their sum separately; reject
  samples that fail, use the wrong worker, or do not reuse the placeholder.
- Publish complete sample data, P50/P75/P99, provenance and placeholder-hit
  counts as a JSON artifact and a readable run summary. Support optional,
  isolated Python profiling and opt-in SQL persistence without new secrets.
- Add pinned, packaged Python benchmark apps, reusable scripts and templates,
  focused script tests, and documentation of measurement and queueing.

## Capabilities

### New Capabilities

- `python-coldstart-benchmark`: Build, measure, validate, and report Linux
  warmed-placeholder Python cold-start benchmarks.

### Modified Capabilities

None.

## Impact

- Adds Azure DevOps CI templates, benchmark apps and scripts, tests, and docs.
- Depends on Host source and its placeholder simulation, Python and .NET build
  tools, authenticated package feeds or the approved proxy, and Linux agents.
- Leaves worker runtime code, `global.json`, `NuGet.config`, and release
  pipelines unchanged. Windows, IIS, PerfView, and JIT tracing are excluded.
- Access to the dedicated benchmarking pool and an actual manual pipeline run
  remain to be verified during implementation.
