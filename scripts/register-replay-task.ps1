[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$TaskName = "PRIME Historical Replay",
    [ValidatePattern("^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]
    [string]$AtTime = "09:00",
    [string]$UvPath,
    [switch]$Send,
    [ValidateSet("test", "production")]
    [string]$Namespace = "test",
    [switch]$Offline
)

$ErrorActionPreference = "Stop"
if ($Send -and $Offline) {
    throw "Offline and Send cannot be combined"
}
$root = Split-Path -Parent $PSScriptRoot
$runner = Join-Path $PSScriptRoot "run-replay.ps1"
if (-not $UvPath) {
    $UvPath = (Get-Command uv -CommandType Application -ErrorAction Stop).Source
}
$UvPath = (Resolve-Path -LiteralPath $UvPath).ProviderPath
$powershell = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
# Quotes cannot occur in Windows file names. Reject rather than interpolate them.
foreach ($path in @($root, $runner, $UvPath)) {
    if ($path.Contains('"')) { throw "Unsupported quote in path" }
}
$arguments = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}" -ProjectDir "{1}" -UvPath "{2}"' -f $runner, $root, $UvPath
if ($Offline) { $arguments += " -Offline" }
if ($Send) { $arguments += " -Send -Namespace $Namespace" }

if ($PSCmdlet.ShouldProcess(
    "$TaskName at $AtTime (local time), Telegram=$([bool]$Send)",
    "Register daily task; existing task will not be overwritten"
)) {
    $existing = Get-ScheduledTask -TaskName $TaskName -TaskPath "\" -ErrorAction SilentlyContinue
    if ($existing) {
        throw "Task already exists. Disable and review it before registering a replacement."
    }
    $action = New-ScheduledTaskAction -Execute $powershell -Argument $arguments -WorkingDirectory $root
    $trigger = New-ScheduledTaskTrigger -Daily -At ([DateTime]::ParseExact(
        $AtTime, "HH:mm", [System.Globalization.CultureInfo]::InvariantCulture
    ))
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
        -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 30) `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    $principal = New-ScheduledTaskPrincipal `
        -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) `
        -LogonType Interactive -RunLevel Limited
    $task = New-ScheduledTask -Action $action -Trigger $trigger -Settings $settings `
        -Principal $principal -Description "One PRIME historical report per invocation; local SQLite cursor."
    Register-ScheduledTask -TaskName $TaskName -TaskPath "\" -InputObject $task -ErrorAction Stop
}
