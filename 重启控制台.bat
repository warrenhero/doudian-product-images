@echo off
title 商品图控制台重启
cd /d "%~dp0"

set "WS=%ANGE_WORKSPACE%"
if "%WS%"=="" if exist "D:\" set "WS=D:\ange_doubao_workspace"
if "%WS%"=="" set "WS=%USERPROFILE%\ange_doubao_workspace"

if not exist "%WS%\config.yaml" (
  echo 还没有安装好，请先双击 安装.bat。
  pause
  exit /b 1
)

set "PY=python"
if exist "%WS%\.venv\Scripts\python.exe" set "PY=%WS%\.venv\Scripts\python.exe"

"%PY%" scripts\restart_console.py --config "%WS%\config.yaml"
echo.
pause