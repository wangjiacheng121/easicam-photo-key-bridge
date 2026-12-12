@echo off
chcp 65001 >nul
setlocal EnableExtensions
set "ROOT=%~dp0.."
set "REQ=%ROOT%\requirements.txt"

set "PYCMD="
where py >nul 2>&1
if not errorlevel 1 set "PYCMD=py -3"
if not defined PYCMD (
    where python >nul 2>&1
    if not errorlevel 1 set "PYCMD=python"
)
if not defined PYCMD (
    echo [错误] 未找到 Python 3
    pause
    exit /b 1
)
%PYCMD% -c "import dnfile, dncil" >nul 2>&1
if errorlevel 1 (
    echo 正在安装依赖 ...
    %PYCMD% -m pip install -r "%REQ%"
)

echo 离线自检：用 evidence 中的真实报文验证自动推断、生成补丁、报文回放全链路
%PYCMD% "%ROOT%\src\auto_bridge.py" --selftest
echo.
pause
