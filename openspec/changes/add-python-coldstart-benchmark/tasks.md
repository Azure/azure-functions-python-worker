# Tasks

## 1. Build inputs and benchmark apps

- [ ] 1.1 Resolve the target ADO project and benchmark-pool/image authorization; record evidence and select the specified fallback only if the preferred pool is unavailable or unauthorized.
- [ ] 1.2 Add the 1ES pipeline entry, nightly `dev` schedule, disabled CI/PR triggers, version/app/ref/instance/profiling/SQL parameters, and Host build template; verify expanded jobs use the selected Host ref, publish Linux x64 with placeholder simulation, and record its SHA.
- [ ] 1.3 Add version-specific worker build jobs reusing `nix_env_gen.yml` or `r2p2_env_gen.yml`; parameterize their feed without changing existing defaults, stage the nuspec worker tree, and verify payload validation, executable bits, commit provenance, and tar round trips.
- [ ] 1.4 Add anonymous v2 HelloHttp and opt-in v1 apps with pinned version-appropriate app dependencies vendored under `.python_packages/lib/site-packages`; verify GET/POST routing and runtime import origins for the selected interpreter.
- [ ] 1.5 Verify whether the optional HTTP streaming extension works with each supported worker; if supported, add the pinned opt-in streaming app and verify its endpoint, otherwise document the unsupported variant and leave it disabled.

## 2. Assignment and sample execution

- [x] 2.1 Implement Host-compatible assignment key generation and AES-CBC/PKCS7 context encryption in focused scripts; add and pass tests for key parsing, random IV, round-trip plaintext, padding, SHA-256 hash, and malformed input.
- [ ] 2.2 Implement artifact acquisition, matching Python selection, and isolated Host startup/warmup with bounded retries; verify the selected worker directory, executable, interpreter version, process/channel identity, and always-run logs and cleanup.
- [x] 2.3 Implement specialization and first-request timing with assignment HTTP 200 or 202, first-GET HTTP 200, and timeouts, three monotonic outputs, secret masking, and `WEBSITE_RUN_FROM_PACKAGE=1`; verify a successful local simulated assignment and invalid-status/timeout failure paths.
- [x] 2.4 Implement positive placeholder reuse correlation and fail on the two prohibited Host messages or unverified identity; test reuse, restart, delayed shutdown, and missing-evidence cases without including invalid samples.
- [x] 2.5 Verify anonymous assignment and invocation without external storage using file-backed secrets; if necessary test isolated Azurite, and use an existing Key Vault connection only if both fail, recording the evidence and required configuration.
- [ ] 2.6 Add isolated, bounded instance-1 Python profiling and profile publication with no profiled samples in metrics; verify disabled and enabled modes, process targeting, cleanup, and visible failures.

## 3. Processing and operator experience

- [x] 3.1 Implement per-version/app `stageDependencies` aggregation and nearest-rank P50/P75/P99 for all three metrics; add and pass tests for one sample, 20 samples, ordering, duplicates, empty sets, invalid values, missing samples, and failed placeholder hits.
- [x] 3.2 Publish JSON with every required sample, metric, commit, build, image, CPU and placeholder-hit field and attach a headings-and-bullets summary; verify the artifact and summary against representative inputs and missing-output cases.
- [x] 3.3 Add SQL persistence behind explicit enablement and an existing supplied connection, without new secrets; verify the default performs no SQL write and JSON/summary publication remains independent.
- [x] 3.4 Document manual queueing, parameters, feeds, storage, profiling, pool choice, artifacts, and the precise GET/assignment/total boundaries in `docs/` and navigation; verify the rendered docs and clearly distinguish CI placeholder specialization from Azure provisioning.

## 4. End-to-end acceptance and delivery

- [x] 4.1 Run the new script unit tests and relevant repository lint/docs checks locally; record exact commands and results.
- [ ] 4.2 Queue a manual Linux run for at least one Python version with the configured sample set; verify every sample passes, the intended worker and placeholder reuse are confirmed, all percentile sets appear in the summary, and the JSON artifact is published.
- [x] 4.3 Review changes and open a PR using the repository template and complete its checklist; include exact validation results and a link to the manual run, or explicitly state why a run could not be queued, plus any fallback-pool noise.
