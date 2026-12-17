# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
"""Validate cold-start job fan-out inputs."""

import importlib.util
import os
from pathlib import Path
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "eng" / "scripts" / "coldstart" / "validate_parameters.py"
SPEC = importlib.util.spec_from_file_location("coldstart_parameters", SCRIPT)
parameters = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(parameters)


class ColdstartParameterTests(unittest.TestCase):
    def test_accepts_defaults_and_opt_in_python_315(self):
        parameters.validate("3.12,3.13,3.14,3.15", "1, 2,20", "dev", ["true"])
        parameters.validate("3.12", "1", "refs/heads/dev", ["false", "true"])

    def test_rejects_bad_versions_or_instances(self):
        for versions, instances in (
            ("", "1"), ("3.9", "1"), ("3.12,3.12", "1"),
            ("3.12", ""), ("3.12", "0"), ("3.12", "01"),
            ("3.12", "1, 1"),
        ):
            with self.subTest(versions=versions, instances=instances):
                with self.assertRaises(ValueError):
                    parameters.validate(versions, instances, "dev", ["true"])

    def test_rejects_invalid_ref_and_no_apps(self):
        for ref, flags in (("-option", ["true"]), ("../dev", ["true"]),
                           ("dev", ["false", "false"])):
            with self.subTest(ref=ref, flags=flags):
                with self.assertRaises(ValueError):
                    parameters.validate("3.12", "1", ref, flags)

    def test_main_accepts_streaming_only(self):
        env = {"COLDSTART_PYTHON_VERSIONS": "3.12", "COLDSTART_RUN_INSTANCES": "1",
               "COLDSTART_HOST_REF": "dev", "COLDSTART_INCLUDE_HELLOHTTP": "False",
               "COLDSTART_INCLUDE_HELLOHTTPSTREAM": "True"}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(parameters.main(), 0)


if __name__ == "__main__":
    unittest.main()
