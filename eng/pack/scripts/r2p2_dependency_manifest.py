# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
"""Record the third-party distributions bundled in an R2P2 worker payload.

The R2P2 artifact copy step drops ``*.dist-info``, so the worker cannot read
package metadata at runtime. This script runs against the pip ``--target``
tree before that copy and writes ``worker_dependencies.json`` with, for each
bundled distribution: normalized name, version, bundled requirements, and the
module roots (relative paths) it owns. The bridge uses it to keep worker-loaded
distributions the customer does not override when an app is specialized.
"""

import argparse
import json
import re
import sys
from importlib import metadata
from pathlib import Path, PurePosixPath


MANIFEST_NAME = "worker_dependencies.json"
SCHEMA_VERSION = 1

# Worker-owned packages: protected from eviction, never compared.
WORKER_OWNED = frozenset({"azure-functions-runtime", "azure-functions-runtime-v1"})

# Roots removed by the R2P2 artifact copy step (eng/pack/templates/
# r2p2_env_gen.yml). Distributions whose roots are all excluded are not shipped.
EXCLUDED_ROOTS = frozenset({
    "grpc", "grpc_tools", "uvloop", "setuptools", "pkg_resources",
    "_distutils_hack", "pip", "six.py", "typing_extensions.py",
    "azure_functions_worker", "proxy_worker",
})

_MODULE_SUFFIXES = (".py", ".so", ".pyd")
_NAME_RE = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def normalize_name(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirement_name(requirement):
    # Markers (including extras) are kept: requires only feeds eviction and is
    # limited to bundled distributions, so over-including is the safe side.
    name = requirement.partition(";")[0]
    match = _NAME_RE.match(name)
    return normalize_name(match.group(1)) if match else None


def module_roots(deps, files):
    """Return the shallowest regular-package dirs or top-level modules."""
    roots = set()
    for file in files:
        parts = PurePosixPath(str(file).replace("\\", "/")).parts
        if (not parts or parts[0] == ".." or "__pycache__" in parts
                or parts[0].endswith((".dist-info", ".egg-info"))):
            continue
        root = None
        for depth in range(1, len(parts)):
            if (deps.joinpath(*parts[:depth]) / "__init__.py").is_file():
                root = "/".join(parts[:depth])
                break
        if root is None and len(parts) == 1 and parts[0].endswith(_MODULE_SUFFIXES):
            root = parts[0]
        if root is not None:
            roots.add(root)
    return sorted(roots)


def build_manifest(deps):
    deps = Path(deps)
    found = {}
    for dist in metadata.distributions(path=[str(deps)]):
        name = normalize_name(dist.metadata["Name"])
        if name in WORKER_OWNED:
            continue
        roots = [root for root in module_roots(deps, dist.files or [])
                 if root.split("/")[0] not in EXCLUDED_ROOTS]
        if not roots:
            continue
        requires = {_requirement_name(req) for req in dist.requires or []}
        found[name] = {"name": name, "version": dist.version,
                       "requires": requires, "roots": roots}
    for entry in found.values():
        entry["requires"] = sorted(r for r in entry["requires"] if r in found)
    return {"schema": SCHEMA_VERSION,
            "distributions": [found[name] for name in sorted(found)]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("deps", type=Path, help="pip --target directory")
    parser.add_argument("--output", type=Path,
                        help=f"defaults to <deps>/{MANIFEST_NAME}")
    args = parser.parse_args(argv)
    manifest = build_manifest(args.deps)
    output = args.output or args.deps / MANIFEST_NAME
    output.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {output}: " + ", ".join(
        f"{d['name']}=={d['version']}" for d in manifest["distributions"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
