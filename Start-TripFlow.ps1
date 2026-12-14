param(
    [ValidateRange(1, 65535)]
    [int]$Port = 8014
)

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$tripflowPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $tripflowPython)) {
    throw '找不到 .venv，请先安装 backend/requirements.txt。'
}
& $tripflowPython -X utf8 -m uvicorn backend.app.main:app --host 127.0.0.1 --port $Port --workers 1 --loop asyncio:SelectorEventLoop
exit $LASTEXITCODE