# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
"""Check the cold-start worker and app archive contract."""

import importlib.util
import json
import os
from pathlib import Path
import platform
import stat
import tarfile
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "eng" / "scripts" / "coldstart" / "stage_payload.py"
SPEC = importlib.util.spec_from_file_location("coldstart_stage_payload", SCRIPT)
stage = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(stage)
VERIFY_SPEC = importlib.util.spec_from_file_location(
    "coldstart_verify_payload", SCRIPT.with_name("verify_payload.py"))
verify = importlib.util.module_from_spec(VERIFY_SPEC)
VERIFY_SPEC.loader.exec_module(verify)


class ColdstartStagingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.worker = self.root / "staged-worker"
        self.worker.mkdir()
        (self.worker / "worker.py").write_text("worker", encoding="utf-8")
        self.executable = self.worker / "r2p2"
        self.executable.write_text("binary", encoding="utf-8")
        self.executable.chmod(0o755)
        self.config = self.root / "worker.config.json"
        self.config.write_text(json.dumps({
            "description": {"supportedRuntimeVersions": ["3.15"]},
        }), encoding="utf-8")
        self.apps = self.root / "apps"
        app = self.apps / "HelloHttp"
        app.mkdir(parents=True)
        (app / "requirements.txt").write_text("azure-functions==2.4.0\n", encoding="utf-8")
        (app / "function_app.py").write_text("app", encoding="utf-8")
        self.output = self.root / "payload.tar.gz"

    def run_staging(self, **overrides):
        options = {
            "worker_stage": self.worker,
            "config": self.config,
            "apps_root": self.apps,
            "version": "3.15",
            "apps": ["HelloHttp"],
            "worker_commit": "test-commit",
            "output": self.output,
        }
        options.update(overrides)
        with mock.patch.object(stage, "_install_app_dependencies") as install:
            stage.stage_payload(**options)
        return install

    def test_archive_has_nuspec_worker_layout_and_preserves_mode(self):
        install = self.run_staging()
        install.assert_called_once()
        with tarfile.open(self.output) as archive:
            names = archive.getnames()
            self.assertIn("./worker/worker.config.json", names)
            self.assertIn("./worker/3.15/LINUX/X64/worker.py", names)
            self.assertIn("./apps/HelloHttp/function_app.py", names)
            member = archive.getmember("./worker/3.15/LINUX/X64/r2p2")
            self.assertEqual(member.mode & 0o777, stat.S_IMODE(self.executable.stat().st_mode))
            if os.name != "nt":
                self.assertTrue(member.mode & 0o111)
            manifest = json.load(archive.extractfile("./worker-manifest.json"))
            if os.name != "nt":
                extracted = self.root / "extracted"
                archive.extractall(extracted, filter="data")
                self.assertTrue(os.access(extracted / "worker/3.15/LINUX/X64/r2p2", os.X_OK))
        self.assertEqual(manifest["workerCommit"], "test-commit")
        self.assertEqual(manifest["pythonVersion"], "3.15")
        self.assertEqual(manifest["pythonFullVersion"], platform.python_version())
        self.assertEqual(manifest["apps"], ["HelloHttp"])

    def test_download_rejects_a_different_interpreter_patch(self):
        version = ".".join(platform.python_version_tuple()[:2])
        (self.root / "worker-manifest.json").write_text(json.dumps({
            "pythonVersion": version,
            "pythonFullVersion": f"{version}.999",
            "workerCommit": "test-commit",
            "apps": ["HelloHttp"],
        }), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "provenance"):
            verify.main(self.root, version, "HelloHttp", "test-commit")

    def test_rejects_unpinned_app_dependency(self):
        (self.apps / "HelloHttp" / "requirements.txt").write_text(
            "azure-functions>=2\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "pinned"):
            self.run_staging()

    def test_rejects_missing_or_unsupported_worker(self):
        (self.worker / "worker.py").unlink()
        with self.assertRaisesRegex(ValueError, "worker.py"):
            self.run_staging()
        (self.worker / "worker.py").touch()
        with self.assertRaisesRegex(ValueError, "does not support"):
            self.run_staging(version="3.14")

    def test_rejects_empty_duplicate_and_unknown_apps(self):
        for apps in ([], ["HelloHttp", "HelloHttp"], ["../other"]):
            with self.subTest(apps=apps), self.assertRaises(ValueError):
                self.run_staging(apps=apps)


if __name__ == "__main__":
    unittest.main()
