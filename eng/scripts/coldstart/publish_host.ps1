# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
param(
    [Parameter(Mandatory = $true)][string] $HostRoot,
    [Parameter(Mandatory = $true)][string] $PublishDirectory,
    [Parameter(Mandatory = $true)][string] $ArtifactDirectory,
    [Parameter(Mandatory = $true)][string] $CommitFile
)

$ErrorActionPreference = 'Stop'
$project = Join-Path $HostRoot 'src/WebJobs.Script.WebHost/WebJobs.Script.WebHost.csproj'
New-Item -ItemType Directory -Force -Path $PublishDirectory, $ArtifactDirectory | Out-Null
Push-Location -LiteralPath $HostRoot
try {
    & dotnet publish $project -c Release -r linux-x64 '-p:PlaceholderSimulation=true' -o $PublishDirectory
    if ($LASTEXITCODE -ne 0) { throw 'Host publish failed.' }
}
finally {
    Pop-Location
}
if (-not (Test-Path -LiteralPath (Join-Path $PublishDirectory 'Microsoft.Azure.WebJobs.Script.WebHost'))) {
    throw 'Published Host executable is missing.'
}
& tar -czf (Join-Path $ArtifactDirectory 'host.tar.gz') -C $PublishDirectory .
if ($LASTEXITCODE -ne 0) { throw 'Could not archive the published Host.' }
Copy-Item -LiteralPath $CommitFile -Destination (Join-Path $ArtifactDirectory 'host-commit.txt')
Copy-Item -LiteralPath (Join-Path $HostRoot 'global.json') -Destination $ArtifactDirectory
