# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
#
# Build the R2P2 release artifact tree for packaging (Windows X64 / X86 / Arm64).
#
# Windows analogue of r2p2_deps.sh. Unlike the Python workers (pure pip
# installs), the R2P2 is a compiled binary that embeds CPython via PyO3. This
# script:
#   1. compiles the release binary (r2p2.exe) against the target interpreter,
#   2. installs the v2 + v1 runtimes + azure-functions into $DEPS,
#   3. overlays native_invocation.py / executor.py (native + logging path),
#   4. stages the binary and the bridge.
#
# The resulting $BUILD_SOURCESDIRECTORY\deps tree mirrors the runtime worker
# directory and is copied into the NuGet under tools\<version>\WINDOWS\<Arch>.
#
# Arg 1: python version (e.g. 3.15). The Rust binary is linked to exactly one
# CPython ABI, so this must match the interpreter the worker will run against.
# Arg 2: target architecture (x64, x86, or arm64).
param(
    [Parameter(Mandatory = $true)]
    [string]$PythonVersion,

    [ValidateSet('x64', 'x86', 'arm64')]
    [string]$Architecture = 'x64'
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

Set-Location $env:BUILD_SOURCESDIRECTORY
$DEPS = Join-Path $env:BUILD_SOURCESDIRECTORY 'deps'
$WORKER = Join-Path $env:BUILD_SOURCESDIRECTORY 'workers\r2p2'

# Reject untrusted SDK bytes before venv, pip, Rust, or compiler setup.
if ($Architecture -eq 'arm64') {
    $pythonSdk = & "$PSScriptRoot/verify_cpython_windows_sdk.ps1" `
        -Archive "$env:CPYTHON_ARM64_ARCHIVE" -Sha256 "$env:CPYTHON_ARM64_SHA256" `
        -PythonVersion $PythonVersion `
        -Destination (Join-Path $env:AGENT_TEMPDIRECTORY "cpython-arm64-$([guid]::NewGuid().ToString('N'))")
}

python -m venv .env
& .\.env\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install "setuptools>=62,<82.0"

$expectedPointerWidth = if ($Architecture -eq 'x86') { 32 } else { 64 }
$pythonPointerWidth = python -c "import struct; print(struct.calcsize('P') * 8)"
if ([int]$pythonPointerWidth -ne $expectedPointerWidth) {
    throw "Host Python for $Architecture must be $expectedPointerWidth-bit, but the selected interpreter is $pythonPointerWidth-bit."
}

# --- Rust toolchain -------------------------------------------------------
if (-not (Get-Command rustup -ErrorAction SilentlyContinue)) {
    Invoke-WebRequest 'https://win.rustup.rs/x86_64' -OutFile rustup-init.exe
    ./rustup-init.exe -y --profile minimal --default-toolchain stable
    $env:PATH = "$env:USERPROFILE\.cargo\bin;$env:PATH"
}
# Windows x86 remains a supported target, but stable no longer ships x86
# host tools. Use the x64 compiler/Cargo for all Windows architectures.
$rustToolchain = 'stable-x86_64-pc-windows-msvc'
$rustTarget = switch ($Architecture) {
    'x86' { 'i686-pc-windows-msvc' }
    'arm64' { 'aarch64-pc-windows-msvc' }
    default { $null }
}

rustup toolchain install $rustToolchain --profile minimal
if ($rustTarget) {
    rustup target add $rustTarget --toolchain $rustToolchain
}
rustup run $rustToolchain rustc --version
rustup run $rustToolchain cargo --version

# --- Compile the release binary against the target interpreter ------------
# x64 and x86 builds query the selected, runnable interpreter. PyO3 supports
# querying 32-bit Python from a 64-bit Windows Rust host. The ARM64 cross-build
# instead uses the official target CPython SDK and explicit cross configuration.
$cargoArguments = @('build', '--release', '--locked')
$binaryPath = Join-Path $WORKER 'target\release\r2p2.exe'
if ($rustTarget) {
    $cargoArguments += @('--target', $rustTarget)
    $binaryPath = Join-Path $WORKER "target\$rustTarget\release\r2p2.exe"
}
if ($Architecture -eq 'arm64') {
    if ($PythonVersion -match '^(?<major>\d+)\.(?<minor>\d+)$') {
        $requestedMajorMinor = "$($Matches.major).$($Matches.minor)"
        $selectedPythonVersions = python -c 'import sys; v = sys.version_info; suffix = "" if v.releaselevel == "final" else {"alpha": "a", "beta": "b", "candidate": "rc"}[v.releaselevel] + str(v.serial); print(f"{v.major}.{v.minor}.{v.micro}|{v.major}.{v.minor}.{v.micro}{suffix}")'
        if ($LASTEXITCODE -ne 0) {
            throw 'Unable to determine the selected Python interpreter version.'
        }
        $resolvedVersions = $selectedPythonVersions.Trim() -split '\|', 2
        if ($resolvedVersions.Count -ne 2) {
            throw "Unexpected selected Python version: $selectedPythonVersions"
        }
        $baseVersion = $resolvedVersions[0]
        $artifactVersion = $resolvedVersions[1]
        if ($baseVersion -notmatch '^(?<major>\d+)\.(?<minor>\d+)\.\d+$' -or
            "$($Matches.major).$($Matches.minor)" -ne $requestedMajorMinor) {
            throw "Python $PythonVersion was requested, but the selected interpreter is $baseVersion."
        }
    } elseif ($PythonVersion -match '^(?<base>\d+\.\d+\.\d+)-(?<level>a|b|rc)\.?(?<serial>\d+)$') {
        $baseVersion = $Matches.base
        $artifactVersion = "$baseVersion$($Matches.level)$($Matches.serial)"
    } elseif ($PythonVersion -match '^(?<base>\d+\.\d+\.\d+)$') {
        $baseVersion = $Matches.base
        $artifactVersion = $baseVersion
    } else {
        throw "Unsupported Python version format for the CPython download: $PythonVersion"
    }
    if ($baseVersion -notmatch '^(?<major>\d+)\.(?<minor>\d+)') {
        throw "Unable to determine the Python major/minor version from $PythonVersion"
    }
    $pythonMajorMinor = "$($Matches.major).$($Matches.minor)"
    $pythonLibrary = "python$($Matches.major)$($Matches.minor).lib"
    $selectedPythonVersion = python -c 'import platform; print(platform.python_version())'
    if ($LASTEXITCODE -ne 0 -or $selectedPythonVersion.Trim() -ne $artifactVersion) {
        throw "Expected build-time Python $artifactVersion; selected interpreter is $selectedPythonVersion."
    }

    $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
    $vsInstall = & $vswhere -latest -products * `
        -requires Microsoft.VisualStudio.Component.VC.Tools.ARM64 `
        -property installationPath
    if (-not $vsInstall) {
        throw 'Visual Studio ARM64 C++ cross tools are not installed.'
    }
    $devCmd = Join-Path $vsInstall 'Common7\Tools\VsDevCmd.bat'
    & $env:COMSPEC /s /c "`"$devCmd`" -no_logo -arch=arm64 -host_arch=x64 >nul && set" |
        ForEach-Object {
            if ($_ -match '^([^=]+)=(.*)$') {
                Set-Item -Path "Env:$($Matches[1])" -Value $Matches[2]
            }
        }

    $env:PYO3_CROSS = '1'
    $env:PYO3_CROSS_LIB_DIR = Join-Path $pythonSdk 'libs'
    $env:PYO3_CROSS_PYTHON_VERSION = $pythonMajorMinor
    $env:PYO3_CROSS_PYTHON_IMPLEMENTATION = 'CPython'
    $env:PYO3_USE_RAW_DYLIB = '0'
} else {
    $env:PYO3_PYTHON = (Get-Command python).Source
}

Push-Location $WORKER
rustup run $rustToolchain cargo @cargoArguments
Pop-Location

# --- v2 + v1 runtimes + app SDK into the deps tree ------------------------
python -m pip install `
    azure-functions-runtime==1.2.1 `
    azure-functions-runtime-v1==1.1.0 `
    azure-functions `
    --no-compile --target $DEPS

# --- Stage the runtime worker-directory layout ----------------------------
Copy-Item $binaryPath "$DEPS\r2p2.exe" -Force
if (Test-Path "$DEPS\bridge") { Remove-Item "$DEPS\bridge" -Recurse -Force }
Copy-Item "$WORKER\bridge" "$DEPS\bridge" -Recurse -Force

# Native (protobuf-free) invocation entry + executor overlay (invocation_id
# correlation for user logs) for BOTH runtimes. Additive: only imports stable
# public helpers. The bridge selects v2 or v1 per programming model.
Copy-Item 'runtimes\v2\azure_functions_runtime\native_invocation.py' `
    "$DEPS\azure_functions_runtime\native_invocation.py" -Force
Copy-Item 'runtimes\v2\azure_functions_runtime\utils\executor.py' `
    "$DEPS\azure_functions_runtime\utils\executor.py" -Force
Copy-Item 'runtimes\v1\azure_functions_runtime_v1\native_invocation.py' `
    "$DEPS\azure_functions_runtime_v1\native_invocation.py" -Force
Copy-Item 'runtimes\v1\azure_functions_runtime_v1\utils\executor.py' `
    "$DEPS\azure_functions_runtime_v1\utils\executor.py" -Force

Copy-Item 'workers\.artifactignore' $DEPS -Force -ErrorAction SilentlyContinue

# Bundled-dependency manifest (the artifact copy drops *.dist-info) for the
# bridge's version-aware isolation, then bytecode for the whole payload so cold
# start neither compiles nor writes worker .pyc files. unchecked-hash keeps the
# .pyc valid after zip/NuGet/extraction changes file timestamps.
python "$env:BUILD_SOURCESDIRECTORY\eng\pack\scripts\r2p2_dependency_manifest.py" $DEPS
if ($LASTEXITCODE -ne 0) { throw 'Writing the R2P2 dependency manifest failed.' }
python -m compileall -q -f -j 0 --invalidation-mode unchecked-hash $DEPS
if ($LASTEXITCODE -ne 0) { throw 'Compiling the R2P2 payload failed.' }

Write-Host "R2P2 artifact staged under: $DEPS"
Get-ChildItem $DEPS | Select-Object -ExpandProperty Name
