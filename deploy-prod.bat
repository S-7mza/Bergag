@echo off
cd /d "%~dp0"
title Deploy Bergag Production
echo ===============================================================================
echo   1-Click Commit, Push, and Deploy - Bergag Production Server (192.168.1.3)
echo ===============================================================================
echo.

REM --- Step 1: Commit local changes if working tree is dirty ---
set "HAS_CHANGES="
for /f "delims=" %%i in ('git status --porcelain') do set "HAS_CHANGES=1"

if defined HAS_CHANGES goto :do_commit
echo [1/3] Working tree clean - nothing new to commit.
goto :do_push

:do_commit
set "COMMIT_MSG=%*"
if "%COMMIT_MSG%"=="" (
    for /f "delims=" %%t in ('powershell -NoProfile -Command "Get-Date -Format 'yyyy-MM-dd HH:mm'"') do set "NOW_TS=%%t"
)
if "%COMMIT_MSG%"=="" set "COMMIT_MSG=deploy: production release (%NOW_TS%)"
echo [1/3] Staging and committing local changes: "%COMMIT_MSG%"
git add -A
if errorlevel 1 goto :git_error
git commit -m "%COMMIT_MSG%"
if errorlevel 1 goto :git_error

:do_push
echo.
echo [2/3] Pushing main to origin...
git push origin main
if errorlevel 1 goto :git_error

echo.
echo [3/3] Running remote git pull, image build, migrations, and health check in /opt/bergag...
echo.

ssh -o ServerAliveInterval=15 -o ServerAliveCountMax=20 192.168.1.3 "cd /opt/bergag && OLD_HEAD=$(git rev-parse HEAD) && (git diff --quiet || git stash push -m 'auto-pre-deploy') && git pull origin main && NEW_HEAD=$(git rev-parse HEAD) && if git diff --name-only $OLD_HEAD $NEW_HEAD | grep -Eq '^(Dockerfile|requirements|docker-compose\.yml|tailwind\.config\.js|package|src/api/static/css/tailwind\.input\.css)'; then echo '[DEPLOY] Build inputs changed - running docker compose up -d --build'; docker compose up -d --build; else echo '[DEPLOY] Code-only change - fast restart (no rebuild)'; docker compose restart web worker-fast; fi && docker compose exec -T web alembic upgrade head && timeout 60 sh -c 'until curl -fsS http://127.0.0.1:8000/health/ready; do sleep 2; done' && docker compose exec -T web env PYTHONPATH=. python scripts/migrate_json_to_postgres.py && docker compose ps"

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
echo [OK] Commit, push, and deployment completed: https://bergag.nexenflow.com/health/ready
echo ===============================================================================
echo.
pause
exit /b 0

:git_error
echo.
echo ===============================================================================
echo [ERROR] Git commit or push failed. Production deployment aborted.
echo ===============================================================================
echo.
pause
exit /b 1
