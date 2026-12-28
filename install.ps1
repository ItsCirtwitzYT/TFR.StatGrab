param(
    [string]$EntryName = "NanoCorp.StatGrab",
    [string]$SourceUrl = "",
    [string]$DataDir = "$env:LOCALAPPDATA\TFR",
    [string]$Version = "",
    [switch]$Silent,
    [switch]$Force
)

$pkgDir = Join-Path $DataDir "packages\NanoCorp.StatGrab"
$binDir = Join-Path $DataDir "bin"
New-Item -ItemType Directory -Force -Path $pkgDir, $binDir | Out-Null

$scriptDest = Join-Path $pkgDir "statgrab.py"
if ($SourceUrl -and (Test-Path (Join-Path $SourceUrl "statgrab.py"))) {
    Copy-Item (Join-Path $SourceUrl "statgrab.py") $scriptDest -Force
}

$shimPath = Join-Path $binDir "statgrab.cmd"
@"
@echo off
py -3 "$scriptDest" %*
"@ | Set-Content -Path $shimPath -Encoding ASCII

if (-not $Silent) {
    Write-Host "Installed $EntryName ($Version) -> $shimPath"
}
