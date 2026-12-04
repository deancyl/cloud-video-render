# ==========================================
# cloud-video-render 专用自隔离启动脚本
# ==========================================
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvPython = Join-Path $ScriptDir ".venv\Scripts\python.exe"

Push-Location $ScriptDir
try {
    if (-not (Test-Path $VenvPython)) {
        Write-Host "[!] 检测到专属虚拟环境尚未就绪，正在就地初始化 (.venv)..." -ForegroundColor Yellow
        $pyCmd = $null
        if (Get-Command py -ErrorAction SilentlyContinue) {
            $pyCmd = "py -3"
        } elseif (Get-Command python -ErrorAction SilentlyContinue) {
            $pyCmd = "python"
        }
        if (-not $pyCmd) {
            Write-Error "[-] 系统未找到 Python 运行环境，请先安装 Python 3。"
            exit 1
        }
        Invoke-Expression "$pyCmd -m venv `"$ScriptDir\.venv`""
        if (-not (Test-Path $VenvPython)) {
            Write-Error "[-] 虚拟环境创建失败。"
            exit 1
        }
        $ReqFile = Join-Path $ScriptDir "requirements.txt"
        if (Test-Path $ReqFile) {
            & $VenvPython -m pip install -r $ReqFile
        }
    }

    $MainScript = Join-Path $ScriptDir "src\main.py"
    & $VenvPython $MainScript @args
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
