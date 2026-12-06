@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "FEIYU_HOME=%~dp0"
set "FEIYU_PROJECT=%~dp0FeiyuProject"
set "DSH_HOME=%~dp0DSH_HOME"
set "PYTHONUTF8=1"

rem 优先使用源码部署创建的虚拟环境，再检查包内 Python。
if exist "%~dp0WeChatBridge\.venv\Scripts\pythonw.exe" (
  start "" "%~dp0WeChatBridge\.venv\Scripts\pythonw.exe" "%~dp0FeiyuProject\鱼鱼.pyw"
  exit /b 0
)
if exist "%~dp0Python312\pythonw.exe" (
  start "" "%~dp0Python312\pythonw.exe" "%~dp0FeiyuProject\鱼鱼.pyw"
  exit /b 0
)
echo.
echo 找不到运行环境。请先按 README 的安装说明运行部署脚本。
echo.
pause
exit /b 1