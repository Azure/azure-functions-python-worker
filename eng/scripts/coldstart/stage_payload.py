# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
"""Stage a Linux worker and its vendored benchmark apps as one tarball."""

import argparse
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile


APPS = ("HelloHttp", "HelloHttpV1", "HelloHttpStream")
PINNED_REQUIREMENT = re.compile(r"^[A-Za-z0-9_.-]+==[A-Za-z0-9_.!+-]+(?:\s*;.*)?$")


def _validate_requirements(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    requirements = [line.strip() for line in lines
                    if line.strip() and not line.lstrip().startswith("#")]
    if not requirements or any(not PINNED_REQUIREMENT.fullmatch(line)
                               for line in requirements):
        raise ValueError(f"all app requirements must be pinned: {path}")


def _install_app_dependencies(app):
    site = app / ".python_packages" / "lib" / "site-packages"
    site.mkdir(parents=True)
    subprocess.run(
        [sys.executable, "-m", "pip", "install", "--no-compile",
         "--target", str(site), "-r", str(app / "requirements.txt")],
        check=True,
    )
    subprocess.run(
        [sys.executable, "-I", "-S", "-c",
         "import sys; from pathlib import Path; "
         "site = Path(sys.argv[1]).resolve(); sys.path.insert(0, str(site)); "
         "import azure.functions; sdk = Path(azure.functions.__file__).resolve(); "
         "assert sdk.is_relative_to(site), f'App SDK resolved outside payload: {sdk}'; "
         "print('App SDK:', sdk)", str(site)],
        check=True,
    )


def stage_payload(worker_stage, config, apps_root, version, apps, worker_commit, output):
    worker_stage, config, apps_root, output = map(
        Path, (worker_stage, config, apps_root, output))
    if not re.fullmatch(r"3\.\d+", version):
        raise ValueError("Python version must be a major.minor value")
    if not apps or len(set(apps)) != len(apps) or any(app not in APPS for app in apps):
        raise ValueError("select at least one distinct supported benchmark app")
    if not worker_commit.strip():
        raise ValueError("worker commit is required")
    if not (worker_stage / "worker.py").is_file():
        raise ValueError(f"worker staging directory has no worker.py: {worker_stage}")
    worker_config = json.loads(config.read_text(encoding="utf-8"))
    if version not in worker_config["description"]["supportedRuntimeVersions"]:
        raise ValueError(f"worker.config.json does not support Python {version}")

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="coldstart-payload-") as tmp:
        root = Path(tmp)
        worker_root = root / "worker"
        worker_target = worker_root / version / "LINUX" / "X64"
        worker_target.parent.mkdir(parents=True)
        shutil.copytree(worker_stage, worker_target, symlinks=True)
        shutil.copy2(config, worker_root / "worker.config.json")

        for name in apps:
            source = apps_root / name
            _validate_requirements(source / "requirements.txt")
            app = root / "apps" / name
            shutil.copytree(
                source, app,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".python_packages"),
            )
            _install_app_dependencies(app)

        (root / "worker-manifest.json").write_text(
            json.dumps({
                "pythonVersion": version,
                "pythonFullVersion": platform.python_version(),
                "workerCommit": worker_commit,
                "apps": apps,
            }, indent=2) + "\n",
            encoding="utf-8",
        )
        with tarfile.open(output, "w:gz") as archive:
            archive.add(root, arcname=".")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker-stage", required=True, type=Path)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--apps-root", required=True, type=Path)
    parser.add_argument("--python-version", required=True)
    parser.add_argument("--apps", help="comma-separated app names; otherwise use COLDSTART_INCLUDE_*")
    parser.add_argument("--worker-commit", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    selected_version = f"{sys.version_info.major}.{sys.version_info.minor}"
    if selected_version != args.python_version:
        parser.error(f"selected interpreter is {selected_version}, not {args.python_version}")
    try:
        apps = (args.apps.split(",") if args.apps is not None else [
            app for app in APPS
            if os.environ.get(f"COLDSTART_INCLUDE_{app.upper()}", "").lower() == "true"
        ])
        stage_payload(
            args.worker_stage, args.config, args.apps_root, args.python_version,
            apps, args.worker_commit, args.output,
        )
    except (OSError, ValueError, KeyError, json.JSONDecodeError,
            subprocess.CalledProcessError) as exc:
        print(f"Cold-start payload staging failed: {exc}", file=sys.stderr)
        return 1
    print(f"Published worker/app archive: {args.output}")
    print(f"##vso[task.setvariable variable=pythonFullVersion;isOutput=true]{platform.python_version()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
