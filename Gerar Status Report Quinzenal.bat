@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
echo ====================================================================
echo   Gerando Status Report Quinzenal (Projetos de Implantacao)
echo ====================================================================
echo.
cd /d "%~dp0"
"C:\Users\user\AppData\Local\Programs\Python\Python313\python.exe" -u gerar_relatorio_quinzenal.py
echo.
if %ERRORLEVEL% EQU 0 (
    echo Relatorio gerado com sucesso na pasta Relatorios!
    explorer "Relatórios"
) else (
    echo Ocorreu um erro durante a geracao do relatorio. Verifique as mensagens acima.
)
echo.
pause
