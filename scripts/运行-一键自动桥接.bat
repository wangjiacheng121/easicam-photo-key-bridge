@echo off
chcp 65001 >nul
setlocal EnableExtensions

REM ===== 管理员自提权：部署阶段需要写 Program Files =====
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
if not defined PYCMD (
    echo [错误] 未找到 Python 3，请先安装: https://www.python.org/downloads/
    pause
    exit /b 1
)

REM ===== 首次运行自动安装依赖 =====
%PYCMD% -c "import dnfile, dncil" >nul 2>&1
if errorlevel 1 (
    echo 首次运行，正在安装依赖 dnfile / dncil ...
    %PYCMD% -m pip install -r "%REQ%"
    if errorlevel 1 (
        echo [错误] 依赖安装失败。可手动执行:
        echo        %PYCMD% -m pip install -r "%REQ%"
        pause
        exit /b 1
    )
)

echo.
echo ======================================================================
echo   一键自动桥接：即将捕获 30 秒内所有端口的输入信号
echo   提示出现后请【只按展台的拍照键 3~5 次】，每次间隔约 1 秒
echo   期间不要敲键盘、不要输入密码；时间到会自动完成配置
echo ======================================================================
echo.
%PYCMD% "%ROOT%\src\auto_bridge.py" %*
echo.
pause
