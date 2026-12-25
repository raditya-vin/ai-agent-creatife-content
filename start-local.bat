@echo off
setlocal
set "ROOT=%~dp0"

REM Keep the default workspace on local SQLite/storage so existing local data remains visible.
set "DATABASE_BACKEND=sqlite"
set "STORAGE_BACKEND=local"

if not exist "%ROOT%backend\.venv\Scripts\python.exe" (
    echo Backend Python environment was not found.
    pause
    exit /b 1
)

if not exist "%ROOT%frontend\node_modules\next\dist\bin\next" (
    echo Frontend dependencies were not found. Run npm install in the frontend folder.
    pause
    exit /b 1
)

powershell -NoProfile -Command "if (Get-NetTCPConnection -State Listen -LocalPort 8001 -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }"
if errorlevel 1 (
    start "AI Content Creator - Backend (Local)" cmd /k "cd /d ""%ROOT%backend"" && set ""DATABASE_BACKEND=sqlite"" && set ""STORAGE_BACKEND=local"" && ""%ROOT%backend\.venv\Scripts\python.exe"" -m uvicorn main:app --reload --host 127.0.0.1 --port 8001"
) else (
    powershell -NoProfile -Command "$health = Invoke-RestMethod -Uri http://127.0.0.1:8001/health -TimeoutSec 3 -ErrorAction SilentlyContinue; if ($health.database_backend -ne 'sqlite' -or $health.storage_backend -ne 'local') { Write-Host 'Port 8001 is running with a non-local database/storage backend. Stop that backend, then run start-local.bat again.'; exit 1 }"
    if errorlevel 1 exit /b 1
)

powershell -NoProfile -Command "if (Get-NetTCPConnection -State Listen -LocalPort 3000 -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }"
if errorlevel 1 start "AI Content Creator - Frontend" cmd /k "cd /d ""%ROOT%frontend"" && npm run dev -- --hostname 127.0.0.1"

timeout /t 8 /nobreak >nul
start "" "http://localhost:3000"
