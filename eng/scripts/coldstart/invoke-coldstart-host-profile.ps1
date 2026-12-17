# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.

function New-ColdstartProfileLauncher([hashtable]$Environment, [string]$Work, [string]$Python) {
    $launcher = Join-Path $Work 'profile-python'
    $content = @'
#!/bin/sh
exec "$COLDSTART_PROFILE_PYTHON" -I -S "$COLDSTART_PROFILE_HELPER" "$@"
'@
    [IO.File]::WriteAllText($launcher, $content.Replace("`r", '') + "`n")
    [IO.File]::SetUnixFileMode($launcher, [IO.UnixFileMode]'UserRead, UserExecute')
    $Environment['COLDSTART_PROFILE_PYTHON'] = $Python
    $Environment['COLDSTART_PROFILE_HELPER'] = Join-Path $PSScriptRoot 'profile-worker.py'
    $Environment['COLDSTART_PROFILE_TRACER'] = "$PID"
    $Environment['languageWorkers__python__defaultExecutablePath'] = $launcher
    $Environment['languageWorkers__python__DefaultExecutablePath'] = $launcher
    return $launcher
}

function Start-ColdstartProfile(
    [string]$Executable, [int]$WorkerId, [string]$Work, [int]$Duration
) {
    $partial = Join-Path $Work 'worker.speedscope.partial'
    $outPath = Join-Path $Work 'py-spy.stdout.log'
    $errPath = Join-Path $Work 'py-spy.stderr.log'
    $outFile = [IO.FileStream]::new($outPath, 'CreateNew', 'Write', 'Read', 1)
    $errFile = $null
    $process = $null
    try {
        $errFile = [IO.FileStream]::new($errPath, 'CreateNew', 'Write', 'Read', 1)
        $info = [Diagnostics.ProcessStartInfo]::new($Executable)
        $info.UseShellExecute = $false
        $info.RedirectStandardOutput = $true
        $info.RedirectStandardError = $true
        foreach ($arg in @(
            'record', '--pid', "$WorkerId", '--duration', "$Duration", '--format', 'speedscope',
            '--idle', '--output', $partial
        )) { $info.ArgumentList.Add($arg) }
        $process = [Diagnostics.Process]::Start($info)
        return @{
            process = $process
            output = $outFile
            error = $errFile
            outputPath = $outPath
            errorPath = $errPath
            outputCopy = $process.StandardOutput.BaseStream.CopyToAsync($outFile)
            errorCopy = $process.StandardError.BaseStream.CopyToAsync($errFile)
            partial = $partial
            final = Join-Path $Work 'worker.speedscope.json'
        }
    } catch {
        if ($null -ne $process) {
            if (-not $process.HasExited) { $process.Kill() }
            $process.Dispose()
        }
        $outFile.Dispose()
        if ($null -ne $errFile) { $errFile.Dispose() }
        Stop-ColdstartSample 'Could not start py-spy.'
    }
}

function Wait-ColdstartProfileAttach([hashtable]$Profile, [Diagnostics.Stopwatch]$Clock, [double]$Deadline) {
    while ((Get-ColdstartRemaining $Clock $Deadline) -gt 0) {
        if ($Profile.process.HasExited) { break }
        # py-spy prints this only after opening the target and starting sampling.
        if (Select-String -LiteralPath $Profile.outputPath, $Profile.errorPath `
            -Pattern 'Sampling process \d+ times a second' -Quiet) { return }
        Start-Sleep -Seconds ([Math]::Min(0.05, (Get-ColdstartRemaining $Clock $Deadline)))
    }
    if ($Profile.process.HasExited) {
        $null = $Profile.outputCopy.GetAwaiter().GetResult()
        $null = $Profile.errorCopy.GetAwaiter().GetResult()
        if (Select-String -LiteralPath $Profile.outputPath, $Profile.errorPath `
            -Pattern 'permission denied|operation not permitted' -Quiet) {
            Stop-ColdstartSample 'Linux denied py-spy access to the worker; check the agent ptrace policy.'
        }
        Stop-ColdstartSample "py-spy exited before attaching (exit code $($Profile.process.ExitCode))."
    }
    Stop-ColdstartSample 'py-spy did not attach before the deadline.'
}

function Complete-ColdstartProfile([hashtable]$Profile, [Diagnostics.Stopwatch]$Clock, [double]$Deadline) {
    $remaining = Get-ColdstartRemaining $Clock $Deadline
    if ($remaining -le 0 -or -not $Profile.process.WaitForExit([int][Math]::Ceiling($remaining * 1000))) {
        Stop-ColdstartSample 'py-spy did not finish in the collection deadline.'
    }
    $null = $Profile.outputCopy.GetAwaiter().GetResult()
    $null = $Profile.errorCopy.GetAwaiter().GetResult()
    if ($Profile.process.ExitCode -ne 0 -or (Select-String `
        -LiteralPath $Profile.outputPath, $Profile.errorPath -Pattern '^\s*Error:|Permission denied' -Quiet)) {
        Stop-ColdstartSample 'py-spy collection failed; inspect the py-spy logs.'
    }
    $file = Get-Item -LiteralPath $Profile.partial -ErrorAction SilentlyContinue
    if ($null -eq $file -or $file.Length -le 0 -or $file.Length -gt 64MB) {
        Stop-ColdstartSample 'py-spy did not produce a nonempty, bounded profile file.'
    }
    try {
        $trace = Get-Content -LiteralPath $Profile.partial -Raw | ConvertFrom-Json -AsHashtable -Depth 100
        $samples = @($trace.profiles | Where-Object { $_.type -eq 'sampled' -and $_.samples.Count -gt 0 })
        if ($trace['$schema'] -ne 'https://www.speedscope.app/file-format-schema.json' -or $samples.Count -eq 0) {
            Stop-ColdstartSample 'py-spy did not produce a sampled speedscope profile.'
        }
    } catch {
        Stop-ColdstartSample 'py-spy did not produce a sampled speedscope profile.'
    }
    if ((Get-ColdstartRemaining $Clock $Deadline) -le 0) {
        Stop-ColdstartSample 'py-spy collection exceeded the overall deadline.'
    }
    [IO.File]::Move($Profile.partial, $Profile.final)
    return $Profile.final
}

function Close-ColdstartProfile([hashtable]$Profile) {
    try {
        if (-not $Profile.process.HasExited) { $Profile.process.Kill() }
        $null = $Profile.process.WaitForExit(2000)
    } catch [InvalidOperationException] {
        if (-not $Profile.process.HasExited) { throw }
    } finally {
        $Profile.process.Dispose()
        $Profile.output.Dispose()
        $Profile.error.Dispose()
        Remove-Item -LiteralPath $Profile.partial -ErrorAction SilentlyContinue
    }
}
