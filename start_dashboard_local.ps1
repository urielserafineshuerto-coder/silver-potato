$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Test-Path ".\.venv\Scripts\python.exe")) {
    Write-Host "[Northline 2.0] Creating virtual environment and installing dependencies..."
    python -m venv .venv
    & ".\.venv\Scripts\python.exe" -m pip install -r requirements.txt
}

Write-Host "[Northline 2.0] Starting dashboard on http://127.0.0.1:8501 (localhost-only)..."
& ".\.venv\Scripts\streamlit.exe" run streamlit_app.py --server.address=127.0.0.1 --server.port=8501
