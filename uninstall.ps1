param(
    [string]$EntryName = "NanoCorp.StatGrab",
    [string]$DataDir = "$env:LOCALAPPDATA\TFR",
    [switch]$Purge,
    [switch]$Silent
)

$pkgDir = Join-Path $DataDir "packages\NanoCorp.StatGrab"
$shimPath = Join-Path $DataDir "bin\statgrab.cmd"

if (Test-Path $shimPath) { Remove-Item $shimPath -Force }
if (Test-Path $pkgDir) { Remove-Item $pkgDir -Recurse -Force }

if (-not $Silent) {
    Write-Host "Uninstalled $EntryName"
}
