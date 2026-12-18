@echo off
call "%~dp0app.bat" restart %*
if errorlevel 1 pause
