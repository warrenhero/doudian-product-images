<#
.SYNOPSIS
    Install a portable Node.js for the current user (no admin, no UAC prompt).

.DESCRIPTION
    Downloads the LTS zip from a mainland mirror (npmmirror, fallback nodejs.org),
    extracts it to %LOCALAPPDATA%\product_image_node\node and prepends that folder to the
    user PATH. Exits 0 when node.exe and npm.cmd are available.
#>
param(
    [string]$Root = (Join-Path $env:LOCALAPPDATA "product_image_node"),
    [string]$FallbackVersion = "v22.11.0"
)

$ErrorActionPreference = "Stop"
$dir = Join-Path $Root "node"

function Add-Path([string]$folder) {
    $userPath = [Environment]::GetEnvironmentVariable("PATH", "User")
    if (($userPath -split ";") -notcontains $folder) {
        [Environment]::SetEnvironmentVariable("PATH", "$userPath;$folder", "User")
    }
    if (($env:PATH -split ";") -notcontains $folder) {
        $env:PATH = "$folder;$env:PATH"
    }
}

if (Test-Path (Join-Path $dir "node.exe")) {
    Add-Path $dir
    Write-Host "[i] Node is already installed: $dir"
    exit 0
}

if (Get-Command node.exe -ErrorAction SilentlyContinue) {
    Write-Host "[i] Node is already available on PATH."
    exit 0
}

$version = $null
try {
    $list = Invoke-RestMethod -Uri "https://npmmirror.com/mirrors/node/index.json" -TimeoutSec 60
    $version = ($list | Where-Object { $_.lts } | Select-Object -First 1).version
} catch {
    Write-Host "[!] Could not read the Node version list: $($_.Exception.Message)"
}
if (-not $version) { $version = $FallbackVersion }

$zipName = "node-$version-win-x64.zip"
$zip = Join-Path $env:TEMP $zipName
$urls = @(
    "https://npmmirror.com/mirrors/node/$version/$zipName",
    "https://nodejs.org/dist/$version/$zipName"
)

Remove-Item $zip -Force -ErrorAction SilentlyContinue
foreach ($url in $urls) {
    Write-Host "[i] Downloading $url"
    try {
        Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing -TimeoutSec 600
        break
    } catch {
        Write-Host "[!] Failed: $($_.Exception.Message)"
    }
}
if (-not (Test-Path $zip)) {
    Write-Host "[X] Could not download Node.js."
    exit 1
}

$tmp = Join-Path $Root "tmp"
Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
Write-Host "[i] Extracting Node $version ..."
Expand-Archive -Path $zip -DestinationPath $tmp -Force
$extracted = Get-ChildItem $tmp -Directory | Select-Object -First 1
Remove-Item $dir -Recurse -Force -ErrorAction SilentlyContinue
Move-Item $extracted.FullName $dir
Remove-Item $zip -Force -ErrorAction SilentlyContinue
Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue

if (-not (Test-Path (Join-Path $dir "node.exe"))) {
    Write-Host "[X] node.exe not found after extraction."
    exit 1
}

Add-Path $dir
Write-Host "[i] Node $version installed: $dir"
& (Join-Path $dir "npm.cmd") --version | Out-Host
exit 0
