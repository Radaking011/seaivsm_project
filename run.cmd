@echo off
rem Run the project with all app data and temp files kept inside this folder.
rem   run.cmd setup   create the administrator account (once)
rem   run.cmd web     start the React interface at http://127.0.0.1:8600
rem   run.cmd run     start the old Streamlit dashboard
rem   run.cmd build   rebuild the React interface after changing it
rem   run.cmd test    run the tests
setlocal
cd /d "%~dp0"
set "LOCALAPPDATA=%~dp0.local\appdata"
set "APPDATA=%~dp0.local\roaming"
set "TEMP=%~dp0.local\temp"
set "TMP=%~dp0.local\temp"
set "USERPROFILE=%~dp0.local\home"
set "STREAMLIT_BROWSER_GATHER_USAGE_STATS=false"
set "npm_config_cache=%~dp0.local\npm-cache"
set "npm_config_update_notifier=false"
if not exist "%TEMP%" mkdir "%TEMP%"
if not exist "%LOCALAPPDATA%" mkdir "%LOCALAPPDATA%"
if not exist "%USERPROFILE%" mkdir "%USERPROFILE%"

if /i "%~1"=="test" goto test
if /i "%~1"=="build" goto build
if /i "%~1"=="web" goto web
".venv\Scripts\python.exe" portable.py %*
exit /b %errorlevel%

:test
".venv\Scripts\python.exe" -m pytest tests -q -p no:cacheprovider
exit /b %errorlevel%

:web
if exist "frontend\dist\index.html" goto serve
call :build || exit /b 1
:serve
echo Open http://127.0.0.1:8600   (Ctrl+C to stop)
".venv\Scripts\python.exe" -m uvicorn api.main:app --host 127.0.0.1 --port 8600
exit /b %errorlevel%

:build
pushd frontend
if not exist "node_modules" call npm install --no-audit --no-fund
call npm run build
set "BUILD_RESULT=%errorlevel%"
popd
exit /b %BUILD_RESULT%
