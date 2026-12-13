#requires -Version 5.1
<#
Register (or remove) Start-BrokerService.ps1 as a per-user logon Scheduled Task.

  & '.\Install-BrokerServiceTask.ps1' -Exe 'C:\path\to\esp-broker.exe' -Profile 'C:\path\to\device.local.toml' [-Port 8765] [-WebUIPort 8771] [-TaskName EspDeviceBroker] [-Start]
  & '.\Install-BrokerServiceTask.ps1' -Uninstall [-TaskName EspDeviceBroker]

- Trigger: at logon of the current user (interactive token, limited rights), so USB/serial work
  runs in the user session. No credentials are stored in the task.
- No window: the action is "conhost.exe --headless powershell.exe -NonInteractive ...". With
  Windows Terminal as the default terminal, "-WindowStyle Hidden" alone still leaves a window.
- -NonInteractive makes the supervisor exit (code 3) instead of prompting when a broker for the
  same profile already runs; nothing is killed. The task never passes -Force.
- MultipleInstances IgnoreNew; no execution time limit; restart on failure every minute.
- The task points at Start-BrokerService.ps1 next to this script (keep this checkout in place).
- Replacing an existing task that was created elevated needs an elevated prompt.
- -Start also starts the task now. It does not stop a running broker: if one is already running
  for the profile, the new supervisor logs that and exits.
ASCII only: Windows PowerShell 5.1 and PowerShell 7 compatible.
#>
[CmdletBinding()]
param(
    [string]$TaskName = 'EspDeviceBroker',
    [string]$Exe = '',
    [string]$Profile = '',
    [ValidateRange(1, 65535)][int]$Port = 8765,
    [ValidateRange(0, 65535)][int]$WebUIPort = 8771,
    [switch]$NoWebUI,
    [switch]$NoSerial,
    [string]$KeyRegistry = '',
    [string]$LogDir = '',
    [switch]$Start,
    [switch]$Uninstall
)

$ErrorActionPreference = 'Stop'

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed Scheduled Task '$TaskName' (a running broker, if any, was left running)." -ForegroundColor Yellow
    return
}
if ([string]::IsNullOrWhiteSpace($Exe) -or [string]::IsNullOrWhiteSpace($Profile)) {
    throw 'Both -Exe (path to esp-broker.exe) and -Profile (broker profile TOML) are required.'
}
if (!(Test-Path -LiteralPath $Exe -PathType Leaf)) { throw 'The -Exe file was not found.' }
if (!(Test-Path -LiteralPath $Profile -PathType Leaf)) { throw 'The -Profile file was not found.' }
$exePath = (Resolve-Path -LiteralPath $Exe).ProviderPath
$profilePath = (Resolve-Path -LiteralPath $Profile).ProviderPath
$service = Join-Path $PSScriptRoot 'Start-BrokerService.ps1'
if (!(Test-Path -LiteralPath $service -PathType Leaf)) { throw 'Start-BrokerService.ps1 was not found next to this script.' }

function Quote-Argument([string]$Value) {
    if ($Value.Contains('"')) { throw 'Invalid argument.' }
    if ($Value.EndsWith('\')) { $Value += '\' }
    return '"' + $Value + '"'
}
$powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$conhost = Join-Path $env:SystemRoot 'System32\conhost.exe'
$arguments = '--headless ' + (Quote-Argument $powershell) +
    ' -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File ' + (Quote-Argument $service) +
    ' -Exe ' + (Quote-Argument $exePath) + ' -Profile ' + (Quote-Argument $profilePath) +
    " -Port $Port -WebUIPort $WebUIPort"
if ($NoWebUI) { $arguments += ' -NoWebUI' }
if ($NoSerial) { $arguments += ' -NoSerial' }
if ($KeyRegistry) { $arguments += ' -KeyRegistry ' + (Quote-Argument (Resolve-Path -LiteralPath $KeyRegistry).ProviderPath) }
if ($LogDir) { $arguments += ' -LogDir ' + (Quote-Argument $LogDir) }

$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $conhost -Argument $arguments -WorkingDirectory ([IO.Path]::GetDirectoryName($profilePath))
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings `
    -Description 'esp-device-broker resident broker + Web Console (Start-BrokerService.ps1). Independent of mcp-node-agent.' -Force | Out-Null
Write-Host "Registered Scheduled Task '$TaskName' (at logon, no window)." -ForegroundColor Green
Write-Host "  $conhost $arguments"
if ($Start) {
    Start-ScheduledTask -TaskName $TaskName
    Write-Host "Started '$TaskName'. Log: $(if ($LogDir) { $LogDir } else { Join-Path ([IO.Path]::GetDirectoryName($profilePath)) 'logs' })"
}
