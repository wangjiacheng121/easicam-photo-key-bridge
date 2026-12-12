@echo off
chcp 65001 >nul
setlocal EnableExtensions
set "ROOT=%~dp0.."
set "PYCMD="
where py >nul 2>&1
if not errorlevel 1 set "PYCMD=py -3"
if not defined PYCMD (
    where python >nul 2>&1
    if not errorlevel 1 set "PYCMD=python"
)
if not defined PYCMD ( echo [错误] 未找到 Python 3 & pause & exit /b 1 )
echo 先列出设备，再按提示输入序号，只按拍照键 3~5 次
%PYCMD% "%ROOT%\src\capture_photo_key.py" --list
%PYCMD% "%ROOT%\src\capture_photo_key.py" --capture --seconds 120
echo.
pause
