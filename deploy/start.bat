@echo off
setlocal enabledelayedexpansion
rem Launch the acquisition GUI.
rem The environment is located through "conda env list" and started with its own
rem python.exe, so the script does not rely on "conda activate" working in a
rem batch file (that needs the shell hook and often fails on fresh installs).

set "HERE=%~dp0"
set "APP=%HERE%..\app"
set "ENV_NAME=acquisition_env"

if "%XPS_IP%"=="" set "XPS_IP=192.168.0.254"

rem 1) Ask conda where the environment lives
set "ENV_DIR="
for /f "tokens=1,*" %%a in ('conda env list 2^>nul ^| findstr /b /c:"%ENV_NAME% "') do set "ENV_DIR=%%b"
if defined ENV_DIR if not exist "%ENV_DIR%\python.exe" set "ENV_DIR="

rem 2) Fall back to the usual install roots
if not defined ENV_DIR (
    for %%P in (
        "%USERPROFILE%\miniconda3"
        "%USERPROFILE%\anaconda3"
        "%ProgramData%\miniconda3"
        "%ProgramData%\anaconda3"
        "C:\miniconda3"
        "D:\miniconda3"
        "D:\miniconda"
    ) do (
        if not defined ENV_DIR if exist "%%~P\envs\%ENV_NAME%\python.exe" set "ENV_DIR=%%~P\envs\%ENV_NAME%"
    )
)

rem 3) Last resort: conda's own base prefix
if not defined ENV_DIR (
    for /f "delims=" %%b in ('conda info --base 2^>nul') do (
        if exist "%%b\envs\%ENV_NAME%\python.exe" set "ENV_DIR=%%b\envs\%ENV_NAME%"
    )
)

if not defined ENV_DIR (
    echo [ERROR] conda environment "%ENV_NAME%" not found.
    echo         Run deploy\install_env.ps1 first, or start it manually:
    echo             conda activate %ENV_NAME%
    echo             python main.py
    pause
    exit /b 1
)

set "PATH=%ENV_DIR%;%ENV_DIR%\Scripts;%ENV_DIR%\Library\bin;%PATH%"
cd /d "%APP%"
echo Starting acquisition app ^(XPS_IP=%XPS_IP%^) ...
echo Environment: %ENV_DIR%
"%ENV_DIR%\python.exe" main.py
if errorlevel 1 pause
