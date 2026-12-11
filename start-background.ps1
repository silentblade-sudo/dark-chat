# DARK чат — тихий фоновый запуск (без окна терминала).
# Сервер работает через .venv\Scripts\pythonw.exe run.py, лог: data\server.log
# Остановка: .\stop-background.ps1
$root = $PSScriptRoot
$pythonw = Join-Path $root ".venv\Scripts\pythonw.exe"

if (-not (Test-Path $pythonw)) {
    Write-Host "Нет $pythonw — сначала выполните start.ps1 (создаст .venv и поставит зависимости)." -ForegroundColor Red
    exit 1
}

$port = 8000
$envFile = Join-Path $root ".env"
if (Test-Path $envFile) {
    $line = Select-String -Path $envFile -Pattern '^\s*PORT\s*=\s*(\d+)' | Select-Object -First 1
    if ($line) { $port = [int]$line.Matches[0].Groups[1].Value }
}

if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) {
    Write-Host "DARK чат уже запущен на порту $port."
    exit 0
}

Start-Process -FilePath $pythonw -ArgumentList "run.py" -WorkingDirectory $root -WindowStyle Hidden
Write-Host "DARK чат запущен в фоне: http://localhost:$port"
