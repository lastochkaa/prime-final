[CmdletBinding()]
param(
    [string]$ProjectDir,
    [string]$UvPath,
    [switch]$Send,
    [ValidateSet("test", "production")]
    [string]$Namespace = "test",
    [switch]$Offline,
    [switch]$Preview
)

$ErrorActionPreference = "Stop"
$exitCode = 1
try {
    if ($Send -and $Offline) {
        throw [System.ArgumentException]::new("Offline and Send cannot be combined")
    }
    if (-not $ProjectDir) {
        $ProjectDir = Split-Path -Parent $PSScriptRoot
    }
    $root = (Resolve-Path -LiteralPath $ProjectDir).ProviderPath
    if (-not (Test-Path -LiteralPath (Join-Path $root "pyproject.toml") -PathType Leaf)) {
        throw [System.ArgumentException]::new("Project directory is invalid")
    }
    if (-not $UvPath) {
        $UvPath = (Get-Command uv -CommandType Application -ErrorAction Stop).Source
    }
    $UvPath = (Resolve-Path -LiteralPath $UvPath).ProviderPath
    $arguments = @("run", "--locked", "prime", "replay")
    if ($Offline) { $arguments += "--offline" }
    if ($Send) { $arguments += @("--send", "--namespace", $Namespace) }
    if ($Preview) {
        @{
            project_dir = $root
            executable = $UvPath
            arguments = $arguments
            telegram_send = [bool]$Send
            executed = $false
        } | ConvertTo-Json
        exit 0
    }
    $logDir = Join-Path $root "logs\scheduler"
    New-Item -ItemType Directory -Force -Path $logDir | Out-Null
    $stamp = [DateTime]::UtcNow.ToString("yyyyMMddTHHmmssfff")
    $logPath = Join-Path $logDir "$stamp-$PID.log"
    "Started UTC=$([DateTime]::UtcNow.ToString('o')) send=$([bool]$Send)" |
        Out-File -FilePath $logPath -Encoding utf8
    Push-Location -LiteralPath $root
    try {
        $env:PYTHONIOENCODING = "utf-8"
        [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
        $OutputEncoding = [Console]::OutputEncoding
        # Windows PowerShell may wrap native stderr as ErrorRecord.
        $ErrorActionPreference = "Continue"
        & $UvPath @arguments 2>&1 |
            Out-File -FilePath $logPath -Append -Encoding utf8 -ErrorAction Stop
        $exitCode = $LASTEXITCODE
        $ErrorActionPreference = "Stop"
    }
    finally {
        Pop-Location
    }
    "Finished UTC=$([DateTime]::UtcNow.ToString('o')) exit_code=$exitCode" |
        Out-File -FilePath $logPath -Append -Encoding utf8
    Write-Output "Replay finished: exit_code=$exitCode log=$logPath"
}
catch {
    # Do not echo arbitrary exception messages or environment values.
    Write-Output "Replay launcher failed: $($_.Exception.GetType().Name)"
    $exitCode = 1
}
exit $exitCode
