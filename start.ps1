# Start LiteLLM + the gateway in this window. Ctrl+C stops both.
# Run from PowerShell:  powershell -ExecutionPolicy Bypass -File .\start.ps1
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) { throw "Run .\setup.ps1 first." }
& $venvPy gateway.py @args
exit $LASTEXITCODE
