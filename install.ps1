<#
.SYNOPSIS
    One-click installer and updater for the cloud-video-render Antigravity plugin.
.DESCRIPTION
    Ensures isolated .venv under tools/cloud-video-render/.venv, initializes config/config.json
    from config/config.example.json when missing, syncs plugin metadata, assets, README, and skills
    to ~/.gemini/config/plugins/cloud-video-render/, and optionally runs the doctor check.
#>
[CmdletBinding()]
param(
    [string]$TargetDir = (Join-Path $env:USERPROFILE ".gemini\config\plugins\cloud-video-render"),
    [switch]$SkipDoctor
)

$ErrorActionPreference = "Stop"
$SourceDir = (Resolve-Path $PSScriptRoot).Path

function Find-PythonExe {
    $pyCmd = Get-Command py -ErrorAction SilentlyContinue
    if ($pyCmd) {
        $probe = & py -3 -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $probe -and (Test-Path $probe.Trim())) {
            return $probe.Trim()
        }
    }
    foreach ($cmdName in @("python", "python3")) {
        $cmd = Get-Command $cmdName -ErrorAction SilentlyContinue
        if ($cmd) {
            return $cmd.Source
        }
    }
    throw "Python 3.11+ is required, but no Python interpreter was found."
}

Push-Location $SourceDir
try {
    $VenvDir = Join-Path $SourceDir ".venv"
    $VenvPy = Join-Path $VenvDir "Scripts\python.exe"

    if (-not (Test-Path $VenvPy)) {
        $SysPy = Find-PythonExe
        Write-Host "[*] Creating isolated virtual environment using: $SysPy" -ForegroundColor Cyan
        & $SysPy -m venv $VenvDir
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $VenvPy)) {
            throw "Failed creating virtual environment at $VenvDir"
        }
    }

    $prevErr = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    & $VenvPy -c "import google.auth, requests, numpy, PIL, cv2, fastapi, uvicorn, pystray" 2>&1 | Out-Null
    $depsOk = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = $prevErr
    if (-not $depsOk) {
        Write-Host "[*] Installing isolated Python dependencies..." -ForegroundColor Yellow
        & $VenvPy -m pip install -r (Join-Path $SourceDir "requirements.txt")
        if ($LASTEXITCODE -ne 0) {
            throw "Failed installing requirements.txt"
        }
    } else {
        Write-Host "[+] Isolated .venv dependencies already satisfied." -ForegroundColor Green
    }

    $LocalConfig = Join-Path $SourceDir "config\config.json"
    $ExampleConfig = Join-Path $SourceDir "config\config.example.json"
    if (-not (Test-Path $LocalConfig) -and (Test-Path $ExampleConfig)) {
        Copy-Item -Path $ExampleConfig -Destination $LocalConfig -Force
        Write-Host "[+] Initialized config/config.json from config.example.json." -ForegroundColor Green
    }

    Write-Host "[*] Syncing plugin bundle to $TargetDir ..." -ForegroundColor Cyan
    New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null

    foreach ($dirName in @("assets", "skills")) {
        $dstSub = Join-Path $TargetDir $dirName
        if (Test-Path $dstSub) {
            Remove-Item -Path $dstSub -Recurse -Force
        }
    }

    foreach ($item in @("plugin.json", "README.md", "assets", "skills")) {
        $srcItem = Join-Path $SourceDir $item
        $dstItem = Join-Path $TargetDir $item
        if (Test-Path $srcItem) {
            if (Test-Path $srcItem -PathType Container) {
                New-Item -ItemType Directory -Path $dstItem -Force | Out-Null
                Copy-Item -Path (Join-Path $srcItem "*") -Destination $dstItem -Recurse -Force
            } else {
                Copy-Item -Path $srcItem -Destination $dstItem -Force
            }
        }
    }

    Write-Host "[+] Plugin synced to $TargetDir" -ForegroundColor Green

    if (-not $SkipDoctor) {
        Write-Host "[*] Running doctor check..." -ForegroundColor Cyan
        & (Join-Path $SourceDir "run.ps1") doctor
        if ($LASTEXITCODE -ne 0) {
            throw "Doctor check failed with exit code $LASTEXITCODE"
        }
    }
} finally {
    Pop-Location
}
