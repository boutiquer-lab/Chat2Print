@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
set PYTHONNOUSERSITE=1
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0get_runtime.ps1"
if errorlevel 2 goto folder
if errorlevel 1 goto failed
"%~dp0runtime\python\python.exe" "%~dp0installer.py"
exit /b
:folder
echo  Move this folder out of your personal folders, for example to C:\Chat2Print, then run install.bat again.
echo  이 폴더를 개인 폴더(다운로드, 바탕 화면 등) 밖으로 옮긴 뒤 다시 실행하세요. 예: C:\Chat2Print
echo  このフォルダーを個人用フォルダー(ダウンロード、デスクトップなど)の外に移動してから、もう一度実行してください。例: C:\Chat2Print
:failed
pause
exit /b 1
