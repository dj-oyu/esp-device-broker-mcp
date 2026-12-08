#requires -Version 5.1
<#
Start the resident broker (127.0.0.1:8765) and the Web Console (webui) only.
Local desktop GUI, legacy standalone Claude gateway, and legacy built-in OpenAI Tunnel
have been retired in favor of the Web Console + central mcp-gateway / mcp-node-agent.

  & 'C:\path\to\Start-BrokerStack.ps1' -Exe 'C:\path\to\esp-broker.exe' -Profile 'C:\path\to\device.local.toml' [-Url <broker url>] [-NoSerial]
#>
[CmdletBinding()]
param(
    [string]$Exe = '',
    [string]$Profile = '',
    [string]$Url = 'http://127.0.0.1:8765/mcp',
    [switch]$NoSerial,
    [string]$KeyRegistry = ''
)
$ErrorActionPreference = 'Stop'
if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
    throw 'This launcher requires Windows PowerShell 5.1 or PowerShell 7 on Windows.'
}
if ([string]::IsNullOrWhiteSpace($Exe) -or [string]::IsNullOrWhiteSpace($Profile)) {
    throw 'Both -Exe (path to esp-broker.exe) and -Profile (broker profile TOML) are required.'
}
if (!(Test-Path -LiteralPath $Exe -PathType Leaf)) { throw 'The -Exe file was not found.' }
if (!(Test-Path -LiteralPath $Profile -PathType Leaf)) { throw 'The -Profile file was not found.' }
$exePath = (Resolve-Path -LiteralPath $Exe).ProviderPath
$profilePath = (Resolve-Path -LiteralPath $Profile).ProviderPath
$profileDirectory = [IO.Path]::GetDirectoryName($profilePath)

# 1. Resident broker (127.0.0.1:8765)
$arguments = @{ Exe = $exePath; Profile = $profilePath; Url = $Url }
if ($NoSerial) { $arguments.NoSerial = $true }
if ($KeyRegistry) { $arguments.KeyRegistry = $KeyRegistry }
& (Join-Path $PSScriptRoot 'Start-Broker.ps1') @arguments

# 2. Web Console (webui)
function Quote-PowerShellLiteral([string]$Value) { return "'" + $Value.Replace("'", "''") + "'" }
function Quote-FileArgument([string]$Value) {
    if ($Value.Contains('"') -or $Value.EndsWith('\')) { throw 'Invalid file argument.' }
    return '"' + $Value + '"'
}
$helperCommand = '$ErrorActionPreference = ''Stop''; ' +
    'Get-ChildItem Env: | Where-Object { $_.Name -like ''BROKER_*'' -or $_.Name -like ''OPENAI_*'' } | ' +
    'ForEach-Object { Remove-Item -LiteralPath (''Env:'' + $_.Name) }; ' +
    '$Host.UI.RawUI.WindowTitle = ''ESP Device Broker Web Console''; ' +
    'Set-Location -LiteralPath ' + (Quote-PowerShellLiteral $profileDirectory) + '; & ' +
    (Quote-PowerShellLiteral $exePath) + ' webui --config ' + (Quote-PowerShellLiteral $profilePath) + '; ' +
    'Write-Host (''Exited (code {0}). Review messages above.'' -f $LASTEXITCODE)'
$encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($helperCommand))
$shellName = if ($PSVersionTable.PSEdition -eq 'Core') { 'pwsh.exe' } else { 'powershell.exe' }
$shellPath = Join-Path $PSHOME $shellName
$shellArguments = '-NoLogo -NoProfile -NoExit -EncodedCommand ' + $encoded
$terminal = Get-Command -Name wt.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if ($terminal) {
    [void](Start-Process -FilePath $terminal.Source -ArgumentList (
        '-w 0 new-tab --title "ESP Device Broker Web Console" --suppressApplicationTitle ' +
        '--startingDirectory ' + (Quote-FileArgument $profileDirectory) + ' ' +
        (Quote-FileArgument $shellPath) + ' ' + $shellArguments))
} else {
    [void](Start-Process -FilePath $shellPath -WorkingDirectory $profileDirectory -ArgumentList $shellArguments)
}
Write-Host 'Broker + Web Console started. Remote MCP access is handled via mcp-node-agent -> mcp-gateway.' -ForegroundColor Green
