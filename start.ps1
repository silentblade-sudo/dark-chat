# DARK чат — запуск одной командой (Windows PowerShell)
# Создаёт виртуальное окружение, ставит зависимости, копирует .env и запускает сервер.
$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

if (-not (Test-Path ".venv")) {
    Write-Host "Создаю виртуальное окружение .venv ..." -ForegroundColor DarkRed
    python -m venv .venv
}

$py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"

Write-Host "Проверяю зависимости ..." -ForegroundColor DarkRed
& $py -m pip install --disable-pip-version-check -q -r requirements.txt

if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "Создан .env из .env.example" -ForegroundColor DarkRed
}

& $py run.py
