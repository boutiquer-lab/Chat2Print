@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
set PYTHONNOUSERSITE=1
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0get_runtime.ps1"
if errorlevel 1 (pause & exit /b 1)
"%~dp0runtime\python\python.exe" "%~dp0installer.py"
