#requires -Version 5.1
<#
Resident (logon / Task Scheduler) supervisor for ONE broker and its Web Console.

  & 'C:\path\to\Start-BrokerService.ps1' -Exe 'C:\path\to\esp-broker.exe' -Profile 'C:\path\to\device.local.toml' [-Port 8765] [-WebUIPort 8771]

Unlike Start-Broker.ps1 / Start-BrokerStack.ps1 (interactive, one-shot, open console tabs), this
script is meant to run hidden for the whole logon session (see Install-BrokerServiceTask.ps1):

- Prints and logs who it is and which version runs: script name, script SHA-256, the git commit
  of the checkout it lives in (with -dirty), and the exe SHA-256.
- Single instance per profile. If another supervisor for the same profile, an "esp-broker serve"
  for the same profile, or a listener on -Port already exists it does NOT kill anything by
  default: on an interactive console it asks [y/N] (No after 60s); a non-interactive run
  (Task Scheduler, -NonInteractive) logs and exits with code 3.
  -Force takes over without asking (kills the existing process trees), EXCEPT while a device
  worker (flash/build/backup/restore) runs under the existing broker: that is always refused.
- Starts "serve" with fresh process-only tokens (never printed or saved; removed from this
  process environment right after the child starts), then "webui" without BROKER_* variables.
- Restarts serve/webui after -RestartDelaySeconds when they exit. The delay doubles for each
  consecutive failure up to -MaxRestartDelaySeconds and resets after a child ran for at least
  -StableSeconds, so a permanent error does not restart (and log) forever at full rate.
  After fixing a configuration error, restart the task to retry at once. Never starts a second serve
  while something else listens on -Port.
- Logs to <profile folder>\logs (or -LogDir): service-YYYYMMDD.log plus per-start child
  stdout/stderr files. Files older than 14 days are removed.

The broker does not depend on mcp-node-agent; mcp-node-agent only connects to it.
ASCII only: Windows PowerShell 5.1 and PowerShell 7 compatible.
#>
[CmdletBinding()]
param(
    [string]$Exe = '',
    [string]$Profile = '',
    [ValidateRange(1, 65535)][int]$Port = 8765,
    [ValidateRange(0, 65535)][int]$WebUIPort = 8771,
    [switch]$NoWebUI,
    [switch]$NoSerial,
    [string]$KeyRegistry = '',
    [string]$LogDir = '',
    [ValidateRange(5, 600)][int]$RestartDelaySeconds = 30,
    [ValidateRange(5, 3600)][int]$MaxRestartDelaySeconds = 900,
    [ValidateRange(5, 3600)][int]$StableSeconds = 300,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
    throw 'This launcher is for Windows PowerShell 5.1 or PowerShell 7 on Windows.'
}
if ([string]::IsNullOrWhiteSpace($Exe) -or [string]::IsNullOrWhiteSpace($Profile)) {
    throw 'Both -Exe (path to esp-broker.exe) and -Profile (broker profile TOML) are required.'
}
if (!(Test-Path -LiteralPath $Exe -PathType Leaf)) { throw 'The -Exe file was not found.' }
if (!(Test-Path -LiteralPath $Profile -PathType Leaf)) { throw 'The -Profile file was not found.' }
$exePath = (Resolve-Path -LiteralPath $Exe).ProviderPath
$profilePath = (Resolve-Path -LiteralPath $Profile).ProviderPath
$profileDirectory = [IO.Path]::GetDirectoryName($profilePath)
if ($KeyRegistry) {
    if (!(Test-Path -LiteralPath $KeyRegistry -PathType Leaf)) { throw 'The -KeyRegistry file was not found.' }
    $KeyRegistry = (Resolve-Path -LiteralPath $KeyRegistry).ProviderPath
}
if (!$LogDir) { $LogDir = Join-Path $profileDirectory 'logs' }
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$LogFile = Join-Path $LogDir ('service-{0:yyyyMMdd}.log' -f (Get-Date))
Get-ChildItem -LiteralPath $LogDir -File -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -match '^(service|serve|webui)-' -and $_.LastWriteTime -lt (Get-Date).AddDays(-14) } |
    Remove-Item -Force -ErrorAction SilentlyContinue

function Write-Log([string]$Message, [switch]$Console) {
    $line = '{0:yyyy-MM-dd HH:mm:ss} [{1}] {2}' -f (Get-Date), $PID, $Message
    try { Add-Content -LiteralPath $LogFile -Value $line -Encoding UTF8 } catch {}
    if ($Console) { Write-Host $Message }
}

# ---------------------------------------------------------------- identity banner
# .NET directly (not Get-FileHash): works even when PSModulePath is inherited from PowerShell 7.
function Get-Sha256Hex([byte[]]$Bytes) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return -join ($sha.ComputeHash($Bytes) | ForEach-Object { $_.ToString('x2') }) } finally { $sha.Dispose() }
}
function Get-ShortSha256([string]$Path) {
    try { return (Get-Sha256Hex ([IO.File]::ReadAllBytes($Path))).Substring(0, 12) } catch { return 'missing' }
}
function Get-GitRevision([string]$Directory) {
    $git = Get-Command -Name git.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (!$git) { return 'unknown(no-git)' }
    try {
        $rev = (& $git.Source -C $Directory rev-parse --short=12 HEAD 2>$null)
        if (!$rev) { return 'unknown(not-a-checkout)' }
        $dirty = (& $git.Source -C $Directory status --porcelain --untracked-files=no 2>$null)
        if ($dirty) { $rev = "$rev-dirty" }
        return [string]$rev
    } catch { return 'unknown' }
}
$ServiceName = 'esp-device-broker service (Start-BrokerService.ps1)'
$identity = 'script_sha256={0} git={1} exe_sha256={2} profile={3} port={4}' -f
    (Get-ShortSha256 $PSCommandPath), (Get-GitRevision $PSScriptRoot), (Get-ShortSha256 $exePath),
    [IO.Path]::GetFileName($profilePath), $Port
try { $Host.UI.RawUI.WindowTitle = 'esp-device-broker service' } catch {}
Write-Log "=== $ServiceName === $identity" -Console
Write-Host "  log: $LogFile"

# ---------------------------------------------------------------- process helpers
function Get-ProcessTree($All, [int]$RootId) {
    $out = @()
    $queue = New-Object System.Collections.Queue
    $queue.Enqueue($RootId)
    while ($queue.Count -gt 0) {
        $id = $queue.Dequeue()
        foreach ($child in @($All | Where-Object { $_.ParentProcessId -eq $id -and $_.ProcessId -ne $id })) {
            $out += $child
            $queue.Enqueue([int]$child.ProcessId)
        }
    }
    return $out
}
# Device work that must never be interrupted by a takeover.
$DeviceWorkerPattern = '(flash|build|backup|restore)_worker\.py|esptool'
function Test-DeviceWorkActive($All, [int]$RootId) {
    return (@(Get-ProcessTree $All $RootId | Where-Object { $_.CommandLine -match $DeviceWorkerPattern }).Count -gt 0)
}
function Test-Listener([int]$TcpPort) {
    if ($TcpPort -lt 1) { return $false }
    $client = New-Object Net.Sockets.TcpClient
    try {
        $connect = $client.BeginConnect('127.0.0.1', $TcpPort, $null, $null)
        return ($connect.AsyncWaitHandle.WaitOne(300) -and $client.Connected)
    } catch { return $false } finally { $client.Close() }
}
function Test-ConsoleInteractive {
    if (@([Environment]::GetCommandLineArgs() | Where-Object { $_ -match '^-noni' }).Count -gt 0) { return $false }
    if (![Environment]::UserInteractive) { return $false }
    try { [void][Console]::KeyAvailable; return $true } catch { return $false }
}
function Confirm-Takeover([string]$Question, [int]$TimeoutSeconds = 60) {
    if (!(Test-ConsoleInteractive)) { return $false }
    Write-Host "$Question [y/N] (No after ${TimeoutSeconds}s)"
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    try {
        while ((Get-Date) -lt $deadline) {
            if ([Console]::KeyAvailable) {
                $key = [Console]::ReadKey($true)
                Write-Host $key.KeyChar
                return ($key.KeyChar -eq 'y' -or $key.KeyChar -eq 'Y')
            }
            Start-Sleep -Milliseconds 200
        }
    } catch { return $false }
    Write-Host '(timeout -> No)'
    return $false
}

# ---------------------------------------------------------------- single-instance guard
$profileKey = (Get-Sha256Hex ([Text.Encoding]::UTF8.GetBytes($profilePath.ToLowerInvariant()))).Substring(0, 16)
$GuardMutex = New-Object Threading.Mutex($false, "Local\esp-device-broker-service-$profileKey")
$GuardOwned = $false
try { $GuardOwned = $GuardMutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $GuardOwned = $true }

function Find-ExistingInstances {
    $all = @(Get-CimInstance Win32_Process)
    $covered = @{}
    $found = @()
    $escapedProfile = [regex]::Escape($profilePath)
    foreach ($p in @($all | Where-Object {
                $_.ProcessId -ne $PID -and @('powershell.exe', 'pwsh.exe') -contains $_.Name -and
                $_.CommandLine -match 'Start-BrokerService\.ps1' -and $_.CommandLine -match $escapedProfile })) {
        $found += $p
        foreach ($c in (Get-ProcessTree $all $p.ProcessId)) { $covered[[int]$c.ProcessId] = $true }
    }
    $serve = @($all | Where-Object {
            $_.CommandLine -match '\sserve\s' -and $_.CommandLine -match $escapedProfile -and
            !$covered.ContainsKey([int]$_.ProcessId) -and $_.ProcessId -ne $PID })
    $serveIds = @{}
    foreach ($s in $serve) { $serveIds[[int]$s.ProcessId] = $true }
    foreach ($s in $serve) {
        if (!$serveIds.ContainsKey([int]$s.ParentProcessId)) {
            $found += $s
            $covered[[int]$s.ProcessId] = $true
            foreach ($c in (Get-ProcessTree $all $s.ProcessId)) { $covered[[int]$c.ProcessId] = $true }
        }
    }
    foreach ($conn in @(Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)) {
        $owner = [int]$conn.OwningProcess
        if (!$covered.ContainsKey($owner) -and @($found | Where-Object { $_.ProcessId -eq $owner }).Count -eq 0) {
            $found += @($all | Where-Object { $_.ProcessId -eq $owner })
        }
    }
    return @{ All = $all; Found = $found }
}

$scan = Find-ExistingInstances
$existing = @($scan.Found)
if ($existing.Count -gt 0 -or !$GuardOwned) {
    Write-Log "existing instance detected (lock_owned=$GuardOwned)" -Console
    if ($existing.Count -eq 0) { Write-Log '  the instance lock is held by another process' -Console }
    $busy = $false
    foreach ($e in $existing) {
        $tree = @(Get-ProcessTree $scan.All $e.ProcessId)
        $line = '  {0} pid={1} parent={2} started={3} children={4}' -f $e.Name, $e.ProcessId, $e.ParentProcessId, $e.CreationDate, $tree.Count
        if (Test-DeviceWorkActive $scan.All $e.ProcessId) { $busy = $true; $line += '  DEVICE WORK IN PROGRESS' }
        Write-Log $line -Console
    }
    if ($busy) {
        Write-Log 'not starting: device work is in progress under the existing broker; takeover refused even with -Force' -Console
        exit 5
    }
    if ($Force) {
        $go = $true
        Write-Log '-Force given: taking over'
    } else {
        $go = Confirm-Takeover 'Stop the existing instance(s) and start this one?'
    }
    if (!$go) {
        Write-Log 'not starting: existing instance kept (run with -Force to take over without asking)' -Console
        exit 3
    }
    foreach ($e in $existing) {
        & taskkill.exe /PID $e.ProcessId /T /F 2>&1 | Out-Null
        Write-Log "stopped existing process tree pid=$($e.ProcessId) ($($e.Name))" -Console
    }
    if (!$GuardOwned) {
        try { $GuardOwned = $GuardMutex.WaitOne(15000) } catch [Threading.AbandonedMutexException] { $GuardOwned = $true }
        if (!$GuardOwned) {
            Write-Log 'not starting: the instance lock is still held after takeover' -Console
            exit 4
        }
    }
    for ($i = 0; $i -lt 20 -and (Test-Listener $Port); $i++) { Start-Sleep -Milliseconds 500 }
}

# ---------------------------------------------------------------- children
function New-RunToken {
    [byte[]]$bytes = New-Object byte[] 32
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    return -join ($bytes | ForEach-Object { $_.ToString('x2') })
}
function Quote-Argument([string]$Value) {
    if ($Value.Contains('"')) { throw 'Invalid argument.' }
    if ($Value.EndsWith('\')) { $Value += '\' }
    return '"' + $Value + '"'
}
function Start-Child([string]$Kind, [string]$Arguments) {
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $p = Start-Process -FilePath $exePath -ArgumentList $Arguments -WorkingDirectory $profileDirectory -NoNewWindow -PassThru `
        -RedirectStandardOutput (Join-Path $LogDir "$Kind-$stamp.out.log") -RedirectStandardError (Join-Path $LogDir "$Kind-$stamp.err.log")
    [void]$p.Handle  # keep the handle so ExitCode is available after exit
    return $p
}
function Start-Serve {
    $arguments = '--auth-source environment serve --config ' + (Quote-Argument $profilePath) +
        $(if ($KeyRegistry) { ' --key-registry ' + (Quote-Argument $KeyRegistry) } else { '' }) +
        ' --require-auth' + $(if (!$NoSerial) { ' --enable-serial' } else { '' })
    $local = New-RunToken
    do { $remote = New-RunToken } while ($local -eq $remote)
    try {
        [Environment]::SetEnvironmentVariable('BROKER_LOCAL_TOKEN', $local, 'Process')
        [Environment]::SetEnvironmentVariable('BROKER_REMOTE_TOKEN', $remote, 'Process')
        return (Start-Child 'serve' $arguments)
    } finally {
        [Environment]::SetEnvironmentVariable('BROKER_LOCAL_TOKEN', $null, 'Process')
        [Environment]::SetEnvironmentVariable('BROKER_REMOTE_TOKEN', $null, 'Process')
        $local = $null
        $remote = $null
    }
}
function Start-WebUI {
    Get-ChildItem Env: | Where-Object { $_.Name -like 'BROKER_*' } | ForEach-Object { Remove-Item -LiteralPath ('Env:' + $_.Name) }
    return (Start-Child 'webui' ('webui --config ' + (Quote-Argument $profilePath)))
}

# Consecutive failures including this exit; a run of at least -StableSeconds starts over at 1.
function Get-FailureCount([int]$Previous, $Process) {
    if (($Process.ExitTime - $Process.StartTime).TotalSeconds -ge $StableSeconds) { return 1 }
    return ($Previous + 1)
}
function Get-RestartDelay([int]$Failures) {
    $limit = [Math]::Max($RestartDelaySeconds, $MaxRestartDelaySeconds)
    return [int][Math]::Min($limit, $RestartDelaySeconds * [Math]::Pow(2, [Math]::Min($Failures, 16) - 1))
}

$serveFailures = 0
$webuiFailures = 0
$serveProc = $null
$webuiProc = $null
$serveRetryAt = Get-Date
$webuiRetryAt = Get-Date
$foreignLogged = $false
try {
    while ($true) {
        if ($serveProc -and $serveProc.HasExited) {
            $serveFailures = Get-FailureCount $serveFailures $serveProc
            $delay = Get-RestartDelay $serveFailures
            Write-Log ('serve pid={0} exited (code {1}, consecutive {2}); restarting in {3}s' -f $serveProc.Id, $serveProc.ExitCode, $serveFailures, $delay)
            $serveProc = $null
            $serveRetryAt = (Get-Date).AddSeconds($delay)
        }
        if (!$serveProc -and (Get-Date) -ge $serveRetryAt) {
            if (Test-Listener $Port) {
                if (!$foreignLogged) { Write-Log "port $Port is used by another process; serve not started (will keep checking)" -Console; $foreignLogged = $true }
                $serveRetryAt = (Get-Date).AddSeconds($RestartDelaySeconds)
            } else {
                $foreignLogged = $false
                $serveProc = Start-Serve
                $ready = $false
                for ($i = 0; $i -lt 60 -and !$serveProc.HasExited; $i++) {
                    if (Test-Listener $Port) { $ready = $true; break }
                    Start-Sleep -Milliseconds 500
                }
                Write-Log ('serve started pid={0} listening={1}' -f $serveProc.Id, $ready) -Console
            }
        }
        if (!$NoWebUI) {
            if ($webuiProc -and $webuiProc.HasExited) {
                $webuiFailures = Get-FailureCount $webuiFailures $webuiProc
                $delay = Get-RestartDelay $webuiFailures
                Write-Log ('webui pid={0} exited (code {1}, consecutive {2}); restarting in {3}s' -f $webuiProc.Id, $webuiProc.ExitCode, $webuiFailures, $delay)
                $webuiProc = $null
                $webuiRetryAt = (Get-Date).AddSeconds($delay)
            }
            if (!$webuiProc -and $serveProc -and (Get-Date) -ge $webuiRetryAt -and (Test-Listener $Port) -and !(Test-Listener $WebUIPort)) {
                $webuiProc = Start-WebUI
                Write-Log ('webui started pid={0}' -f $webuiProc.Id) -Console
            }
        }
        Start-Sleep -Seconds 5
    }
} catch {
    Write-Log "fatal: $($_.Exception.Message)"
    throw
} finally {
    # Owned-process cleanup when this supervisor ends normally (Ctrl+C, error). A serve that is
    # running device work is left alone and reported instead.
    if ($webuiProc -and !$webuiProc.HasExited) {
        & taskkill.exe /PID $webuiProc.Id /T /F 2>&1 | Out-Null
        Write-Log "stopped own webui pid=$($webuiProc.Id)"
    }
    if ($serveProc -and !$serveProc.HasExited) {
        $all = @(Get-CimInstance Win32_Process)
        if (Test-DeviceWorkActive $all $serveProc.Id) {
            Write-Log "serve pid=$($serveProc.Id) left running: device work in progress"
        } else {
            & taskkill.exe /PID $serveProc.Id /T /F 2>&1 | Out-Null
            Write-Log "stopped own serve pid=$($serveProc.Id)"
        }
    }
    Write-Log 'exit'
}
