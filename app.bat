@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

set "WS=%PRODUCT_IMAGE_WORKSPACE%"
if "%WS%"=="" if exist "D:\" set "WS=D:\ange_doubao_workspace"
if "%WS%"=="" set "WS=%USERPROFILE%\ange_doubao_workspace"

call :find_python
if not defined PY (
  echo [i] Python 3.10+ not found, installing automatically ...
  powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\install_python.ps1"
  call :find_python
)
if not defined PY (
  echo [i] Mirror install failed, trying winget ...
  where winget >nul 2>nul
  if not errorlevel 1 (
    winget install -e --id Python.Python.3.11 --source winget --scope user --silent --disable-interactivity ^
      --accept-package-agreements --accept-source-agreements
    call :find_python
  )
)
if not defined PY (
  echo [X] Dependency auto-install did not finish.
  echo     Tell Doubao Work: fix the installation environment for this skill.
  exit /b 1
)

"%PY%" %PYARG% scripts\app.py %*
exit /b %errorlevel%

:find_python
rem Try in order: workspace venv, real python on PATH (>=3.10),
rem py launcher, per-user install dir, system install dir.
rem Must execute and check version: Store aliases appear in PATH but fail when run.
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
    "%%D\python.exe" -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul
    if not errorlevel 1 (
      set "PY=%%D\python.exe"
      exit /b 0
    )
  )
)
for /d %%D in ("%ProgramFiles%\Python3*") do (
  if exist "%%D\python.exe" (
    "%%D\python.exe" -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul
    if not errorlevel 1 (
      set "PY=%%D\python.exe"
      exit /b 0
    )
  )
)
exit /b 1
