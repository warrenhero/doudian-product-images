@echo off
setlocal
title 商品图程序安装
cd /d "%~dp0"

echo ==========================================
echo   抖店商品图自动处理 - 一键安装
echo ==========================================
echo.

set "WS=%ANGE_WORKSPACE%"
if "%WS%"=="" if exist "D:\" set "WS=D:\ange_doubao_workspace"
if "%WS%"=="" set "WS=%USERPROFILE%\ange_doubao_workspace"

call :find_python
if not defined PY (
  echo [i] 没有找到可用的 Python，先尝试从国内镜像静默安装 Python 3.11 ...
  powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\install_python.ps1"
  call :find_python
)
if not defined PY (
  echo [i] 镜像安装未成功，再尝试 winget（只用 winget 源，避开 Microsoft Store 弹窗）...
  winget install -e --id Python.Python.3.11 --source winget --scope user --silent --disable-interactivity ^
    --accept-package-agreements --accept-source-agreements
  call :find_python
)
if not defined PY (
  echo [X] 仍然没有找到可运行的 Python。
  echo     请手动安装 Python 3.10 或更高版本（安装时勾选 Add Python to PATH），
  echo     装好后重新双击本文件。
  echo.
  pause
  exit /b 1
)

echo [i] 使用 Python：%PY% %PYARG%
echo.
echo 正在安装 Python 依赖与外部工具，这一步需要几分钟 ...
"%PY%" %PYARG% scripts\install_all.py
if errorlevel 1 (
  echo.
  echo [X] 安装失败，请把上面的输出发给管理员。
  pause
  exit /b 1
)

echo.
echo 正在注册开机自启与自动恢复任务 ...
rem install_all 已建好虚拟环境，后续任务用 venv 里的 python
call :find_python

powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\install_tasks.ps1" -Apply
if errorlevel 1 (
  echo [!] 计划任务注册失败，程序仍可手动启动。
)

echo.
echo 控制台地址（手机和电脑连同一 Wi-Fi 可直接打开）：
"%PY%" %PYARG% scripts\console_url.py
echo.
echo 安装完成。以后要打开控制台，双击「启动控制台.bat」。
pause
exit /b 0

:find_python
rem 依次尝试：工作区虚拟环境 → PATH 里真正可运行的 python（≥3.10）
rem → py 启动器 → winget 按用户安装的默认目录（装完当次 PATH 还没刷新）。
rem 必须执行并校验版本才算数：Microsoft Store 的应用执行别名能让
rem where python 命中，但一运行就提示去商店安装。
set "PY="
set "PYARG="
if exist "%WS%\.venv\Scripts\python.exe" (
  set "PY=%WS%\.venv\Scripts\python.exe"
  exit /b 0
)
python -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul
if not errorlevel 1 (
  set "PY=python"
  exit /b 0
)
py -3 -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul
if not errorlevel 1 (
  set "PY=py"
  set "PYARG=-3"
  exit /b 0
)
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
  if exist "%%D\python.exe" (
    set "PY=%%D\python.exe"
    exit /b 0
  )
)
for /d %%D in ("%ProgramFiles%\Python3*") do (
  if exist "%%D\python.exe" (
    set "PY=%%D\python.exe"
    exit /b 0
  )
)
exit /b 1
