#!/usr/bin/env bash
# Arranca el bot dentro de Debian. Lo llama `pagomovil start` (scripts/start_termux.sh).
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
umask 077
export BANESCO_HEADLESS=true PYTHONUNBUFFERED=1 PYTHONPATH="$PWD/src"
exec .venv/bin/python -m pagomovil.main
