# 安全释放云端 Colab 算力会话
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvPython = Join-Path $ScriptDir ".venv\Scripts\python.exe"

Push-Location $ScriptDir
try {
    if (Test-Path $VenvPython) {
        & $VenvPython (Join-Path $ScriptDir "src\main.py") stop @args
        exit $LASTEXITCODE
    }
    Write-Warning "未检测到 .venv，无需停止。"
} finally {
    Pop-Location
}
