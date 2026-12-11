"""Точка входа: python run.py — запускает сервер DARK чат с HOST/PORT из .env.

Под pythonw.exe (фоновый запуск без окна) консоли нет, поэтому весь вывод
сервера пишется в data/server.log.
"""
import os
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

if sys.stdout is None or sys.stderr is None:  # pythonw.exe
    log_dir = ROOT / "data"
    log_dir.mkdir(exist_ok=True)
    log_file = open(log_dir / "server.log", "a", encoding="utf-8", buffering=1)
    sys.stdout = log_file
    sys.stderr = log_file

import uvicorn  # noqa: E402

from server import config  # noqa: E402


def lan_ip() -> str:
    """IPv4-адрес этого ПК в домашней сети (маршрут по умолчанию)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.168.0.1", 80))  # пакеты не отправляются, только выбор интерфейса
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


if __name__ == "__main__":
    print(f"\n  ☠  DARK чат  →  http://localhost:{config.PORT}")
    if config.HOST == "0.0.0.0":
        print(f"     в домашней сети  →  http://{lan_ip()}:{config.PORT}")
    print(flush=True)
    uvicorn.run("server.main:app", host=config.HOST, port=config.PORT, reload=config.RELOAD,
                log_level="info", use_colors=False)
