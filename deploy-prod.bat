@echo off
title Deploy Bergag Production
echo ===============================================================================
echo   1-Click Update and Deploy - Bergag Production Server (192.168.1.3)
echo ===============================================================================
echo.
echo Running remote git pull, image build, migrations, and health check in /opt/bergag...
echo.

ssh 192.168.1.3 "cd /opt/bergag && git pull origin main && docker compose up -d --build && docker compose exec -T web alembic upgrade head && { for i in \$(seq 1 30); do curl -fsS http://127.0.0.1:8000/health/ready && break; sleep 2; done; } && docker compose exec -T web env PYTHONPATH=. python scripts/migrate_json_to_postgres.py && docker compose ps"

if errorlevel 1 (
    echo.
    echo ===============================================================================
    echo [ERROR] Deployment failed. Check VPN/SSH connectivity to 192.168.1.3.
    echo ===============================================================================
    echo.
    pause
    exit /b 1
)

echo.
echo ===============================================================================
echo [OK] Deployment completed. Status: https://bergag.nexenflow.com/health/ready
echo ===============================================================================
echo.
pause
