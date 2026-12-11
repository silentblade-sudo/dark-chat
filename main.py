"""Точка входа для облака (Render / Railway): `uvicorn main:app --host 0.0.0.0 --port $PORT`.

Само приложение — server/main.py. Локально по-прежнему: python run.py (или start-background.ps1).
"""
from server.main import app  # noqa: F401
