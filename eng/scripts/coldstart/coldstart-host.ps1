# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.

class ColdstartFailure : System.Exception {
    ColdstartFailure([string]$message) : base($message) {}
}

function Stop-ColdstartSample([string]$Message) {
    throw [ColdstartFailure]::new($Message)
}

function Get-ColdstartPath([string]$Path, [switch]$Directory) {
    $item = Get-Item -LiteralPath $Path -ErrorAction SilentlyContinue
    if ($null -eq $item -or $item.PSProvider.Name -ne 'FileSystem' -or
        $item.PSIsContainer -ne $Directory.IsPresent) {
        Stop-ColdstartSample 'An input executable, directory, or artifact file is missing.'
    }
    return $item.FullName
}

function Get-ColdstartRemaining([Diagnostics.Stopwatch]$Clock, [double]$Deadline) {
    return [Math]::Max(0, $Deadline - $Clock.Elapsed.TotalSeconds)
}

function Start-ColdstartHelper([string]$Python, [string]$Action, [hashtable]$InputData) {
    $info = [Diagnostics.ProcessStartInfo]::new($Python)
    $info.UseShellExecute = $false
    $info.RedirectStandardInput = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.StandardInputEncoding = [Text.UTF8Encoding]::new($false)
    foreach ($arg in @('-I', '-S', (Join-Path $PSScriptRoot 'coldstart_host.py'), $Action)) {
        $info.ArgumentList.Add($arg)
    }
    $child = [Diagnostics.Process]::Start($info)
    try {
        $child.StandardInput.WriteLine(($InputData | ConvertTo-Json -Compress -Depth 10))
        $child.StandardInput.Close()
        return $child
    } catch {
        if (-not $child.HasExited) { $child.Kill() }
        $child.Dispose()
        Stop-ColdstartSample 'Could not start the cold-start process helper.'
    }
}

function Invoke-ColdstartHelper(
    [string]$Python, [string]$Action, [hashtable]$InputData, [double]$Seconds
) {
    if ($Seconds -le 0) { Stop-ColdstartSample "Deadline expired before $Action." }
    $child = Start-ColdstartHelper $Python $Action $InputData
    try {
        $stdout = $child.StandardOutput.ReadToEndAsync()
        $stderr = $child.StandardError.ReadToEndAsync()
        if (-not $child.WaitForExit([int][Math]::Ceiling($Seconds * 1000))) {
            $child.Kill()
            Stop-ColdstartSample "Timed out waiting for $Action evidence."
        }
        $result = $stdout.GetAwaiter().GetResult() | ConvertFrom-Json -AsHashtable
        $null = $stderr.GetAwaiter().GetResult()
        if ($child.ExitCode -ne 0 -or $null -eq $result) {
            if ($result -and $result.error) { Stop-ColdstartSample $result.error }
            Stop-ColdstartSample "The $Action helper failed."
        }
        return $result
    } finally {
        $child.Dispose()
    }
}

function New-ColdstartAssignmentEnvironment([string]$AppRoot, [string]$OverridesJson) {
    $environment = @{
        AzureWebJobsScriptRoot = $AppRoot
        WEBSITE_RUN_FROM_PACKAGE = '1'
    }
    try {
        $settings = ConvertFrom-Json -InputObject $OverridesJson -AsHashtable -NoEnumerate
    } catch {
        Stop-ColdstartSample 'Assignment overrides must be a JSON object.'
    }
    if ($settings -isnot [System.Collections.IDictionary]) {
        Stop-ColdstartSample 'Assignment overrides must be a JSON object.'
    }
    foreach ($name in $settings.Keys) {
        # Keep Host/runtime/profiling controls and secrets out of app overrides.
        if ($name -cne 'PYTHON_ENABLE_INIT_INDEXING' -or
            $settings[$name] -isnot [string] -or $settings[$name] -notin @('0', '1')) {
            Stop-ColdstartSample 'Only the PYTHON_ENABLE_INIT_INDEXING string setting (0 or 1) is supported.'
        }
        $environment[$name] = $settings[$name]
    }
    return $environment
}

function New-ColdstartHostEnvironment(
    [string]$Work, [string]$App, [string]$Worker, [string]$Python,
    [string]$Version, [hashtable]$Interpreter, [string]$Instance, [string]$KeyHex
) {
    $siteHome = Join-Path $Work 'home'
    $temp = Join-Path $Work 'tmp'
    $site = Join-Path $siteHome 'site'
    $mount = Join-Path $Work 'specialization-context'
    $bin = Join-Path $Work 'bin'
    $emptyWorkers = Join-Path $Work 'bundled-workers'
    $null = [IO.Directory]::CreateDirectory($site)
    foreach ($directory in @($mount, $bin, $emptyWorkers)) {
        $null = [IO.Directory]::CreateDirectory($directory)
    }
    # App Service Host options use HOME/site/wwwroot, regardless of the script
    # root setting. Both paths must point to the exact same staged app.
    $null = [IO.Directory]::CreateSymbolicLink((Join-Path $site 'wwwroot'), $App)
    $null = [IO.File]::CreateSymbolicLink((Join-Path $bin 'python'), $Python)
    $keyFile = '{"masterKey":{"name":"master","value":"test","encrypted":false},"functionKeys":[],"systemKeys":[]}'
    foreach ($directory in @(
        (Join-Path $temp 'functions/standby/secrets'),
        (Join-Path $siteHome 'data/Functions/secrets')
    )) {
        $null = [IO.Directory]::CreateDirectory($directory)
        # 'test' is a fixed, loopback-only simulation credential, not the AES key.
        [IO.File]::WriteAllText((Join-Path $directory 'host.json'), $keyFile)
    }
    # This is the entire child environment, not a patch over the CI environment.
    # In particular no CI secrets, external storage, Python tuning, or custom
    # language-worker arguments are inherited.
    $environment = @{
        HOME = $siteHome
        TMPDIR = $temp
        LANG = 'C.UTF-8'
        PATH = "$bin`:$(Split-Path -Parent $Python):/usr/local/bin:/usr/bin:/bin"
        WEBSITE_SITE_NAME = 'coldstart-python'
        WEBSITE_INSTANCE_ID = $Instance
        WEBSITE_POD_NAME = $Instance
        WEBSITE_SKU = 'FlexConsumption'
        WEBSITE_PLACEHOLDER_MODE = '1'
        CONTAINER_SPECIALIZATION_CONTEXT_MOUNT_PATH = $mount
        WEBSITE_RUN_FROM_PACKAGE = '1'
        WEBSITE_AUTH_ENCRYPTION_KEY = $KeyHex
        FUNCTIONS_WORKER_RUNTIME = 'python'
        FUNCTIONS_WORKER_RUNTIME_VERSION = $Version
        FUNCTIONS_WORKER_PROCESS_COUNT = '1'
        AzureWebJobsSecretStorageType = 'files'
        languageWorkers__workersDirectory = $emptyWorkers
        languageWorkers__python__workerDirectory = $Worker
        languageWorkers__python__defaultExecutablePath = $Python
        AZURE_FUNCTIONS_ENVIRONMENT = 'Development'
        Logging__Console__FormatterName = 'json'
        Logging__Console__FormatterOptions__ColorBehavior = 'Disabled'
        Logging__LogLevel__Default = 'Warning'
        Logging__LogLevel__Worker = 'Debug'
        AzureFunctionsJobHost__logging__console__isEnabled = 'true'
        AzureFunctionsJobHost__logging__fileLoggingMode = 'never'
        AzureFunctionsJobHost__logging__logLevel__default = 'Warning'
        AzureFunctionsJobHost__logging__logLevel__Worker = 'Debug'
    }
    foreach ($category in @(
        'Microsoft.Azure.WebJobs.Script.Workers.Rpc.WebHostRpcWorkerChannelManager',
        'Microsoft.Azure.WebJobs.Script.Workers.Rpc.RpcFunctionInvocationDispatcher'
    )) {
        $environment["Logging__LogLevel__$category"] = 'Trace'
        $environment["AzureFunctionsJobHost__logging__logLevel__$category"] = 'Trace'
    }
    foreach ($name in @('DOTNET_ROOT', 'DOTNET_ROOT_X64')) {
        $value = [Environment]::GetEnvironmentVariable($name)
        if ($value) { $environment[$name] = $value }
    }
    if ($Interpreter.library) {
        $environment.LD_LIBRARY_PATH = Split-Path -Parent $Interpreter.library
    }
    # The Linux WebHost live environment provider does exact lookups; its
    # options binder also reads the PascalCase C# property names.
    $exact = [hashtable]::new([StringComparer]::Ordinal)
    foreach ($name in $environment.Keys) { $exact[$name] = $environment[$name] }
    $exact['languageWorkers__python__WorkerDirectory'] = $Worker
    $exact['languageWorkers__python__DefaultExecutablePath'] = $Python
    return $exact
}

function Send-ColdstartRequest(
    [Net.Http.HttpClient]$Client, [Net.Http.HttpRequestMessage]$Request,
    [string]$Name, [double]$Seconds, [switch]$Measure, [switch]$Retryable
) {
    if ($Seconds -le 0) { Stop-ColdstartSample "Deadline expired before $Name." }
    $cancel = [Threading.CancellationTokenSource]::new([timespan]::FromSeconds($Seconds))
    $response = $null
    $clock = [Diagnostics.Stopwatch]::new()
    try {
        if ($Measure) { $clock.Start() }
        $response = $Client.SendAsync($Request, [Net.Http.HttpCompletionOption]::ResponseContentRead,
            $cancel.Token).GetAwaiter().GetResult()
        $clock.Stop()
        if ($cancel.IsCancellationRequested -or ($Measure -and $clock.Elapsed.TotalSeconds -gt $Seconds)) {
            if ($Retryable) { return $null }
            Stop-ColdstartSample "$Name request timed out."
        }
        return @{
            status = [int]$response.StatusCode
            # Round each boundary once. Add the rounded decimals, not the
            # raw clocks, so the three published fixed-point strings agree.
            milliseconds = [Math]::Round(
                ([decimal]$clock.ElapsedTicks * 1000 / [Diagnostics.Stopwatch]::Frequency), 6)
        }
    } catch [ColdstartFailure] {
        throw
    } catch {
        if ($Retryable) { return $null }
        if ($cancel.IsCancellationRequested -or
            $_.Exception.GetBaseException() -is [OperationCanceledException]) {
            Stop-ColdstartSample "$Name request timed out."
        }
        Stop-ColdstartSample "$Name request failed."
    } finally {
        if ($null -ne $response) { $response.Dispose() }
        $cancel.Dispose()
    }
}

function Wait-ColdstartWarmup(
    [Net.Http.HttpClient]$Client, [uri]$Url, [Diagnostics.Process]$Supervisor,
    [Diagnostics.Stopwatch]$Clock, [double]$Deadline
) {
    while (($remaining = Get-ColdstartRemaining $Clock $Deadline) -gt 0) {
        if ($Supervisor.HasExited) { Stop-ColdstartSample 'Host exited during warmup; inspect the Host logs.' }
        $warm = [Net.Http.HttpRequestMessage]::new([Net.Http.HttpMethod]::Get, $Url)
        try {
            $result = Send-ColdstartRequest $Client $warm 'Warmup' ([Math]::Min(10, $remaining)) -Retryable
            if ($result -and $result.status -eq 200) { return }
        } finally {
            $warm.Dispose()
        }
        Start-Sleep -Seconds ([Math]::Min(0.15, (Get-ColdstartRemaining $Clock $Deadline)))
    }
    Stop-ColdstartSample 'Warmup did not return HTTP 200 before the deadline.'
}

function Write-ColdstartOutput([string]$Name, [string]$Value) {
    $escaped = $Value.Replace('%', '%AZP25').Replace("`r", '%0D').Replace("`n", '%0A')
    Write-Host "##vso[task.setvariable variable=$Name;isOutput=true]$escaped"
}
