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
echo 全通道捕获 120 秒（只记录信号并输出报告，不修改希沃软件）
%PYCMD% "%ROOT%\src\capture_all_signals.py" --seconds 120
echo.
pause
