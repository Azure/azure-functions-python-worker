# Spec Delta

## Purpose

Provide repeatable Linux measurements of Python Function App specialization
and first invocation using a locally built Host and the current worker commit.

## ADDED Requirements

### Requirement: Nightly and manual Linux benchmark
The pipeline SHALL run nightly for `dev` and allow manual queueing, without CI
or PR triggers. It SHALL expose Python versions, app inclusion, Host ref,
sample instances, optional profiling, and optional SQL persistence.

#### Scenario: Default run configuration
- **WHEN** the pipeline is queued with defaults
- **THEN** it uses Python 3.12, 3.13, and 3.14 and the Host `dev` ref, and does not enable profiling or SQL persistence

#### Scenario: Opt-in interpreter
- **WHEN** Python 3.15 is explicitly selected
- **THEN** the pipeline builds and benchmarks its R2P2 worker payload

### Requirement: Build once and fan out
The pipeline SHALL build the selected Host revision once and each selected
Python worker and app set once per version, then run each configured
version/app/instance sample in a separate Linux job.

#### Scenario: Artifacts are shared safely
- **WHEN** sample jobs start
- **THEN** they retrieve the appropriate Host and worker/app artifacts without rebuilding them and retain Linux executable permissions

### Requirement: Benchmark worker identity
Each sample SHALL run the Python worker built from the current commit with its
matching Python interpreter, record the Host commit, and report the worker
directory, executable and actual Python version.

#### Scenario: Incorrect worker or interpreter
- **WHEN** the launched worker cannot be verified against the selected payload or interpreter
- **THEN** the sample fails and cannot contribute to percentiles

### Requirement: Python application packaging
The pipeline SHALL provide an anonymous v2 HTTP benchmark app returning static
text, with all app dependencies pinned and vendored in the deployment layout.
Optional app variants SHALL be independently selectable.

#### Scenario: Default application
- **WHEN** the default app is benchmarked
- **THEN** GET and POST to its Hello route are available without function authentication

### Requirement: Placeholder warmup and specialization
Each sample SHALL start the Host in simulated Linux placeholder mode with Python
selected, warm the placeholder, and specialize it with an encrypted assignment
containing the benchmark app path.

#### Scenario: Warmup or assignment fails
- **WHEN** warmup cannot return HTTP 200 within the deadline or assignment returns a response other than HTTP 200 or 202 or times out
- **THEN** the sample fails, publishes diagnostic logs, and stops its Host

### Requirement: Assignment key isolation
Each sample SHALL generate a fresh random 32-byte assignment key, pass the same
key to the Host and assignment encoder, and keep it secret in pipeline output.

#### Scenario: Encrypted assignment
- **WHEN** an assignment is sent
- **THEN** its encrypted context uses the Host-compatible IV, AES-CBC/PKCS7 ciphertext, and key-hash format

### Requirement: Verified placeholder reuse
Each accepted sample SHALL establish that the intended warmed Python worker
survives specialization, using positive worker identity evidence and Host logs.
Read-only app classification SHALL be enabled without custom worker arguments.

#### Scenario: Placeholder was discarded
- **WHEN** Host logs contain `App will not use placeholder channel` or `Shutting down placeholder worker`, or positive reuse evidence is absent
- **THEN** the sample fails and records that placeholder reuse was not confirmed

#### Scenario: Placeholder reused
- **WHEN** identity and logs confirm the warmed worker was reused after specialization
- **THEN** the sample records a placeholder hit

### Requirement: Measurement boundaries
Each sample SHALL measure assignment and the first Hello GET separately with a
monotonic clock and bounded requests. `coldStartLatency` SHALL be the GET only;
`assignLatency` SHALL be assignment only; `totalLatency` SHALL be their sum.
Assignment SHALL accept only HTTP 200 or 202, and the first GET SHALL require
HTTP 200.

#### Scenario: First request succeeds
- **WHEN** assignment returns HTTP 200 or 202 and the first Hello GET returns HTTP 200
- **THEN** the sample publishes all three latency outputs and identifies their units

#### Scenario: First request fails
- **WHEN** the Hello GET times out or returns a non-200 response
- **THEN** the sample fails and does not publish an accepted latency

### Requirement: Complete and accurate aggregation
The processing stage SHALL aggregate the configured accepted samples per
Python version and app and compute nearest-rank P50, P75, and P99 independently
for all three latency metrics.

#### Scenario: A sample is missing or invalid
- **WHEN** any configured sample is missing, failed, nonnumeric, or not confirmed as a placeholder hit
- **THEN** processing fails that benchmark group rather than treating it as zero or publishing successful percentiles

#### Scenario: Complete sample set
- **WHEN** every configured sample in a group is valid
- **THEN** its percentiles are computed from the sorted sample values using index `ceil(n * percentile) - 1`

### Requirement: Results and provenance
Each completed benchmark group SHALL publish JSON and attach a run summary
with samples, percentiles, Python version, worker and Host commits, build ID
and number, agent image, CPU count, and placeholder-hit counts.

#### Scenario: Published result
- **WHEN** processing succeeds
- **THEN** the JSON artifact contains all required provenance and the summary presents the three sets of percentiles with headings and bullets

### Requirement: Isolated optional profiling
When profiling is enabled, the pipeline SHALL collect a bounded profile of the
Python worker for instance 1 in a separate diagnostic execution and publish it
without including profiled timings in benchmark samples.

#### Scenario: Profiling is disabled
- **WHEN** profiling is not requested
- **THEN** no profiling process runs or profile artifact is required

### Requirement: Safe optional persistence
SQL persistence SHALL be disabled by default and SHALL require both an explicit
enablement parameter and an existing configured connection.

#### Scenario: Persistence is not configured
- **WHEN** SQL persistence is disabled or no existing connection is supplied
- **THEN** no SQL write is attempted and JSON and summary publication remain independent

### Requirement: Operations documentation
The repository SHALL document manual queueing, inputs, artifacts, and the exact
timing boundaries, including that the benchmark measures warmed-placeholder
specialization and a first request on a CI agent, not Azure provisioning time.

#### Scenario: Operator interprets a result
- **WHEN** an operator reads the documentation and run summary
- **THEN** they can distinguish assignment, GET-only, and total timing and identify the Host and worker commits
