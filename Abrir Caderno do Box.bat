@echo off
chcp 65001 >nul
title Caderno do Box
cd /d "%~dp0app"
where python >nul 2>nul
if errorlevel 1 (
  echo.
  echo  O Python nao esta instalado neste computador.
  echo  Baixe em https://www.python.org/downloads/ e marque "Add python.exe to PATH" na instalacao.
  echo.
  pause
  exit /b
)
python -c "import anthropic" >nul 2>nul
if errorlevel 1 (
  echo Preparando o programa pela primeira vez, aguarde...
  python -m pip install -q -r requirements.txt
)
python servidor.py
pause
