@echo off
setlocal
set "ROOT=%~dp0"
set "API_PORT=8001"
set "FRONTEND_PORT=3000"

REM Use an existing Supabase API, or avoid an unrelated/local listener on 8001.
for /f "usebackq delims=" %%P in (`powershell -NoProfile -Command "$h=try{Invoke-RestMethod -Uri http://127.0.0.1:8001/health -TimeoutSec 2}catch{$null}; if($h.database_backend -eq 'supabase' -and $h.storage_backend -eq 'supabase'){ '8001' } else { $l=netstat -ano -p tcp | Select-String '127\.0\.0\.1:8001\s+0\.0\.0\.0:0\s+LISTENING'; if($l){ '8002' } else { '8001' } }"`) do set "API_PORT=%%P"
if "%API_PORT%"=="8002" set "FRONTEND_PORT=3001"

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

REM Reuse only a Supabase backend on the selected port. Refuse to shadow anything else.
powershell -NoProfile -Command "$u='http://127.0.0.1:%API_PORT%/health'; $h=try{Invoke-RestMethod -Uri $u -TimeoutSec 2}catch{$null}; if($h.database_backend -eq 'supabase' -and $h.storage_backend -eq 'supabase'){exit 0}; $l=netstat -ano -p tcp | Select-String '127\.0\.0\.1:%API_PORT%\s+0\.0\.0\.0:0\s+LISTENING'; if($l){exit 1}; exit 2"
if errorlevel 2 goto launch_supabase_backend
if errorlevel 1 goto backend_port_error
goto backend_ready

:launch_supabase_backend
start "AI Content Creator - Backend (Supabase)" cmd /k "cd /d ""%ROOT%backend"" && set ""DATABASE_BACKEND=supabase"" && set ""STORAGE_BACKEND=supabase"" && ""%ROOT%backend\.venv\Scripts\python.exe"" -m uvicorn main:app --reload --host 127.0.0.1 --port %API_PORT%"

:backend_ready

if "%FRONTEND_PORT%"=="3001" (
    powershell -NoProfile -Command "$l=netstat -ano -p tcp | Select-String '127\.0\.0\.1:3001\s+0\.0\.0\.0:0\s+LISTENING'; if($l){exit 1}else{exit 0}"
    if errorlevel 1 (
        echo Port 3001 is occupied. Stop its frontend before launching Supabase mode.
        pause
        exit /b 1
    )
    start "AI Content Creator - Frontend (Supabase)" cmd /k "cd /d ""%ROOT%frontend"" && set ""NEXT_PUBLIC_API_URL=http://127.0.0.1:%API_PORT%"" && npm run dev -- --hostname 127.0.0.1 --port %FRONTEND_PORT%"
) else (
    powershell -NoProfile -Command "$l=netstat -ano -p tcp | Select-String '127\.0\.0\.1:3000\s+0\.0\.0\.0:0\s+LISTENING'; if($l){exit 0}else{exit 1}"
    if errorlevel 1 start "AI Content Creator - Frontend (Supabase)" cmd /k "cd /d ""%ROOT%frontend"" && set ""NEXT_PUBLIC_API_URL=http://127.0.0.1:%API_PORT%"" && npm run dev -- --hostname 127.0.0.1 --port %FRONTEND_PORT%"
)

timeout /t 8 /nobreak >nul
start "" "http://localhost:%FRONTEND_PORT%"
exit /b 0

:backend_port_error
echo Port %API_PORT% is occupied by a backend that is not in Supabase mode.
pause
exit /b 1
