<#
.SYNOPSIS
    Build the Cloud Studio Windows PC Bridge local backend as a PyInstaller --onedir bundle.
.DESCRIPTION
    Uses --onedir (not --onefile) so Windows endpoint protection does not block
    runtime self-extraction of native Python/OpenSSL DLLs.
#>
param(
    [string]$Python = "python",
    [string]$OutDir = "$PSScriptRoot\dist"
)
$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path "$PSScriptRoot\..\..").Path
$RelayDir = Join-Path $RepoRoot "pc-bridge\relay"
$AppDir = Join-Path $PSScriptRoot "app"
$BuildDir = Join-Path $PSScriptRoot "build"

& $Python -m PyInstaller `
    --noconfirm `
    --clean `
    --onedir `
    --console `
    --name "cloud-studio-local-backend" `
    --distpath $OutDir `
    --workpath $BuildDir `
    --paths $AppDir `
    --paths $RelayDir `
    --add-data "$AppDir\vendor;vendor" `
    --hidden-import aiohttp `
    --hidden-import qrcode `
    --hidden-import PIL `
    --hidden-import client_transport `
    --hidden-import common `
    "$AppDir\backend.py"

if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE"
}
Write-Host "Built local backend bundle at: $(Join-Path $OutDir 'cloud-studio-local-backend')"
