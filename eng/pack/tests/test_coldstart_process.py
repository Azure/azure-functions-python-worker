# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
"""Contract tests for cold-start percentile calculation and aggregation."""

import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "eng" / "scripts" / "coldstart" / "process_coldstart.py"
spec = importlib.util.spec_from_file_location("process_coldstart", SCRIPT)
process = importlib.util.module_from_spec(spec)
spec.loader.exec_module(process)

METRICS = ("coldStartLatency", "assignLatency", "totalLatency")
METADATA = {
    "pythonVersion": "3.12",
    "app": "HelloHttp",
    "workerCommit": "worker-commit",
    "hostCommit": "host-commit",
    "buildId": "123",
    "buildNumber": "20261203.1",
}
VALIDATION_ERRORS = (ValueError, TypeError, KeyError)
MISSING = object()


def sample(instance, cold=2.0, assign=3.0, image="ubuntu-24.04", cpus=4):
    return {
        "instance": instance,
        "coldStartLatency": cold,
        "assignLatency": assign,
        "totalLatency": cold + assign,
        "placeholderHit": True,
        "agentImage": image,
        "cpuCount": cpus,
    }


class TestPercentile(unittest.TestCase):
    def test_one_value_for_each_requested_fraction(self):
        for q in (0.01, 0.50, 0.75, 0.99, 1.0):
            with self.subTest(q=q):
                self.assertEqual(process.percentile([7.25], q), 7.25)

    def test_nearest_rank_with_twenty_out_of_order_values(self):
        values = list(range(20, 0, -1))
        for q, expected in (
            (0.001, 1),
            (0.05, 1),
            (0.050001, 2),
            (0.50, 10),
            (0.75, 15),
            (0.99, 20),
            (1, 20),
        ):
            with self.subTest(q=q):
                self.assertEqual(process.percentile(values, q), expected)

    def test_repeated_values_are_counted(self):
        values = [10, 100, 10, 10, 10]
        for q, expected in ((0.50, 10), (0.75, 10), (0.99, 100)):
            with self.subTest(q=q):
                self.assertEqual(process.percentile(values, q), expected)

    def test_p99_is_not_always_the_maximum(self):
        self.assertEqual(process.percentile(list(range(100, 0, -1)), 0.99), 99)

    def test_empty_values_and_invalid_fractions_are_rejected(self):
        with self.assertRaises(VALIDATION_ERRORS):
            process.percentile([], 0.5)

        for q in (0, -0.01, 1.01, float("nan"), float("inf"),
                  float("-inf"), None, "not a fraction"):
            with self.subTest(q=q):
                with self.assertRaises(VALIDATION_ERRORS):
                    process.percentile([1], q)


class TestAggregate(unittest.TestCase):
    def assert_rejected(self, expected_instances, samples):
        with self.assertRaises(VALIDATION_ERRORS):
            process.aggregate(expected_instances, samples, METADATA.copy())

    def assert_result(self, result, expected_samples, expected_percentiles):
        actual_samples = result["samples"]
        self.assertEqual(len(actual_samples), len(expected_samples))
        self.assertCountEqual(
            [item["instance"] for item in actual_samples],
            [item["instance"] for item in expected_samples],
        )
        by_instance = {item["instance"]: item for item in actual_samples}
        for expected in expected_samples:
            with self.subTest(instance=expected["instance"]):
                actual = by_instance[expected["instance"]]
                for key, value in expected.items():
                    self.assertEqual(actual[key], value)

        for metric, ranks in expected_percentiles.items():
            for rank, value in ranks.items():
                with self.subTest(metric=metric, rank=rank):
                    self.assertEqual(result["percentiles"][metric][rank], value)
        self.assertEqual(result["placeholderHits"]["expected"], len(expected_samples))
        self.assertEqual(result["placeholderHits"]["confirmed"], len(expected_samples))

    def test_one_sample_preserves_distinct_metrics(self):
        samples = [sample(7, cold=0.125, assign=0.25)]
        result = process.aggregate([7], samples, METADATA.copy())
        self.assert_result(
            result,
            samples,
            {
                "coldStartLatency": {"P50": 0.125, "P75": 0.125, "P99": 0.125},
                "assignLatency": {"P50": 0.25, "P75": 0.25, "P99": 0.25},
                "totalLatency": {"P50": 0.375, "P75": 0.375, "P99": 0.375},
            },
        )

    def test_zero_latencies_are_valid(self):
        samples = [sample(1, cold=0, assign=0)]
        result = process.aggregate([1], samples, METADATA.copy())
        self.assert_result(
            result,
            samples,
            {metric: {"P50": 0, "P75": 0, "P99": 0} for metric in METRICS},
        )

    def test_twenty_shuffled_samples_and_independent_metric_ranks(self):
        instances = list(range(1, 21))
        sample_order = instances[::2] + instances[1::2]
        samples = [
            sample(
                i,
                cold=i,
                assign=(21 - i) * 10,
                image="image-a" if i % 2 else "image-b",
                cpus=2 if i % 2 else 8,
            )
            for i in sample_order
        ]
        original_samples = [item.copy() for item in samples]
        result = process.aggregate(
            instances[10:] + instances[:10], samples, METADATA.copy()
        )
        self.assert_result(
            result,
            original_samples,
            {
                "coldStartLatency": {"P50": 10, "P75": 15, "P99": 20},
                "assignLatency": {"P50": 100, "P75": 150, "P99": 200},
                "totalLatency": {"P50": 111, "P75": 156, "P99": 201},
            },
        )

    def test_repeated_measurements_retain_their_multiplicity(self):
        samples = [sample(i, cold=10, assign=5) for i in range(1, 5)]
        samples.append(sample(5, cold=100, assign=1))
        result = process.aggregate([1, 2, 3, 4, 5], samples, METADATA.copy())
        self.assert_result(
            result,
            samples,
            {
                "coldStartLatency": {"P50": 10, "P75": 10, "P99": 100},
                "assignLatency": {"P50": 5, "P75": 5, "P99": 5},
                "totalLatency": {"P50": 15, "P75": 15, "P99": 101},
            },
        )

    def test_p99_for_one_hundred_samples_uses_rank_99(self):
        samples = [sample(i, cold=i, assign=1) for i in range(100, 0, -1)]
        result = process.aggregate(list(range(1, 101)), samples, METADATA.copy())
        self.assert_result(
            result,
            samples,
            {
                "coldStartLatency": {"P50": 50, "P75": 75, "P99": 99},
                "assignLatency": {"P50": 1, "P75": 1, "P99": 1},
                "totalLatency": {"P50": 51, "P75": 76, "P99": 100},
            },
        )

    def test_decimal_sum_is_not_rejected_for_binary_rounding(self):
        samples = [sample(1, cold=0.1, assign=0.2)]
        samples[0]["totalLatency"] = 0.3
        result = process.aggregate([1], samples, METADATA.copy())
        self.assert_result(
            result,
            samples,
            {
                "coldStartLatency": {"P50": 0.1, "P75": 0.1, "P99": 0.1},
                "assignLatency": {"P50": 0.2, "P75": 0.2, "P99": 0.2},
                "totalLatency": {"P50": 0.3, "P75": 0.3, "P99": 0.3},
            },
        )

    def test_empty_missing_duplicate_and_unexpected_instances_are_rejected(self):
        cases = (
            ("empty group", [], []),
            ("no samples", [1], []),
            ("missing sample", [1, 2], [sample(1)]),
            ("wrong sample", [1, 2], [sample(1), sample(3)]),
            ("extra sample", [1], [sample(1), sample(2)]),
            ("duplicate sample", [1, 2], [sample(1), sample(2), sample(2)]),
            ("duplicate expectation", [1, 1], [sample(1)]),
        )
        for label, expected_instances, samples in cases:
            with self.subTest(case=label):
                self.assert_rejected(expected_instances, samples)

        without_instance = sample(1)
        del without_instance["instance"]
        with self.subTest(case="missing instance field"):
            self.assert_rejected([1], [without_instance])

    def test_missing_and_nonnumeric_timings_are_rejected_not_coerced_to_zero(self):
        for metric in METRICS:
            for value in (MISSING, None, "", "not a number", False):
                with self.subTest(metric=metric, value=repr(value)):
                    item = sample(1, cold=0, assign=0)
                    if value is MISSING:
                        del item[metric]
                    else:
                        item[metric] = value
                    self.assert_rejected([1], [item])

    def test_boolean_true_is_not_a_timing_even_when_the_sum_matches(self):
        for metric in METRICS:
            with self.subTest(metric=metric):
                item = sample(1, cold=0, assign=0)
                item[metric] = True
                if metric == "totalLatency":
                    item["coldStartLatency"] = 1
                else:
                    item["totalLatency"] = 1
                self.assert_rejected([1], [item])

    def test_nonfinite_timings_are_rejected(self):
        for metric in METRICS:
            for value in (float("nan"), float("inf"), float("-inf")):
                with self.subTest(metric=metric, value=value):
                    item = sample(1, cold=0, assign=0)
                    item[metric] = value
                    if metric != "totalLatency":
                        item["totalLatency"] = value
                    elif value == float("inf"):
                        # The finite operands overflow to infinity when added.
                        item["coldStartLatency"] = 1e308
                        item["assignLatency"] = 1e308
                    self.assert_rejected([1], [item])

    def test_negative_timings_are_rejected_even_if_components_sum(self):
        cases = (
            sample(1, cold=-1, assign=2),
            sample(1, cold=2, assign=-1),
            {**sample(1, cold=0, assign=0), "totalLatency": -1},
        )
        for item, metric in zip(cases, METRICS):
            with self.subTest(metric=metric):
                self.assert_rejected([1], [item])

    def test_inconsistent_totals_are_rejected(self):
        for total in (0, 5, 7):
            with self.subTest(total=total):
                item = sample(1, cold=4, assign=2)
                item["totalLatency"] = total
                self.assert_rejected([1], [item])

    def test_missing_agent_image_or_cpu_is_rejected(self):
        cases = (
            ("agentImage", MISSING),
            ("agentImage", None),
            ("agentImage", ""),
            ("agentImage", "   "),
            ("cpuCount", MISSING),
            ("cpuCount", None),
            ("cpuCount", ""),
            ("cpuCount", 0),
        )
        for key, value in cases:
            with self.subTest(field=key, value=repr(value)):
                item = sample(1)
                if value is MISSING:
                    del item[key]
                else:
                    item[key] = value
                self.assert_rejected([1], [item])

    def test_a_nonconfirmed_hit_rejects_the_whole_group(self):
        for value in (MISSING, False, None, "", "false", "unknown", 0):
            with self.subTest(value=repr(value)):
                samples = [sample(1), sample(2), sample(3)]
                if value is MISSING:
                    del samples[1]["placeholderHit"]
                else:
                    samples[1]["placeholderHit"] = value
                self.assert_rejected([1, 2, 3], samples)


class TestPipelineSample(unittest.TestCase):
    def test_cli_publishes_artifact_only_for_complete_group(self):
        env = {
            "COLDSTART_1_JOB_STATUS": "Succeeded", "COLDSTART_1_COLD": "2",
            "COLDSTART_1_ASSIGN": "3", "COLDSTART_1_TOTAL": "5",
            "COLDSTART_1_PLACEHOLDER_HIT": "true", "COLDSTART_1_AGENT_IMAGE": "linux",
            "COLDSTART_1_CPU_COUNT": "4", "COLDSTART_HOST_COMMIT": "host-commit",
            "BUILD_SOURCEVERSION": "worker-commit", "BUILD_BUILDID": "123",
            "BUILD_BUILDNUMBER": "20261211.1",
        }
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, env):
            output, summary = (Path(directory) / name for name in ("result.json", "summary.md"))
            args = [
                "--python-version", "3.12", "--app", "HelloHttp",
                "--output", str(output), "--summary", str(summary),
            ]
            with patch("sys.stdout", new_callable=io.StringIO) as stdout:
                self.assertEqual(process.main([*args, "--instances", "1,2,3"]), 1)
            self.assertFalse(output.exists())
            text = summary.read_text(encoding="utf-8")
            self.assertIn("HelloHttp (Python 3.12) - FAILED", text)
            self.assertIn("- invalid sample 2: sample 2 is missing JOB_STATUS", text)
            self.assertIn("- invalid sample 3: sample 3 is missing JOB_STATUS", text)
            self.assertIn("task.addattachment type=Distributedtask.Core.Summary", stdout.getvalue())
            self.assertEqual(process.main([*args, "--instances", "1"]), 0)
            result = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(result["hostCommit"], "host-commit")
            self.assertEqual(result["percentiles"]["totalLatency"]["P99"], 5)
            text = summary.read_text(encoding="utf-8")
            for value in ("## First GET", "## Assignment", "## Assignment plus first GET",
                          "Instance 1: first GET 2.000 ms"):
                self.assertIn(value, text)
            # A later failure must not leave the earlier results JSON behind.
            with patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(process.main([*args, "--instances", "1,2"]), 1)
            self.assertFalse(output.exists())
            self.assertEqual(list(Path(directory).glob("*.partial")), [])

    def test_cli_reads_published_sample_artifacts(self):
        values = {"coldStartLatency": "2.5", "assignLatency": "1.5", "totalLatency": "4.0",
                  "placeholderHit": "true", "agentImage": "linux", "cpuCount": "4",
                  "sampleMetadata": "{}"}
        env = {"COLDSTART_HOST_COMMIT": "host-commit", "BUILD_SOURCEVERSION": "worker",
               "BUILD_BUILDID": "1", "BUILD_BUILDNUMBER": "20261217.1"}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, env):
            root = Path(directory)
            samples = root / "samples"
            for instance, text in ((1, json.dumps(values)), (3, "{not json")):
                folder = samples / process.sample_artifact_name("3.15", "HelloHttpStream", instance)
                folder.mkdir(parents=True)
                (folder / "sample.json").write_text(text, encoding="utf-8")
            output, summary = root / "result.json", root / "summary.md"
            args = ["--python-version", "3.15", "--app", "HelloHttpStream",
                    "--samples-dir", str(samples), "--output", str(output), "--summary", str(summary)]
            with patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(process.main([*args, "--instances", "1,2,3"]), 1)
                text = summary.read_text(encoding="utf-8")
                self.assertIn("invalid sample 2", text)
                self.assertIn("invalid sample 3", text)
                self.assertNotIn("invalid sample 1", text)
                self.assertEqual(process.main([*args, "--instances", "1"]), 0)
            result = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(result["percentiles"]["totalLatency"]["P50"], 4.0)

    def test_requires_a_successful_job_even_if_it_emitted_metrics(self):
        prefix = "COLDSTART_1_"
        environ = {
            prefix + "JOB_STATUS": "Failed",
            prefix + "COLD": "1",
            prefix + "ASSIGN": "2",
            prefix + "TOTAL": "3",
            prefix + "PLACEHOLDER_HIT": "true",
            prefix + "AGENT_IMAGE": "benchmark-image",
            prefix + "CPU_COUNT": "4",
        }
        with self.assertRaisesRegex(ValueError, "did not succeed"):
            process._read_sample(1, environ)
        environ[prefix + "JOB_STATUS"] = "Succeeded"
        self.assertEqual(process._read_sample(1, environ)["totalLatency"], 3)

    def test_missing_pipeline_output_is_not_coerced_to_zero(self):
        with self.assertRaisesRegex(ValueError, "missing"):
            process._read_sample(1, {"COLDSTART_1_JOB_STATUS": "$(missing)"})


if __name__ == "__main__":
    unittest.main()
