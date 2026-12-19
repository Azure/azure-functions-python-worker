#!/bin/bash
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
#
# Build the R2P2 release artifact tree for packaging (Linux and macOS).
#
# Unlike the Python workers (which are pure pip installs), the R2P2 is a
# compiled binary that embeds CPython via PyO3. This script:
#   1. compiles the release binary against the target interpreter,
#   2. installs the v2 + v1 runtimes + azure-functions into $DEPS,
#   3. overlays native_invocation.py / executor.py (the native + logging path),
#   4. stages the binary and the bridge.
#
# The resulting $BUILD_SOURCESDIRECTORY/deps tree mirrors the runtime worker
# directory produced by docker/Dockerfile and is copied into the NuGet under
# tools/<version>/LINUX/<architecture>.
#
# Arg 1: python version (e.g. 3.15). The Rust binary is linked to exactly one
# CPython ABI, so this must match the interpreter the worker will run against.
# Arg 2: target architecture (x64 or arm64).
set -euo pipefail

PYTHON_VERSION="${1:?usage: r2p2_deps.sh <python-version> [x64|arm64]}"
ARCHITECTURE="${2:-x64}"
DEPS="$BUILD_SOURCESDIRECTORY/deps"
WORKER="$BUILD_SOURCESDIRECTORY/workers/r2p2"
HOST_OS="$(uname -s)"

if [[ "$ARCHITECTURE" != "x64" && "$ARCHITECTURE" != "arm64" ]]; then
   echo "Unsupported architecture: $ARCHITECTURE" >&2
   exit 1
fi

# Fail closed before installing dependencies or extracting executable source.
if [[ "$HOST_OS" == "Linux" && "$ARCHITECTURE" == "arm64" ]]; then
   bash "$BUILD_SOURCESDIRECTORY/eng/pack/scripts/verify_cpython_source.sh" \
      "${CPYTHON_ARM64_ARCHIVE:-}" "${CPYTHON_ARM64_SHA256:-}"
fi

python -m venv .env
source .env/bin/activate
python -m pip install --upgrade pip
python -m pip install "setuptools>=62,<82.0"

# --- Rust toolchain -------------------------------------------------------
if ! command -v cargo >/dev/null 2>&1; then
    curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \
        | sh -s -- -y --profile minimal --default-toolchain stable
fi
export PATH="$HOME/.cargo/bin:$PATH"
rustc --version
cargo --version

# --- Compile the release binary against the target interpreter ------------
CARGO_ARGS=(build --release --locked)
BINARY_PATH="$WORKER/target/release/r2p2"
if [[ "$HOST_OS" == "Linux" && "$ARCHITECTURE" == "arm64" ]]; then
   RUST_TARGET="aarch64-unknown-linux-gnu"
   rustup target add "$RUST_TARGET"
   sudo apt-get update
   sudo apt-get -o DPkg::Lock::Timeout=300 install -y \
      gcc-aarch64-linux-gnu g++-aarch64-linux-gnu make pkg-config

   if [[ "$PYTHON_VERSION" =~ ^([0-9]+\.[0-9]+)$ ]]; then
      REQUESTED_MAJOR_MINOR="${BASH_REMATCH[1]}"
      SELECTED_PYTHON_VERSIONS="$(python -c 'import sys; v = sys.version_info; suffix = "" if v.releaselevel == "final" else {"alpha": "a", "beta": "b", "candidate": "rc"}[v.releaselevel] + str(v.serial); print(f"{v.major}.{v.minor}.{v.micro}|{v.major}.{v.minor}.{v.micro}{suffix}")')"
      IFS='|' read -r PYTHON_BASE_VERSION PYTHON_ARTIFACT_VERSION <<< "$SELECTED_PYTHON_VERSIONS"
      if [[ "${PYTHON_BASE_VERSION%.*}" != "$REQUESTED_MAJOR_MINOR" ]]; then
         echo "Python $PYTHON_VERSION was requested, but the selected interpreter is $PYTHON_BASE_VERSION." >&2
         exit 1
      fi
   elif [[ "$PYTHON_VERSION" =~ ^([0-9]+\.[0-9]+\.[0-9]+)-(a|b|rc)\.?([0-9]+)$ ]]; then
      PYTHON_BASE_VERSION="${BASH_REMATCH[1]}"
      PYTHON_ARTIFACT_VERSION="${BASH_REMATCH[1]}${BASH_REMATCH[2]}${BASH_REMATCH[3]}"
   elif [[ "$PYTHON_VERSION" =~ ^([0-9]+\.[0-9]+\.[0-9]+)$ ]]; then
      PYTHON_BASE_VERSION="${BASH_REMATCH[1]}"
      PYTHON_ARTIFACT_VERSION="${BASH_REMATCH[1]}"
   else
      echo "Unsupported Python version format: $PYTHON_VERSION" >&2
      exit 1
   fi
   if [[ "$PYTHON_BASE_VERSION" =~ ^([0-9]+)\.([0-9]+)\. ]]; then
      PYTHON_MAJOR_MINOR="${BASH_REMATCH[1]}.${BASH_REMATCH[2]}"
   else
      echo "Unable to determine Python major/minor from $PYTHON_VERSION" >&2
      exit 1
   fi

   SELECTED_PYTHON_VERSION="$(python -c 'import platform; print(platform.python_version())')"
   if [[ "$SELECTED_PYTHON_VERSION" != "$PYTHON_ARTIFACT_VERSION" ]]; then
      echo "Expected build-time Python $PYTHON_ARTIFACT_VERSION; selected interpreter is $SELECTED_PYTHON_VERSION." >&2
      exit 1
   fi

   PYTHON_CROSS_ROOT="$AGENT_TEMPDIRECTORY/cpython-$PYTHON_ARTIFACT_VERSION-arm64"
   PYTHON_SOURCE="$PYTHON_CROSS_ROOT/source"
   PYTHON_BUILD="$PYTHON_CROSS_ROOT/build"
   PYTHON_SDK="$PYTHON_CROSS_ROOT/sdk"
   mkdir -p "$PYTHON_SOURCE" "$PYTHON_BUILD" "$PYTHON_SDK/include/python$PYTHON_MAJOR_MINOR" "$PYTHON_SDK/lib"
   tar -xzf "$CPYTHON_ARM64_ARCHIVE" -C "$PYTHON_SOURCE" --strip-components=1
   SOURCE_PYTHON_VERSION="$(sed -n 's/^#define PY_VERSION[[:space:]][[:space:]]*"\([^"]*\)"/\1/p' "$PYTHON_SOURCE/Include/patchlevel.h")"
   if [[ "$SOURCE_PYTHON_VERSION" != "$PYTHON_ARTIFACT_VERSION" ]]; then
      echo "Expected CPython $PYTHON_ARTIFACT_VERSION source; archive contains ${SOURCE_PYTHON_VERSION:-an unknown version}." >&2
      exit 1
   fi

   cat > "$PYTHON_BUILD/config.site" <<'EOF'
ac_cv_file__dev_ptmx=yes
ac_cv_file__dev_ptc=no
EOF
   (
      cd "$PYTHON_BUILD"
      CONFIG_SITE="$PYTHON_BUILD/config.site" \
      CC=aarch64-linux-gnu-gcc \
      CXX=aarch64-linux-gnu-g++ \
      "$PYTHON_SOURCE/configure" \
         --build="$($PYTHON_SOURCE/config.guess)" \
         --host=aarch64-linux-gnu \
         --with-build-python="$(command -v python)" \
         --with-pkg-config=no \
         --enable-shared \
         --enable-ipv6 \
         --without-ensurepip \
         --disable-test-modules
      make -j"$(nproc)"
   )

   cp -a "$PYTHON_SOURCE/Include/." "$PYTHON_SDK/include/python$PYTHON_MAJOR_MINOR/"
   cp "$PYTHON_BUILD/pyconfig.h" "$PYTHON_SDK/include/python$PYTHON_MAJOR_MINOR/"
   cp -a "$PYTHON_BUILD"/libpython"$PYTHON_MAJOR_MINOR".so* "$PYTHON_SDK/lib/"
   SYSCONFIG_DATA="$(find "$PYTHON_BUILD" -name '_sysconfigdata*.py' -print -quit)"
   if [[ -z "$SYSCONFIG_DATA" ]]; then
      echo "The ARM64 CPython build did not produce _sysconfigdata." >&2
      exit 1
   fi
   cp "$SYSCONFIG_DATA" "$PYTHON_SDK/lib/"

   export PYO3_CROSS=1
   export PYO3_CROSS_LIB_DIR="$PYTHON_SDK/lib"
   export PYO3_CROSS_PYTHON_VERSION="$PYTHON_MAJOR_MINOR"
   export PYO3_CROSS_PYTHON_IMPLEMENTATION=CPython
   export CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER=aarch64-linux-gnu-gcc
   CARGO_ARGS+=(--target "$RUST_TARGET")
   BINARY_PATH="$WORKER/target/$RUST_TARGET/release/r2p2"
elif [[ "$HOST_OS" == "Darwin" && "$ARCHITECTURE" == "arm64" ]]; then
   RUST_TARGET="aarch64-apple-darwin"
   rustup target add "$RUST_TARGET"

   export PYO3_PYTHON="$(command -v python)"
   PYTHON_FRAMEWORK_BINARY="$(python -c 'import sysconfig; framework = sysconfig.get_config_var("PYTHONFRAMEWORK"); prefix = sysconfig.get_config_var("PYTHONFRAMEWORKPREFIX"); version = sysconfig.get_config_var("VERSION"); print(f"{prefix}/{framework}.framework/Versions/{version}/{framework}")')"
   PYTHON_ARCHITECTURES="$(lipo -archs "$PYTHON_FRAMEWORK_BINARY")"
   if [[ " $PYTHON_ARCHITECTURES " != *" arm64 "* ]]; then
      echo "The selected Python framework cannot target macOS ARM64; found: $PYTHON_ARCHITECTURES" >&2
      exit 1
   fi

   CARGO_ARGS+=(--target "$RUST_TARGET")
   BINARY_PATH="$WORKER/target/$RUST_TARGET/release/r2p2"
else
   export PYO3_PYTHON="$(command -v python)"
   PY_LIBDIR="$(python -c 'import sysconfig; print(sysconfig.get_config_var("LIBDIR"))')"
   if [[ "$HOST_OS" == "Darwin" ]]; then
      export DYLD_LIBRARY_PATH="${PY_LIBDIR}:${DYLD_LIBRARY_PATH:-}"
   else
      export LD_LIBRARY_PATH="${PY_LIBDIR}:${LD_LIBRARY_PATH:-}"
   fi
fi
( cd "$WORKER" && cargo "${CARGO_ARGS[@]}" )

# --- v2 + v1 runtimes + app SDK into the deps tree ------------------------
python -m pip install \
   azure-functions-runtime==1.2.1 \
   azure-functions-runtime-v1==1.1.0 \
   azure-functions \
    --no-compile --target "$DEPS"

# --- Stage the runtime worker-directory layout ----------------------------
cp "$BINARY_PATH" "$DEPS/r2p2"
rm -rf "$DEPS/bridge"
cp -r "$WORKER/bridge" "$DEPS/bridge"

# Native (protobuf-free) invocation entry + executor overlay (invocation_id
# correlation for user logs) for BOTH runtimes. Additive: only imports stable
# public helpers. The bridge selects v2 or v1 per programming model.
cp runtimes/v2/azure_functions_runtime/native_invocation.py \
   "$DEPS/azure_functions_runtime/native_invocation.py"
cp runtimes/v2/azure_functions_runtime/utils/executor.py \
   "$DEPS/azure_functions_runtime/utils/executor.py"
cp runtimes/v1/azure_functions_runtime_v1/native_invocation.py \
   "$DEPS/azure_functions_runtime_v1/native_invocation.py"
cp runtimes/v1/azure_functions_runtime_v1/utils/executor.py \
   "$DEPS/azure_functions_runtime_v1/utils/executor.py"

cp workers/.artifactignore "$DEPS" 2>/dev/null || true

# Bundled-dependency manifest (the artifact copy drops *.dist-info) for the
# bridge's version-aware isolation, then bytecode for the whole payload so cold
# start neither compiles nor writes worker .pyc files. unchecked-hash keeps the
# .pyc valid after zip/NuGet/extraction changes file timestamps.
python "$BUILD_SOURCESDIRECTORY/eng/pack/scripts/r2p2_dependency_manifest.py" "$DEPS"
python -m compileall -q -f -j 0 --invalidation-mode unchecked-hash "$DEPS"

echo "R2P2 artifact staged under: $DEPS"
ls -1 "$DEPS"
