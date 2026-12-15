@echo off
cd /d "%~dp0"
where py >nul 2>nul && (py servidor.py & goto :fim)
where python >nul 2>nul && (python servidor.py & goto :fim)
echo Python nao encontrado. Instale em https://www.python.org/downloads/ (marque "Add python.exe to PATH").
:fim
pause
