# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
"""Tests for the R2P2 bundled-dependency manifest generator."""

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "eng/pack/scripts/r2p2_dependency_manifest.py"
SPEC = importlib.util.spec_from_file_location("r2p2_dependency_manifest", SCRIPT)
manifest_script = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(manifest_script)


def install(deps, name, version, files, requires=()):
    """Write the minimal installed layout importlib.metadata reads."""
    dist_info = deps / f"{name.replace('-', '_')}-{version}.dist-info"
    dist_info.mkdir(parents=True)
    metadata = [f"Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    metadata += [f"Requires-Dist: {req}" for req in requires]
    (dist_info / "METADATA").write_text("\n".join(metadata) + "\n", encoding="utf-8")
    record = []
    for relative in files:
        path = deps / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
        record.append(f"{relative},,")
    record.append(f"{dist_info.name}/RECORD,,")
    (dist_info / "RECORD").write_text("\n".join(record) + "\n", encoding="utf-8")


class TestDependencyManifest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.deps = Path(self.tmp.name)

    def test_namespace_roots_requires_and_exclusions(self):
        install(self.deps, "azure-functions", "2.0.0", [
            "azure/functions/__init__.py", "azure/functions/decorators/core.py",
            "azure/functions/__pycache__/x.cpython-315.pyc", "../../bin/tool",
        ], requires=["werkzeug", "Not_Installed>=1", "pytest; extra == 'dev'"])
        install(self.deps, "Werkzeug", "3.1.3",
                ["werkzeug/__init__.py", "werkzeug/serving.py"],
                requires=["MarkupSafe>=2.1.1",
                          "azurefunctions-extensions-base; extra == 'ext'"])
        install(self.deps, "MarkupSafe", "3.0.2",
                ["markupsafe/__init__.py",
                 "markupsafe/_speedups.cpython-315-x86_64-linux-gnu.so"])
        install(self.deps, "azurefunctions-extensions-base", "1.1.0",
                ["azurefunctions/extensions/base/__init__.py"],
                requires=["azure-functions", "typing_extensions"])
        install(self.deps, "typing-extensions", "4.12.2", ["typing_extensions.py"])
        install(self.deps, "azure-functions-runtime", "1.2.1",
                ["azure_functions_runtime/__init__.py"],
                requires=["azure-functions"])

        manifest = manifest_script.build_manifest(self.deps)

        self.assertEqual(manifest["schema"], 1)
        by_name = {d["name"]: d for d in manifest["distributions"]}
        self.assertEqual(set(by_name), {
            "azure-functions", "werkzeug", "markupsafe",
            "azurefunctions-extensions-base"})
        self.assertEqual(by_name["azure-functions"], {
            "name": "azure-functions", "version": "2.0.0",
            "requires": ["werkzeug"], "roots": ["azure/functions"]})
        # Extra-gated requirements on bundled dists are kept (conservative).
        self.assertEqual(by_name["werkzeug"]["requires"],
                         ["azurefunctions-extensions-base", "markupsafe"])
        self.assertEqual(by_name["markupsafe"]["roots"], ["markupsafe"])
        self.assertEqual(by_name["azurefunctions-extensions-base"]["roots"],
                         ["azurefunctions/extensions/base"])
        self.assertEqual(by_name["azurefunctions-extensions-base"]["requires"],
                         ["azure-functions"])

    def test_top_level_module_root(self):
        install(self.deps, "single-module", "1.0", ["single_module.py"])
        manifest = manifest_script.build_manifest(self.deps)
        self.assertEqual(manifest["distributions"][0]["roots"], ["single_module.py"])

    def test_cli_writes_manifest_next_to_dependencies(self):
        install(self.deps, "werkzeug", "3.1.3", ["werkzeug/__init__.py"])
        self.assertEqual(manifest_script.main([str(self.deps)]), 0)
        written = json.loads(
            (self.deps / "worker_dependencies.json").read_text(encoding="utf-8"))
        self.assertEqual(written["distributions"][0]["name"], "werkzeug")


if __name__ == "__main__":
    unittest.main()
