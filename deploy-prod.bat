@echo off
chcp 65001 >nul
title Deploy ^& Update Bergag Production
color 0E
cls
echo ===============================================================================
echo   1-Click Update ^& Deploy: Bergag Production Server (192.168.1.3)
echo ===============================================================================
echo.
echo Running remote git pull and container restart in /opt/bergag...
echo.

ssh 192.168.1.3 "cd /opt/bergag && echo '--> Pulling latest commits from GitHub...' && git pull origin main && echo '--> Restarting web & worker containers (fast no-build sync)...' && docker compose up -d --no-build && docker compose restart web ingestion-worker && echo '--> Container status:' && docker compose ps"

if errorlevel 1 (
    color 0C
    echo.
    echo ===============================================================================
    echo [ERROR] Deployment failed!
    echo  - If you see "No route to host": verify VPN/LAN or jump host (41.214.254.0)
    echo    and ensure 192.168.1.3 is powered on and reachable.
    echo  - If Dockerfile/requirements.txt changed, run: docker compose up -d --build
    echo ===============================================================================
    echo.
    pause
    exit /b 1
)

color 0A
echo.
echo ===============================================================================
echo [OK] Deployment completed! Check status at https://bergag.nexenflow.com
echo ===============================================================================
echo.
pause
