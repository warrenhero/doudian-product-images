@echo off
call "%~dp0app.bat" start %*
if errorlevel 1 pause
