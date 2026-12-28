@echo off
rem Agent Office in its own window (Windows). Needs Python 3.9+ and Claude Code.
where py >nul 2>nul && (py -3 "%~dp0server.py" --window %*) || (python "%~dp0server.py" --window %*)
