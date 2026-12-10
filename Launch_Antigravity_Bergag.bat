@echo off
setlocal EnableDelayedExpansion
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
title Bergag Batch Analyst - 1-Click Auto Runner (No Ctrl+V)
cd /d "%~dp0."

echo ======================================================================
echo   BERGAG BATCH ANALYST - EXECUTION AUTOMATIQUE (SANS CTRL+V)
echo ======================================================================
echo.

set "SECTOR=1"
set "NO_PAUSE=0"
set "EXTRA_ARGS="

set "FIRST_ARG=%~1"
if not "%FIRST_ARG%"=="" (
    echo %FIRST_ARG%| findstr /r "^[0-9][0-9]*$" >nul
    if !errorlevel! equ 0 (
        set "SECTOR=%FIRST_ARG%"
        shift
    )
)

:parse_args
if "%~1"=="" goto :after_args
if /i "%~1"=="--no-pause" (
    set "NO_PAUSE=1"
) else (
    set "EXTRA_ARGS=!EXTRA_ARGS! %1"
)
shift
goto :parse_args

:after_args
set "AGY_EXE=%LOCALAPPDATA%\Programs\antigravity\Antigravity.exe"
tasklist /NH /FI "IMAGENAME eq Antigravity.exe" 2>nul | find /I "Antigravity.exe" >nul
if %errorlevel% equ 0 (
    echo [OK] Antigravity IDE est deja ouvert.
) else if exist "%AGY_EXE%" (
    echo [INFO] Demarrage d'Antigravity IDE sur "%~dp0." ...
    start "" "%AGY_EXE%" "%~dp0."
)

set "AGY_CLI="
where agy >nul 2>&1
if %errorlevel% equ 0 set "AGY_CLI=agy"
if "%AGY_CLI%"=="" if exist "%LOCALAPPDATA%\agy\bin\agy.exe" set "AGY_CLI=%LOCALAPPDATA%\agy\bin\agy.exe"
if "%AGY_CLI%"=="" if exist "%USERPROFILE%\.local\bin\agy.exe" set "AGY_CLI=%USERPROFILE%\.local\bin\agy.exe"
if "%AGY_CLI%"=="" if exist "%USERPROFILE%\.local\bin\agy.cmd" set "AGY_CLI=%USERPROFILE%\.local\bin\agy.cmd"
if "%AGY_CLI%"=="" if exist "%LOCALAPPDATA%\Programs\agy\agy.exe" set "AGY_CLI=%LOCALAPPDATA%\Programs\agy\agy.exe"

set "PYTHON_EXE="
if exist "%~dp0.venv\Scripts\python.exe" set "PYTHON_EXE=%~dp0.venv\Scripts\python.exe"
if "%PYTHON_EXE%"=="" (
    where python >nul 2>&1
    if !errorlevel! equ 0 set "PYTHON_EXE=python"
)
if "%PYTHON_EXE%"=="" (
    if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PYTHON_EXE=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
)
set "SCRIPT_PATH=%~dp0.agents\skills\bergag-batch-analyst\scripts\bergag_batch.py"

if not "%AGY_CLI%"=="" (
    echo [INFO] Antigravity CLI detecte : "%AGY_CLI%"
    echo [INFO] Execution directe avec suivi en temps reel ^(Secteur #%SECTOR%^)...
    echo.
    if not "%PYTHON_EXE%"=="" (
        "%PYTHON_EXE%" "%SCRIPT_PATH%" agy-run --sector %SECTOR% --extra "%EXTRA_ARGS%"
    ) else (
        "%AGY_CLI%" --dangerously-skip-permissions -p "run the Bergag batch analyst for sector %SECTOR%" --output-format text
    )
    set "EXIT_CODE=!errorlevel!"
    if "!EXIT_CODE!"=="0" (
        echo.
        echo [OK] Batch termine via Antigravity CLI.
        if "%NO_PAUSE%"=="0" pause
        exit /b 0
    )
    echo [ATTENTION] agy CLI a retourne le code !EXIT_CODE!. Bascule sur le runner Python...
)

if "%PYTHON_EXE%"=="" (
    echo [ERREUR] Python 3.12+ introuvable.
    if "%NO_PAUSE%"=="0" pause
    exit /b 1
)

echo [INFO] Execution via runner Python (Secteur #%SECTOR%)...
"%PYTHON_EXE%" "%SCRIPT_PATH%" run --sector %SECTOR%%EXTRA_ARGS%
set "EXIT_CODE=%errorlevel%"

if not "%EXIT_CODE%"=="0" (
    echo.
    echo ======================================================================
    echo   POUR EXECUTER SANS CTRL+V ET SANS CLE API GEMINI :
    echo   1. Installez Antigravity CLI dans PowerShell :
    echo      irm https://antigravity.google/cli/install.ps1 ^| iex
    echo   2. Connectez-vous une seule fois :  agy
    echo   3. Relancez simplement ce .bat ^(aucun Ctrl+V ni cle API requis^).
    echo ======================================================================
)

if "%NO_PAUSE%"=="0" pause
exit /b %EXIT_CODE%
