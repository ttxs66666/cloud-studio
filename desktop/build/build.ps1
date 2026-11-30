<#
.SYNOPSIS
  Build Cloud Studio (云端工作室) Windows desktop client and optional local-backend bundle.

.EXAMPLE
  # Community build (users enter their own Cloud Studio server URL on login):
  .\desktop\build\build.ps1

.EXAMPLE
  # Pre-bound deployment build with optional PyInstaller --onedir PC-bridge backend:
  .\desktop\build\build.ps1 -Config .\config\desktop-public.json -BundleBackend -Version 3.0.0
#>
[CmdletBinding()]
param(
    [string]$Version = "3.0.0",
    [string]$Config = "",
    [string]$UpdateConfig = "",
    [string]$OutDir = "",
    [switch]$BundleBackend,
    [string]$PythonExe = "python",
    [switch]$SkipSelfTest
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$ProjectFile = Join-Path $RepoRoot "desktop\src\CloudStudio\CloudStudio.csproj"
if (-not $OutDir) {
    $OutDir = Join-Path $RepoRoot "desktop\dist\CloudStudio-$Version"
}

$BackendDir = ""
if ($BundleBackend) {
    Write-Host "==> Building pc-bridge local-backend (--onedir)..." -ForegroundColor Cyan
    $BackendScript = Join-Path $RepoRoot "pc-bridge\local-backend\build_backend.ps1"
    & $BackendScript -PythonExe $PythonExe
    $BackendDir = Join-Path $RepoRoot "pc-bridge\local-backend\dist\cloud-studio-local-backend"
    if (-not (Test-Path (Join-Path $BackendDir "cloud-studio-local-backend.exe"))) {
        throw "Local backend build did not produce cloud-studio-local-backend.exe at $BackendDir"
    }
}

$MsBuildArgs = @(
    "publish", $ProjectFile,
    "-c", "Release",
    "-o", $OutDir,
    "-p:Version=$Version"
)
if ($Config) {
    $ResolvedConfig = (Resolve-Path $Config).Path
    $MsBuildArgs += "-p:CloudStudioConfig=$ResolvedConfig"
}
if ($UpdateConfig) {
    $ResolvedUpdate = (Resolve-Path $UpdateConfig).Path
    $MsBuildArgs += "-p:CloudStudioUpdateConfig=$ResolvedUpdate"
}
if ($BackendDir) {
    $MsBuildArgs += "-p:CloudStudioBackendDir=$BackendDir"
}

Write-Host "==> Publishing CloudStudio.exe ($Version) -> $OutDir" -ForegroundColor Cyan
& dotnet @MsBuildArgs
if ($LASTEXITCODE -ne 0) { throw "dotnet publish failed with exit code $LASTEXITCODE" }

if (-not $SkipSelfTest) {
    Write-Host "==> Running offline C# self-test suite..." -ForegroundColor Cyan
    $ReportPath = Join-Path $env:TEMP ("cloud-studio-selftest-" + [Guid]::NewGuid().ToString("N") + ".json")
    try {
        $ExePath = Join-Path $OutDir "CloudStudio.exe"
        $Proc = Start-Process -FilePath $ExePath -ArgumentList "--self-test", $ReportPath -Wait -PassThru
        if ($Proc.ExitCode -ne 0) { throw "CloudStudio.exe --self-test exited with $($Proc.ExitCode)" }
        $Report = Get-Content $ReportPath -Raw | ConvertFrom-Json
        if (-not $Report.ok) { throw "Self-test report returned ok=false" }
        Write-Host "    Passed $($Report.checks.Count) offline checks (networkUsed=$($Report.networkUsed))." -ForegroundColor Green
    } finally {
        if (Test-Path $ReportPath) { Remove-Item $ReportPath -Force }
    }
}

Write-Host "==> Done! Output directory: $OutDir" -ForegroundColor Green
