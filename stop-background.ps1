# DARK чат — остановка фонового сервера (процесс pythonw.exe/python.exe, запущенный из этого проекта).
$root = $PSScriptRoot
$procs = Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe' OR Name = 'python.exe'" |
    Where-Object { $_.CommandLine -like "*run.py*" -and $_.ExecutablePath -like "$root*" }

if (-not $procs) { Write-Host "Фоновый сервер DARK чат не найден."; exit 0 }
$procs | ForEach-Object { Stop-Process -Id $_.ProcessId -Force; Write-Host "Остановлен PID $($_.ProcessId)" }
