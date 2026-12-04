@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"

if not exist "Relatórios\logs" mkdir "Relatórios\logs"

for /f %%i in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd_HH-mm"') do set TS=%%i
set LOGFILE=Relatórios\logs\execucao_%TS%.log

"C:\Users\user\AppData\Local\Programs\Python\Python313\python.exe" -u gerar_relatorio_quinzenal.py --oficial > "%LOGFILE%" 2>&1
exit /b %ERRORLEVEL%
