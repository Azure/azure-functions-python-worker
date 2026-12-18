# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.

# Call once per fresh Linux x64 agent with the already-extracted Host, Python
# worker, and app artifacts. An always-run step owns Host diagnostics/cleanup.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$HostExecutable,
    [Parameter(Mandatory)][string]$WorkerRoot,
    [Parameter(Mandatory)][string]$PythonExecutable,
    [Parameter(Mandatory)][ValidatePattern('^3\.\d+(?:\.\d+(?:[a-z]+\d+)?)?$')][string]$PythonVersion,
    [Parameter(Mandatory)][string]$AppRoot,
    # Python workers load app packages from this fixed App Service path. It
    # must be an empty directory; the app is copied in after placeholder warmup.
    [string]$SiteRoot = '/home/site/wwwroot',
    [Parameter(Mandatory)][string]$WorkDirectory,
    [Parameter(Mandatory)][ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$')][string]$InstanceId,
    [ValidatePattern('^/api/[A-Za-z0-9][A-Za-z0-9_/-]*$')][string]$HelloPath = '/api/Hello',
    [string]$AssignmentEnvironmentJson = '{}',
    [string]$HostCommit = $env:COLDSTART_HOST_COMMIT,
    [string]$WorkerCommit = $env:BUILD_SOURCEVERSION,
    [string]$AgentImage = $env:AGENT_IMAGE,
    [ValidateRange(1, 65535)][int]$Port = 5000,
    [ValidateRange(1, 600)][int]$WarmupTimeoutSeconds = 120,
    [ValidateRange(1, 180)][int]$RequestTimeoutSeconds = 30,
    [ValidateRange(10, 1800)][int]$OverallTimeoutSeconds = 210,
    [switch]$ProfileOnly,
    [string]$PySpyExecutable,
    [ValidateRange(10, 300)][int]$ProfileDurationSeconds = 45,
    # Optional JSON copy of the sample outputs, written only on success.
    [string]$ResultFile
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot 'coldstart-host.ps1')
. (Join-Path $PSScriptRoot 'encrypt-coldstart-assignment.ps1')
. (Join-Path $PSScriptRoot 'invoke-coldstart-host-profile.ps1')

$clock = [Diagnostics.Stopwatch]::StartNew()
$stage = 'input validation'
$key = $client = $assign = $hello = $supervisor = $profile = $null
$ci = $env:TF_BUILD -ieq 'true'
try {
    if (-not $IsLinux) { Stop-ColdstartSample 'The Host sample requires Linux x64 with /proc.' }
    if ($HelloPath -ieq '/api/warmup') { Stop-ColdstartSample 'The Hello route cannot be the warmup route.' }
    foreach ($commit in @($HostCommit, $WorkerCommit)) {
        if (($ci -or $commit) -and $commit -notmatch '^[a-fA-F0-9]{40}$') {
            Stop-ColdstartSample 'Provide the full Host and worker commit hashes for pipeline samples.'
        }
    }
    if (-not $AgentImage) {
        if ($ci) { Stop-ColdstartSample 'Provide the actual agent image label for pipeline samples.' }
        $AgentImage = 'local'
    }
    if ($ProfileOnly) {
        if ($InstanceId -cne '1' -or -not $PySpyExecutable) {
            Stop-ColdstartSample 'Profile-only mode requires instance 1 and the pinned py-spy executable.'
        }
        $PySpyExecutable = Get-ColdstartPath $PySpyExecutable
    } elseif ($PySpyExecutable -or $PSBoundParameters.ContainsKey('ProfileDurationSeconds')) {
        Stop-ColdstartSample 'Profiler parameters require -ProfileOnly.'
    }

    $HostExecutable = Get-ColdstartPath $HostExecutable
    $PythonExecutable = Get-ColdstartPath $PythonExecutable
    $WorkerRoot = Get-ColdstartPath $WorkerRoot -Directory
    $AppRoot = Get-ColdstartPath $AppRoot -Directory
    $null = Get-ColdstartPath (Join-Path $WorkerRoot 'worker.config.json')
    $null = Get-ColdstartPath (Join-Path $AppRoot 'host.json')
    $SiteRoot = Get-ColdstartPath $SiteRoot -Directory
    if ([IO.Directory]::GetFileSystemEntries($SiteRoot).Length -ne 0) {
        Stop-ColdstartSample 'The site root must be an empty directory dedicated to this sample.'
    }
    $minorVersion = ($PythonVersion.Split('.')[0..1] -join '.')
    $workerPath = Get-ColdstartPath (Join-Path $WorkerRoot "$minorVersion/LINUX/X64/worker.py")
    $assignmentEnvironment = New-ColdstartAssignmentEnvironment $SiteRoot $AssignmentEnvironmentJson

    $stage = 'Python selection'
    $budget = [Math]::Min(10, (Get-ColdstartRemaining $clock $OverallTimeoutSeconds))
    $interpreter = Invoke-ColdstartHelper $PythonExecutable probe @{} $budget
    if ($interpreter.machine -cne 'x86_64' -or $interpreter.implementation -cne 'cpython' -or
        (-not $interpreter.version.StartsWith("$minorVersion.")) -or
        ($PythonVersion -ne $minorVersion -and $interpreter.version -cne $PythonVersion)) {
        Stop-ColdstartSample 'The selected executable is not the requested Linux x64 CPython version.'
    }
    $native = [int]($minorVersion.Split('.')[1]) -ge 15
    $workerExecutable = $interpreter.executable
    if ($native) {
        if (-not $interpreter.library) { Stop-ColdstartSample 'R2P2 requires the selected CPython shared library.' }
        $binary = Get-ColdstartPath (Join-Path (Split-Path -Parent $workerPath) 'r2p2')
        $target = [IO.File]::ResolveLinkTarget($binary, $true)
        $workerExecutable = if ($target) { $target.FullName } else { $binary }
    }

    $stage = 'isolated Host startup'
    $workPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($WorkDirectory)
    $work = [IO.Directory]::CreateDirectory($workPath).FullName
    if ([IO.Directory]::GetFileSystemEntries($work).Length -ne 0) {
        Stop-ColdstartSample 'The work directory must be empty and dedicated to this sample.'
    }
    [IO.File]::Open((Join-Path $work '.coldstart-sample'), 'CreateNew').Dispose()
    # Never send a benchmark request to a service already using the sample port.
    $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, $Port)
    try { $listener.Start() } catch { Stop-ColdstartSample 'The sample loopback port is not available.' }
    finally { $listener.Stop() }
    $uri = [uri]"http://127.0.0.1:$Port"
    $key = New-ColdstartAssignmentKey
    $keyHex = [Convert]::ToHexString($key)
    if ($ci) { Write-Host "##vso[task.setsecret]$keyHex" }
    $context = @{
        siteId = 1
        siteName = 'coldstart-python'
        environment = $assignmentEnvironment
        lastModifiedTime = [DateTime]::UtcNow.ToString('o')
    } | ConvertTo-Json -Depth 4 -Compress
    $encryptedContext = Protect-ColdstartAssignmentContext $context $key
    $body = @{ encryptedContext = $encryptedContext } | ConvertTo-Json -Compress
    $startEnvironment = New-ColdstartHostEnvironment $work $SiteRoot $WorkerRoot $PythonExecutable `
        $minorVersion $interpreter $InstanceId $keyHex
    $workerLauncher = $PythonExecutable
    if ($ProfileOnly) {
        $workerLauncher = New-ColdstartProfileLauncher $startEnvironment $work $PythonExecutable
    }
    $supervisor = Start-ColdstartHelper $PythonExecutable launch @{
        workDirectory = $work
        hostExecutable = $HostExecutable
        url = $uri.AbsoluteUri.TrimEnd('/')
        environment = $startEnvironment
        redact = @($keyHex, $keyHex.ToLowerInvariant(), [Convert]::ToBase64String($key), $encryptedContext, $context)
    }
    $handler = [Net.Http.SocketsHttpHandler]::new()
    $handler.AllowAutoRedirect = $false
    $handler.UseProxy = $handler.UseCookies = $false
    $client = [Net.Http.HttpClient]::new($handler)
    $client.Timeout = [Threading.Timeout]::InfiniteTimeSpan
    $client.MaxResponseContentBufferSize = 1MB
    $client.DefaultRequestHeaders.ConnectionClose = $true
    $assign = [Net.Http.HttpRequestMessage]::new([Net.Http.HttpMethod]::Post, [uri]::new($uri, '/admin/instance/assign'))
    $assign.Headers.Add('x-functions-key', 'test')
    $assign.Content = [Net.Http.StringContent]::new($body, [Text.Encoding]::UTF8, 'application/json')
    $hello = [Net.Http.HttpRequestMessage]::new([Net.Http.HttpMethod]::Get, [uri]::new($uri, $HelloPath))

    $stage = 'placeholder warmup'
    $warmDeadline = [Math]::Min($OverallTimeoutSeconds, $clock.Elapsed.TotalSeconds + $WarmupTimeoutSeconds)
    Wait-ColdstartWarmup $client ([uri]::new($uri, '/api/warmup?restart=1')) $supervisor $clock $warmDeadline
    $remaining = Get-ColdstartRemaining $clock $warmDeadline
    $evidence = @{
        workDirectory = $work
        pythonExecutable = $workerLauncher
        workerRoot = $WorkerRoot
        workerPath = $workerPath
        workerExecutable = $workerExecutable
        version = $interpreter.numericVersion
        native = $native
        pythonLibrary = $interpreter.library
        timeoutSeconds = $remaining
    }
    $warmed = Invoke-ColdstartHelper $PythonExecutable warm $evidence ($remaining + 0.25)
    if ((Get-ColdstartRemaining $clock $warmDeadline) -le 0) {
        Stop-ColdstartSample 'Placeholder readiness exceeded the warmup deadline.'
    }

    if ($ProfileOnly) {
        $stage = 'py-spy attach'
        $profile = Start-ColdstartProfile $PySpyExecutable $warmed.pid $work $ProfileDurationSeconds
        Wait-ColdstartProfileAttach $profile $clock ([Math]::Min($OverallTimeoutSeconds, $clock.Elapsed.TotalSeconds + 10))
    }

    $stage = 'app content mount'
    # Like the platform content mount, app files appear only after warmup, so
    # the placeholder worker cannot import app packages.
    & cp -a -- "$AppRoot/." $SiteRoot
    if ($LASTEXITCODE -ne 0) { Stop-ColdstartSample 'Copying the app into the site root failed.' }

    $stage = 'assignment'
    $budget = [Math]::Min($RequestTimeoutSeconds, (Get-ColdstartRemaining $clock $OverallTimeoutSeconds))
    $assigned = Send-ColdstartRequest $client $assign 'Assignment' $budget -Measure:(-not $ProfileOnly)
    if ($assigned.status -notin 200, 202) {
        Stop-ColdstartSample "Assignment returned HTTP $($assigned.status); expected 200 or 202."
    }
    $stage = 'first Hello invocation'
    $budget = [Math]::Min($RequestTimeoutSeconds, (Get-ColdstartRemaining $clock $OverallTimeoutSeconds))
    $invoked = Send-ColdstartRequest $client $hello 'First Hello GET' $budget -Measure:(-not $ProfileOnly)
    if ($invoked.status -ne 200) { Stop-ColdstartSample "First Hello GET returned HTTP $($invoked.status); expected 200." }
    if ($ProfileOnly -and $profile.process.HasExited) {
        Stop-ColdstartSample 'py-spy stopped before the first invocation finished.'
    }

    $stage = 'same-worker verification'
    $remaining = Get-ColdstartRemaining $clock $OverallTimeoutSeconds
    $evidence.timeoutSeconds = $remaining
    $evidence.warmed = $warmed
    $reused = Invoke-ColdstartHelper $PythonExecutable reuse $evidence ($remaining + 0.25)
    if ((Get-ColdstartRemaining $clock $OverallTimeoutSeconds) -le 0) {
        Stop-ColdstartSample 'The sample exceeded its overall deadline.'
    }
    if ($ProfileOnly) {
        $stage = 'py-spy collection'
        $profilePath = Complete-ColdstartProfile $profile $clock $OverallTimeoutSeconds
        Write-ColdstartOutput profilePath $profilePath
    } else {
        $stage = 'sample outputs'
        $invariant = [Globalization.CultureInfo]::InvariantCulture
        $cpuCount = [Environment]::ProcessorCount
        $outputs = [ordered]@{
            sampleMetadata = [ordered]@{
                latencyUnit = 'ms'
                instanceId = $InstanceId
                pythonVersion = $interpreter.version
                pythonExecutable = $PythonExecutable
                pythonLibrary = $interpreter.library
                workerRoot = $WorkerRoot
                workerPath = $workerPath
                workerExecutable = $reused.executable
                workerPid = $reused.pid
                workerStartTicks = $reused.startTicks
                workerChannelId = $reused.channelId
                hostPid = $reused.parentPid
                hostCommit = $HostCommit
                workerCommit = $WorkerCommit
                buildId = $env:BUILD_BUILDID
                buildNumber = $env:BUILD_BUILDNUMBER
                agentImage = $AgentImage
                cpuCount = $cpuCount
            } | ConvertTo-Json -Compress
            agentImage = $AgentImage
            cpuCount = $cpuCount.ToString($invariant)
            coldStartLatency = $invoked.milliseconds.ToString('0.000000', $invariant)
            assignLatency = $assigned.milliseconds.ToString('0.000000', $invariant)
            totalLatency = ($assigned.milliseconds + $invoked.milliseconds).ToString('0.000000', $invariant)
            placeholderHit = 'true'
        }
        foreach ($name in $outputs.Keys) { Write-ColdstartOutput $name $outputs[$name] }
        if ($ResultFile) {
            $resultPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($ResultFile)
            $null = [IO.Directory]::CreateDirectory((Split-Path -Parent $resultPath))
            [IO.File]::WriteAllText($resultPath, ($outputs | ConvertTo-Json -Compress))
        }
    }
} catch {
    # Only emit vetted messages; HTTP/PowerShell errors can embed request values.
    $message = if ($_.Exception.GetType().Name -eq 'ColdstartFailure') { $_.Exception.Message }
    else { "Cold-start sample failed during $stage; inspect the diagnostic files." }
    [Console]::Error.WriteLine($message)
    if (-not $ProfileOnly) { Write-ColdstartOutput placeholderHit 'false' }
    exit 1
} finally {
    if ($null -ne $profile) { Close-ColdstartProfile $profile }
    foreach ($resource in @($assign, $hello, $client, $supervisor)) {
        if ($null -ne $resource) { $resource.Dispose() }
    }
    if ($null -ne $key) { [Array]::Clear($key) }
    # Do NOT stop the Host here: the pipeline's always-run cleanup uses the
    # scoped host.identity.json record, not a process-name or port-based kill.
}
