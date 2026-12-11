# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
param(
    [Parameter(Mandatory = $true)][string] $HostRef,
    [Parameter(Mandatory = $true)][string] $Destination,
    [Parameter(Mandatory = $true)][string] $CommitFile
)

$ErrorActionPreference = 'Stop'
if (Test-Path -LiteralPath $Destination) {
    throw "Host checkout destination already exists: $Destination"
}
New-Item -ItemType Directory -Path $Destination | Out-Null

& git -C $Destination init --quiet
if ($LASTEXITCODE -ne 0) { throw 'Could not initialize the Host checkout.' }
& git -C $Destination remote add origin https://github.com/Azure/azure-functions-host.git
if ($LASTEXITCODE -ne 0) { throw 'Could not add the Host remote.' }
& git -C $Destination fetch --depth 1 -- origin $HostRef
if ($LASTEXITCODE -ne 0) { throw "Could not fetch the requested Host ref." }
& git -C $Destination checkout --quiet --detach FETCH_HEAD
if ($LASTEXITCODE -ne 0) { throw 'Could not check out the requested Host commit.' }
$commit = (& git -C $Destination rev-parse HEAD).Trim()
if ($LASTEXITCODE -ne 0 -or $commit -notmatch '^[0-9a-f]{40,64}$') {
    throw 'Could not determine the checked-out Host commit.'
}
[System.IO.File]::WriteAllText($CommitFile, "$commit`n")
Write-Host "Host commit: $commit"
Write-Host "##vso[task.setvariable variable=hostCommit;isOutput=true]$commit"
