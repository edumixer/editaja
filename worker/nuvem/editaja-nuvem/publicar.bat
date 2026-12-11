@echo off
chcp 65001 >nul
cd /d "%~dp0"
REM Publica o editor no Modal SÓ se todos os testes passarem (regras fixas + casos reais).
set PY=python
if exist ".venv\Scripts\python.exe" set PY=.venv\Scripts\python.exe
echo Rodando os testes antes de publicar...
%PY% testes\rodar_todos.py
if errorlevel 1 (
  echo.
  echo ATENCAO: algum teste falhou. NADA foi publicado.
  pause
  exit /b 1
)
echo.
echo Testes OK. Publicando no Modal...
%PY% -m modal deploy modal_app.py
pause
