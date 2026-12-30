@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
set PYTHONNOUSERSITE=1
"%~dp0runtime\python\python.exe" "%~dp0installer.py" --remove
