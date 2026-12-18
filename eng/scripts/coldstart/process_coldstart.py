# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
"""Validate and summarize independent cold-start samples."""

import argparse
import json
import math
import os
from pathlib import Path
import sys


METRICS = ("coldStartLatency", "assignLatency", "totalLatency")
PERCENTILES = (("P50", 0.50), ("P75", 0.75), ("P99", 0.99))
METADATA_KEYS = (
    "pythonVersion", "app", "workerCommit", "hostCommit", "buildId",
    "buildNumber",
)


def _number(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number")
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{label} must be finite and nonnegative")
    return value


def percentile(values, q):
    """Return a nearest-rank percentile, without modifying the input."""
    values = [_number(value, "latency") for value in values]
    if not values:
        raise ValueError("at least one sample is required")
    if isinstance(q, bool) or not isinstance(q, (int, float)) or not 0 < q <= 1:
        raise ValueError("percentile must be in (0, 1]")
    return sorted(values)[math.ceil(len(values) * q) - 1]


def aggregate(expected_instances, samples, metadata):
    """Reject incomplete sample sets before computing their percentiles."""
    expected = list(expected_instances)
    if (not expected or any(isinstance(i, bool) or not isinstance(i, int) or i < 1
                            for i in expected)):
        raise ValueError("expected instances must be distinct positive integers")
    expected_ids = set(expected)
    if len(expected_ids) != len(expected):
        raise ValueError("expected instances must be distinct positive integers")

    for key in METADATA_KEYS:
        if not isinstance(metadata.get(key), str) or not metadata[key].strip():
            raise ValueError(f"missing result metadata: {key}")

    by_instance = {}
    for sample in samples:
        instance = sample.get("instance")
        if (isinstance(instance, bool) or not isinstance(instance, int)
                or instance not in expected_ids or instance in by_instance):
            raise ValueError(f"unexpected or duplicate sample instance: {instance!r}")
        if sample.get("placeholderHit") is not True:
            raise ValueError(f"sample {instance} did not confirm placeholder reuse")
        image = sample.get("agentImage")
        cpu_count = sample.get("cpuCount")
        if not isinstance(image, str) or not image.strip():
            raise ValueError(f"sample {instance} has no agent image")
        if isinstance(cpu_count, bool) or not isinstance(cpu_count, int) or cpu_count < 1:
            raise ValueError(f"sample {instance} has invalid CPU count")

        measured = {metric: _number(sample.get(metric), metric) for metric in METRICS}
        if not math.isclose(
            measured["totalLatency"],
            measured["assignLatency"] + measured["coldStartLatency"],
            rel_tol=1e-9,
            abs_tol=0.000002,
        ):
            raise ValueError(f"sample {instance} has an inconsistent total latency")
        by_instance[instance] = {
            "instance": instance,
            **measured,
            "placeholderHit": True,
            "agentImage": image,
            "cpuCount": cpu_count,
        }

    missing = sorted(expected_ids - by_instance.keys())
    if missing:
        raise ValueError(f"missing samples: {', '.join(map(str, missing))}")

    ordered = [by_instance[instance] for instance in sorted(expected)]
    return {
        "schemaVersion": 1,
        **{key: metadata[key] for key in METADATA_KEYS},
        "unit": "milliseconds",
        "samples": ordered,
        "percentiles": {
            metric: {
                name: percentile([sample[metric] for sample in ordered], fraction)
                for name, fraction in PERCENTILES
            }
            for metric in METRICS
        },
        "placeholderHits": {"expected": len(expected), "confirmed": len(ordered)},
    }


SAMPLE_FIELDS = {
    "COLD": "coldStartLatency", "ASSIGN": "assignLatency", "TOTAL": "totalLatency",
    "PLACEHOLDER_HIT": "placeholderHit", "AGENT_IMAGE": "agentImage", "CPU_COUNT": "cpuCount",
}


def sample_artifact_name(python_version, app, instance):
    return f"sample_py{python_version.replace('.', '_')}_{app}_{instance}"


def _environ_from_samples(directory, python_version, app, instances):
    """Map per-sample result artifacts onto the COLDSTART_<id>_* inputs.

    A sample job publishes its artifact only after every step succeeded, so a
    readable file stands in for the job status; a missing one stays missing.
    """
    environ = {}
    for instance in instances:
        path = (Path(directory) / sample_artifact_name(python_version, app, instance)
                / "sample.json")
        try:
            values = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(values, dict):
            continue
        prefix = f"COLDSTART_{instance}_"
        environ[prefix + "JOB_STATUS"] = "Succeeded"
        for name, key in SAMPLE_FIELDS.items():
            value = values.get(key)
            if value is not None:
                environ[prefix + name] = str(value)
    return environ


def _read_sample(instance, environ):
    prefix = f"COLDSTART_{instance}_"

    def required(name):
        value = environ.get(prefix + name, "")
        if not value or value.startswith("$("):
            raise ValueError(f"sample {instance} is missing {name}")
        return value

    try:
        if required("JOB_STATUS") != "Succeeded":
            raise ValueError("sample job did not succeed")
        return {
            "instance": instance,
            "coldStartLatency": float(required("COLD")),
            "assignLatency": float(required("ASSIGN")),
            "totalLatency": float(required("TOTAL")),
            "placeholderHit": required("PLACEHOLDER_HIT").lower() == "true",
            "agentImage": required("AGENT_IMAGE"),
            "cpuCount": int(required("CPU_COUNT")),
        }
    except ValueError as exc:
        raise ValueError(f"invalid sample {instance}: {exc}") from exc


def render_summary(result):
    lines = [
        f"# Python cold start: {result['app']} (Python {result['pythonVersion']})",
        "",
        f"- Worker commit: `{result['workerCommit']}`",
        f"- Host commit: `{result['hostCommit']}`",
        f"- Build: {result['buildNumber']} (ID {result['buildId']})",
        f"- Confirmed placeholder hits: {result['placeholderHits']['confirmed']}"
        f"/{result['placeholderHits']['expected']}",
        "",
    ]
    for metric, title in (
        ("coldStartLatency", "First GET"),
        ("assignLatency", "Assignment"),
        ("totalLatency", "Assignment plus first GET"),
    ):
        lines.extend([f"## {title}", ""])
        lines.extend(
            f"- {name}: {result['percentiles'][metric][name]:.3f} ms"
            for name, _ in PERCENTILES
        )
        lines.append("")
    lines.extend(["## Agent images and CPU counts", ""])
    agents = sorted({(sample["agentImage"], sample["cpuCount"])
                     for sample in result["samples"]})
    lines.extend(f"- {image}: {cpu_count} CPUs" for image, cpu_count in agents)
    lines.extend(["", "## Samples", ""])
    lines.extend(
        f"- Instance {sample['instance']}: first GET {sample['coldStartLatency']:.3f} ms; "
        f"assignment {sample['assignLatency']:.3f} ms; total {sample['totalLatency']:.3f} ms "
        f"({sample['agentImage']}, {sample['cpuCount']} CPUs)."
        for sample in result["samples"]
    )
    return "\n".join(lines) + "\n"


def render_failure_summary(python_version, app, errors):
    lines = [
        f"# Python cold start: {app} (Python {python_version}) - FAILED",
        "",
        "No results were published for this group. Inspect the failed Measure",
        "jobs' Host logs in their cleanup step.",
        "",
        f"- Build: {os.environ.get('BUILD_BUILDNUMBER', '')} "
        f"(ID {os.environ.get('BUILD_BUILDID', '')})",
        "",
        "## Errors",
        "",
    ]
    lines.extend(f"- {error}" for error in errors)
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instances", required=True, help="comma-separated sample IDs")
    parser.add_argument("--python-version", required=True)
    parser.add_argument("--app", required=True)
    parser.add_argument("--host-commit-file", type=Path)
    parser.add_argument("--samples-dir", type=Path,
                        help="downloaded per-sample result artifacts; otherwise use COLDSTART_<id>_*")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--summary", required=True, type=Path)
    args = parser.parse_args(argv)

    try:
        instances = [int(value) for value in args.instances.split(",")]
        environ = os.environ
        if args.samples_dir is not None:
            environ = _environ_from_samples(
                args.samples_dir, args.python_version, args.app, instances)
        samples, errors = [], []
        for instance in instances:
            try:
                samples.append(_read_sample(instance, environ))
            except ValueError as exc:
                errors.append(str(exc))
        if errors:
            raise ValueError("; ".join(errors))
        host_commit = (
            args.host_commit_file.read_text(encoding="utf-8").strip()
            if args.host_commit_file else os.environ.get("COLDSTART_HOST_COMMIT", "")
        )
        if host_commit.startswith("$("):
            raise ValueError("Host commit output is missing")
        metadata = {
            "pythonVersion": args.python_version,
            "app": args.app,
            "workerCommit": os.environ.get("BUILD_SOURCEVERSION", ""),
            "hostCommit": host_commit,
            "buildId": os.environ.get("BUILD_BUILDID", ""),
            "buildNumber": os.environ.get("BUILD_BUILDNUMBER", ""),
        }
        result = aggregate(instances, samples, metadata)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.summary.parent.mkdir(parents=True, exist_ok=True)
        args.summary.write_text(render_summary(result), encoding="utf-8")
        # Publish the results JSON last and atomically, so a failure never
        # leaves a partial or stale file for the artifact upload.
        partial = args.output.with_name(args.output.name + ".partial")
        partial.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        os.replace(partial, args.output)
    except (OSError, ValueError) as exc:
        print(f"Cold-start result processing failed: {exc}", file=sys.stderr)
        for path in (args.output, args.output.with_name(args.output.name + ".partial")):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        # Still surface the failure in the run's Extensions tab; no results JSON
        # remains, so nothing downstream can aggregate a partial group.
        try:
            args.summary.parent.mkdir(parents=True, exist_ok=True)
            args.summary.write_text(
                render_failure_summary(args.python_version, args.app, str(exc).split("; ")),
                encoding="utf-8")
            _attach_summary(args)
        except OSError:
            pass
        return 1

    print(f"Results: {args.output}")
    _attach_summary(args)
    return 0


def _attach_summary(args):
    print(f"##vso[task.addattachment type=Distributedtask.Core.Summary;"
          f"name=Python cold start {args.python_version} {args.app};]{args.summary}")


if __name__ == "__main__":
    sys.exit(main())
