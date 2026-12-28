#!/bin/sh
# Офис агентов отдельным окном (Linux, macOS). Нужны Python 3.9+ и Claude Code.
exec python3 "$(dirname "$0")/server.py" --window "$@"
