@echo off
setlocal

set "TERMINAL_START_MODE=%~1"
if "%TERMINAL_START_MODE%"=="" set "TERMINAL_START_MODE=tray"
if /i "%TERMINAL_START_MODE%"=="--help" goto help
if /i "%TERMINAL_START_MODE%"=="/?" goto help
if /i "%TERMINAL_START_MODE%"=="tray" goto prepare
if /i "%TERMINAL_START_MODE%"=="console" goto prepare
if /i "%TERMINAL_START_MODE%"=="check" goto prepare
echo [ERROR] Unknown option: "%TERMINAL_START_MODE%"
echo Usage: start.bat [tray^|console^|check]
exit /b 2

:help
echo Usage: start.bat [tray^|console^|check]
echo   tray     Start or restart the resident tray application. Default.
echo   console  Start or restart the service in this window. Ctrl+C to stop.
echo   check    Validate the local environment and configuration only.
exit /b 0

:prepare
pushd "%~dp0" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Cannot open the project directory.
    exit /b 1
)
set "TERMINAL_START_PYTHON=%CD%\.venv\Scripts\python.exe"
set "TERMINAL_START_PYTHONW=%CD%\.venv\Scripts\pythonw.exe"
if not exist "%TERMINAL_START_PYTHON%" goto missing_environment
if not exist "%TERMINAL_START_PYTHONW%" goto missing_environment
if not exist "config.local.toml" goto missing_config

"%TERMINAL_START_PYTHON%" -c "from terminal_agent.api import create_app; from terminal_agent.tray import prepare_settings; prepare_settings('config.local.toml')" >nul 2>&1
if errorlevel 1 goto invalid_environment
if /i "%TERMINAL_START_MODE%"=="check" (
    echo [OK] Project environment and configuration are ready.
    popd
    exit /b 0
)
"%TERMINAL_START_PYTHON%" -m terminal_agent.launcher "%CD%\config.local.toml"
if errorlevel 1 goto restart_failed
if /i "%TERMINAL_START_MODE%"=="console" goto console

start "" "%TERMINAL_START_PYTHONW%" -m terminal_agent tray --config "%CD%\config.local.toml"
if errorlevel 1 goto launch_failed
echo Tray launch requested. Use its menu to open the Web console or view status.
echo If the service is offline, choose Retry connection / start service in the tray menu.
popd
exit /b 0

:console
"%TERMINAL_START_PYTHON%" -m terminal_agent serve --config "%CD%\config.local.toml"
set "TERMINAL_START_EXIT=%ERRORLEVEL%"
if not "%TERMINAL_START_EXIT%"=="0" (
    echo [ERROR] Service exited. Check the message above and logs\terminal-agent.log.
    pause
)
popd
exit /b %TERMINAL_START_EXIT%

:missing_environment
echo [ERROR] Project Python environment is missing.
echo Install Python 3.12+ and run these commands in the project directory:
echo   python -m venv .venv
echo   .venv\Scripts\python.exe -m pip install -e ".[dev]"
goto failed

:missing_config
echo [ERROR] config.local.toml is missing.
echo Copy config.example.toml to config.local.toml and configure the API token.
goto failed

:invalid_environment
echo [ERROR] Dependencies or configuration are invalid.
echo Follow README.md to install the project and configure an API token of at least 32 characters.
echo Configuration values are not printed here.
goto failed

:launch_failed
echo [ERROR] Could not launch the tray application. Check .venv and logs.
goto failed

:restart_failed
echo [ERROR] Could not stop the existing service. A new instance was not started.

:failed
if /i not "%TERMINAL_START_MODE%"=="check" pause
popd
exit /b 1
