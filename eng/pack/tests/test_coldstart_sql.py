# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
"""Test optional cold-start SQL persistence without a database."""

import importlib.util
from pathlib import Path
import subprocess
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "eng" / "scripts" / "coldstart" / "persist_sql.py"
SPEC = importlib.util.spec_from_file_location("coldstart_persist_sql", SCRIPT)
sql = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sql)


class ColdstartSqlTests(unittest.TestCase):
    def test_missing_or_unexpanded_connection_never_runs_writer(self):
        for value in ("", "  ", "$(ColdStartResultsSqlConnectionString)"):
            with self.subTest(value=value), mock.patch.object(sql.subprocess, "run") as run:
                self.assertEqual(sql.persist("writer", "result.json", "test",
                                             {sql.CONNECTION_SETTING: value}), 0)
                run.assert_not_called()

    def test_uses_setting_name_not_connection_string_on_command_line(self):
        secret = "test-connection-value"
        result = subprocess.CompletedProcess([], 0, sql.SUCCESS_MARKER, "")
        with mock.patch.object(sql.subprocess, "run", return_value=result) as run:
            self.assertEqual(sql.persist("writer", "result.json", "test",
                                         {sql.CONNECTION_SETTING: secret}), 0)
        args, kwargs = run.call_args
        self.assertNotIn(secret, args[0])
        self.assertIn(sql.CONNECTION_SETTING, args[0])
        self.assertEqual(kwargs["env"][sql.CONNECTION_SETTING], secret)

    def test_writer_failure_is_visible_even_when_it_exits_zero(self):
        for result in (
            subprocess.CompletedProcess([], 0, "Unexpected Error", ""),
            subprocess.CompletedProcess([], 1, sql.SUCCESS_MARKER, ""),
        ):
            with self.subTest(result=result), mock.patch.object(
                sql.subprocess, "run", return_value=result
            ):
                self.assertEqual(sql.persist(
                    "writer", "result.json", "test",
                    {sql.CONNECTION_SETTING: "test-connection"},
                ), 1)

    def test_writer_timeout_is_a_failure(self):
        with mock.patch.object(
            sql.subprocess, "run", side_effect=subprocess.TimeoutExpired("writer", 90)
        ):
            self.assertEqual(sql.persist(
                "writer", "result.json", "test",
                {sql.CONNECTION_SETTING: "test-connection"},
            ), 1)


if __name__ == "__main__":
    unittest.main()
