# DARK чат — добавить в автозагрузку текущего пользователя (shell:startup).
# Создаёт ярлык «DARK-chat.lnk», который при входе в Windows запускает
# .venv\Scripts\pythonw.exe run.py в фоне без окна.
# Удалить из автозагрузки: .\install-autostart.ps1 -Remove
param([switch]$Remove)
$ErrorActionPreference = 'Stop'

$root = $PSScriptRoot
$startup = [Environment]::GetFolderPath('Startup')
$lnk = Join-Path $startup "DARK-chat.lnk"  # латиница: WScript.Shell не сохраняет ярлыки с кириллицей в имени

if ($Remove) {
    if (Test-Path $lnk) { Remove-Item $lnk; Write-Host "Убрано из автозагрузки: $lnk" }
    else { Write-Host "Ярлыка в автозагрузке нет." }
    exit 0
}

$pythonw = Join-Path $root ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $pythonw)) {
    Write-Host "Нет $pythonw — сначала выполните start.ps1." -ForegroundColor Red
    exit 1
}

$shell = New-Object -ComObject WScript.Shell
$sc = $shell.CreateShortcut($lnk)
$sc.TargetPath = $pythonw
$sc.Arguments = "run.py"
$sc.WorkingDirectory = $root
$sc.WindowStyle = 7  # свёрнуто (у pythonw окна нет вовсе)
$sc.Description = "DARK чат — фоновый сервер"
$sc.Save()
Write-Host "Добавлено в автозагрузку: $lnk"
