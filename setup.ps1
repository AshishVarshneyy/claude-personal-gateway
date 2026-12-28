# Windows setup: venv + LiteLLM, .env with a random gateway key, Claude Code settings.
# Run from PowerShell:  powershell -ExecutionPolicy Bypass -File .\setup.ps1
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

function Invoke-Checked {
    param([string]$Exe, [string[]]$Arguments)
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Command failed ($LASTEXITCODE): $Exe $($Arguments -join ' ')" }
}

# Prefer the Python launcher (py -3); fall back to python on PATH.
if (Get-Command py -ErrorAction SilentlyContinue) { $py = "py"; $pyArgs = @("-3") }
elseif (Get-Command python -ErrorAction SilentlyContinue) { $py = "python"; $pyArgs = @() }
else { throw "Python 3.10+ not found. Install it from https://www.python.org/downloads/ (tick 'Add to PATH')." }

& $py @pyArgs -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"
if ($LASTEXITCODE -ne 0) { throw "Python 3.10+ is required (3.12 recommended)." }

if (-not (Test-Path .venv)) { Invoke-Checked $py ($pyArgs + @("-m", "venv", ".venv")) }
$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
Invoke-Checked $venvPy @("-m", "pip", "install", "--upgrade", "pip")
Invoke-Checked $venvPy @("-m", "pip", "install", "-r", "requirements.txt")
Invoke-Checked $venvPy (@("configure.py") + $args)

Write-Host ""
Write-Host "Done. Add your API keys to .env, then run .\start.ps1"
