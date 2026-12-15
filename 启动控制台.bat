@echo off
title 启动商品图控制台
cd /d "%~dp0"

set "WS=%ANGE_WORKSPACE%"
if "%WS%"=="" if exist "D:\" set "WS=D:\ange_doubao_workspace"
if "%WS%"=="" set "WS=%USERPROFILE%\ange_doubao_workspace"

if not exist "%WS%\config.yaml" (
  echo 你还没有安装好，请先双击「安装.bat」。
  pause
  exit /b 1
)

set "PY=python"
if exist "%WS%\.venv\Scripts\python.exe" set "PY=%WS%\.venv\Scripts\python.exe"

"%PY%" scripts\start_console.py --config "%WS%\config.yaml"
if errorlevel 1 (
  echo.
  pause
  exit /b 1
)
echo.
echo 控制台在后台运行，这个窗口可以关闭；以后点右下角托盘图标（抖店商品图控制台）即可重新打开。
timeout /t 5 >nul
exit /b 0