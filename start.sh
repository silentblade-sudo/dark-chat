#!/usr/bin/env bash
# DARK чат — запуск одной командой (Linux / macOS)
set -e
cd "$(dirname "$0")"

[ -d .venv ] || python3 -m venv .venv
./.venv/bin/python -m pip install --disable-pip-version-check -q -r requirements.txt
[ -f .env ] || cp .env.example .env

exec ./.venv/bin/python run.py
