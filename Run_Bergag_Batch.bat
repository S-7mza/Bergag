@echo off
setlocal EnableDelayedExpansion
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
title Bergag Batch Analyst - 1-Click Runner
cd /d "%~dp0."

echo ======================================================================
echo   BERGAG BATCH ANALYST - ANALYSE AUTOMATIQUE ^> 50%% (AVIS ^& AO)
echo ======================================================================
echo.

set "PYTHON_EXE="
if exist "%~dp0.venv\Scripts\python.exe" (
    set "PYTHON_EXE=%~dp0.venv\Scripts\python.exe"
) else (
    where python >nul 2>&1
    if !errorlevel! equ 0 (
        set "PYTHON_EXE=python"
    ) else (
        where py >nul 2>&1
        if !errorlevel! equ 0 (
            set "PYTHON_EXE=py"
        ) else if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" (
            set "PYTHON_EXE=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
        )
    )
)

if "%PYTHON_EXE%"=="" (
    echo [ERREUR] Python 3.12+ introuvable.
    pause
    exit /b 1
)

set "SCRIPT_PATH=%~dp0.agents\skills\bergag-batch-analyst\scripts\bergag_batch.py"
set "SECTOR=1"
set "CHOOSE_MODE=0"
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
if /i "%~1"=="--choose" (
    set "CHOOSE_MODE=1"
) else if /i "%~1"=="--no-pause" (
    set "NO_PAUSE=1"
) else (
    set "EXTRA_ARGS=!EXTRA_ARGS! %1"
)
shift
goto :parse_args

:after_args
if "%CHOOSE_MODE%"=="1" (
    echo Secteurs disponibles sur Bergag :
    "%PYTHON_EXE%" "%SCRIPT_PATH%" list-sectors
    if !errorlevel! neq 0 (
        if "%NO_PAUSE%"=="0" pause
        exit /b !errorlevel!
    )
    echo.
    set /p "PICK=Numero du secteur [Entree = 1] : "
    if not "!PICK!"=="" set "SECTOR=!PICK!"
    echo.
)

if not exist "%~dp0data\batch_analyst" mkdir "%~dp0data\batch_analyst"

echo [INFO] Cible    : https://bergag.nexenflow.com
echo [INFO] Secteur  : #%SECTOR%
echo [INFO] Commande : %PYTHON_EXE% "%SCRIPT_PATH%" run --sector %SECTOR%%EXTRA_ARGS%
echo.

"%PYTHON_EXE%" "%SCRIPT_PATH%" run --sector %SECTOR%%EXTRA_ARGS%
set "EXIT_CODE=%errorlevel%"

echo.
if "%EXIT_CODE%"=="0" (
    echo [OK] Batch termine avec succes.
) else (
    echo [ATTENTION] Batch termine avec le code %EXIT_CODE%.
)

if "%NO_PAUSE%"=="0" (
    echo.
    pause
)
exit /b %EXIT_CODE%
