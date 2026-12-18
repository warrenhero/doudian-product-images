@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

set "WS=%PRODUCT_IMAGE_WORKSPACE%"
if "%WS%"=="" if exist "D:\" set "WS=D:\ange_doubao_workspace"
if "%WS%"=="" set "WS=%USERPROFILE%\ange_doubao_workspace"

call :find_python
if not defined PY if /i "%~1"=="install" (
  echo [i] 没有找到可用的 Python，先尝试从国内镜像静默安装 Python 3.11 ...
  powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\install_python.ps1"
  call :find_python
)
if not defined PY if /i "%~1"=="install" (
  echo [i] 镜像安装未成功，再尝试 winget ...
  winget install -e --id Python.Python.3.11 --source winget --scope user --silent --disable-interactivity ^
    --accept-package-agreements --accept-source-agreements
  call :find_python
)
if not defined PY (
  echo [X] 没有找到可运行的 Python 3.10+。
  echo     请安装 Python 并勾选 Add Python to PATH，或双击「安装.bat」自动安装。
  exit /b 1
)

"%PY%" %PYARG% scripts\app.py %*
exit /b %errorlevel%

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
