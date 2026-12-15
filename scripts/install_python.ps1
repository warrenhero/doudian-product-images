<#
.SYNOPSIS
    Download and install Python for the current user (no admin, no UAC prompt).

.DESCRIPTION
    Tries mainland mirrors first, then python.org. Runs the official installer
    with /quiet so no GUI window waits for user input.

.PARAMETER Version
    Python version to install. Default 3.11.9.
#>
param(
    [string]$Version = "3.11.9"
)

$ErrorActionPreference = "Stop"

$file = "python-$Version-amd64.exe"
$dest = Join-Path $env:TEMP $file
$urls = @(
    "https://mirrors.huaweicloud.com/python/$Version/$file",
    "https://registry.npmmirror.com/-/binary/python/$Version/$file",
    "https://www.python.org/ftp/python/$Version/$file"
)

Remove-Item $dest -Force -ErrorAction SilentlyContinue
foreach ($url in $urls) {
    Write-Host "[i] Downloading $url"
    try {
        Invoke-WebRequest -Uri $url -OutFile $dest -UseBasicParsing -TimeoutSec 300
        break
    } catch {
        Write-Host "[!] Failed: $($_.Exception.Message)"
    }
}

if (-not (Test-Path $dest)) {
    Write-Host "[X] Could not download the Python installer."
    exit 1
}

Write-Host "[i] Installing Python $Version for the current user (quiet) ..."
$proc = Start-Process -FilePath $dest -Wait -PassThru -ArgumentList @(
    "/quiet", "InstallAllUsers=0", "PrependPath=1", "Include_test=0", "Include_launcher=1"
)
Remove-Item $dest -Force -ErrorAction SilentlyContinue

if ($proc.ExitCode -ne 0) {
    Write-Host "[X] Python installer exited with code $($proc.ExitCode)."
    exit $proc.ExitCode
}

Write-Host "[i] Python $Version installed."
exit 0
