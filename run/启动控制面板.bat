@echo off
setlocal enabledelayedexpansion

:: UTF-8：避免中文提示在 cmd 里变成乱码
chcp 65001 >nul 2>&1
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "PROJECT_DIR=%~dp0.."
cd /d "%PROJECT_DIR%"

echo ==========================================
echo  Nascence Huiye Web Control Panel
echo ==========================================

:: ---------- 优先使用项目自带 venv ----------
set "VENV_PY=%PROJECT_DIR%\venv\Scripts\python.exe"
if exist "%VENV_PY%" goto :venv_ready

:: venv 不存在时才检查系统 Python，并运行安装脚本
set "PYTHON_OK="
python --version >nul 2>nul
if not errorlevel 1 set "PYTHON_OK=1"
if not defined PYTHON_OK (
    py --version >nul 2>nul
    if not errorlevel 1 set "PYTHON_OK=1"
)
if not defined PYTHON_OK (
    echo.
    echo [ERROR] Python was not found!
    echo.
    echo Please install Python from https://www.python.org/downloads/
    echo and make sure to check "Add Python to PATH" during installation.
    echo Then reopen the terminal and run this script again.
    echo.
    pause
    exit /b 1
)

powershell -Command "Write-Host 'Virtual env not found, running setup.ps1...' -ForegroundColor Cyan"
powershell -ExecutionPolicy Bypass -File "%PROJECT_DIR%\setup.ps1"
if not exist "%VENV_PY%" (
    powershell -Command "Write-Host '[ERROR] Env setup failed, please run setup.ps1 manually' -ForegroundColor Red"
    pause
    exit /b 1
)

:venv_ready
echo [OK] Virtual env found

:: ---------- 确保默认插件（拆分仓库）----------
if not exist "%PROJECT_DIR%\plugins\qq_napcat\plugin.py" (
    powershell -Command "Write-Host 'Default plugins not found, installing...' -ForegroundColor Yellow"
    "%VENV_PY%" "%PROJECT_DIR%\tools\install_bootstrap.py" --required-only
)

:: ---------- 确保插件市场使用的内部 Git ----------
if not exist "%PROJECT_DIR%\run\lib\git\cmd\git.exe" (
    if not exist "%PROJECT_DIR%\run\lib\git\using_system_git.txt" (
        powershell -Command "Write-Host 'Internal Git not found, installing...' -ForegroundColor Yellow"
        powershell -ExecutionPolicy Bypass -File "%PROJECT_DIR%\run\install_git.ps1"
        if errorlevel 1 (
            powershell -Command "Write-Host '[WARN] Internal Git install failed; plugin marketplace will fall back to system git.' -ForegroundColor Yellow"
        )
    )
)

:: ---------- 确保 Ollama ----------
if not exist "%PROJECT_DIR%\ollama\bin\ollama.exe" (
    powershell -Command "Write-Host 'Ollama not found, downloading...' -ForegroundColor Yellow"
    powershell -ExecutionPolicy Bypass -File "%PROJECT_DIR%\run\install_ollama.ps1"
    if not exist "%PROJECT_DIR%\ollama\bin\ollama.exe" (
        powershell -Command "Write-Host '[WARN] Ollama install failed, place ollama.exe in ollama\bin\ manually' -ForegroundColor Yellow"
    )
)

echo [*] Starting web panel...
echo [*] Press Ctrl+C to stop the panel and all services.
"%VENV_PY%" "%PROJECT_DIR%\web_panel.py" --open
if %errorlevel% neq 0 (
    powershell -Command "Write-Host '[ERROR] Program exited abnormally, code: %errorlevel%' -ForegroundColor Red"
)

powershell -Command "Write-Host 'Program exited normally' -ForegroundColor Green"
pause
