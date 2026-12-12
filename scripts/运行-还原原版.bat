@echo off
chcp 65001 >nul
setlocal EnableExtensions

net session >nul 2>&1
if errorlevel 1 (
    echo 正在请求管理员权限...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)

set "ROOT=%~dp0.."
set "REQ=%ROOT%\requirements.txt"
set "PYCMD="
where py >nul 2>&1
if not errorlevel 1 set "PYCMD=py -3"
if not defined PYCMD (
    where python >nul 2>&1
    if not errorlevel 1 set "PYCMD=python"
)
if not defined PYCMD ( echo [错误] 未找到 Python 3 & pause & exit /b 1 )
%PYCMD% -c "import dnfile, dncil" >nul 2>&1
if errorlevel 1 ( echo 正在安装依赖 ... & %PYCMD% -m pip install -r "%REQ%" )
%PYCMD% "%ROOT%\src\auto_bridge.py" --restore
echo.
pause
