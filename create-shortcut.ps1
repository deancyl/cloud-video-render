# Create zero-console desktop and local shortcuts pointing to wscript.exe run-gui.vbs
param(
    [switch]$AlsoDesktop
)

$ErrorActionPreference = "Stop"
$ScriptDir = (Resolve-Path $PSScriptRoot).Path
$VbsPath = Join-Path $ScriptDir "run-gui.vbs"
$IcoPath = Join-Path $ScriptDir "assets\logo.ico"

if (-not (Test-Path $VbsPath)) {
    throw "Missing launcher script: $VbsPath"
}

$WshShell = New-Object -ComObject WScript.Shell

function New-AppShortcut([string]$LnkPath) {
    $sc = $WshShell.CreateShortcut($LnkPath)
    $sc.TargetPath = "$env:SystemRoot\System32\wscript.exe"
    $sc.Arguments = "`"$VbsPath`""
    $sc.WorkingDirectory = $ScriptDir
    $sc.Description = "Cloud Video Render Studio - Colab 离线脱钩视频渲染桌面端"
    if (Test-Path $IcoPath) {
        $sc.IconLocation = "$IcoPath,0"
    } else {
        $sc.IconLocation = "$env:SystemRoot\System32\shell32.dll,115"
    }
    $sc.Save()
    Write-Host "[+] Created shortcut: $LnkPath" -ForegroundColor Green
}

Push-Location $ScriptDir
try {
    New-AppShortcut (Join-Path $ScriptDir "启动 Cloud Video Render Studio.lnk")
    if ($AlsoDesktop) {
        $DesktopDir = [Environment]::GetFolderPath("Desktop")
        New-AppShortcut (Join-Path $DesktopDir "Cloud Video Render Studio.lnk")
    }
} finally {
    Pop-Location
}
