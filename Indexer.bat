@echo off
rem GClaude Indexer -- activates the local environment, starts the server
rem and opens the browser at the URL. If the environment does
rem not exist yet on this machine, runs install.ps1 first.

setlocal

set "ROOT=%~dp0"
set "VENV=%LOCALAPPDATA%\GClaudeIndexer\venv"
set "URL=http://127.0.0.1:8000"

rem The project folder is synced by Google Drive -- never write
rem __pycache__ into it (section 11.1).
set "PYTHONDONTWRITEBYTECODE=1"

rem Optional: "--cpu-sensor" asks the server to start the
rem elevated sensor helper, which is the only way to read CPU temperature
rem and power draw (LibreHardwareMonitor needs a kernel driver for those).
rem Without the flag nothing is elevated and nothing is asked -- this is the
rem default when Indexer.bat is run by hand. The one shortcut
rem the installers create, "GClaude Indexer", always passes it.
rem
rem The flag does NOT elevate this script or the server: it only sets the
rem variable that makes the (unprivileged) server spawn one small
rem administrator child process whose whole job is reading five numbers.
rem Saying No to the UAC prompt leaves everything running exactly as it
rem does without the flag.
if /i "%~1"=="--cpu-sensor" (
    set "GCLAUDE_INDEXER_CPU_SENSOR=1"
    echo [Indexer] CPU sensor requested: Windows will ask for administrator
    echo [Indexer] for the sensor reader only. Saying No is fine -- the system
    echo [Indexer] opens anyway, just without CPU temperature and power.
)

rem An environment made with another Python counts as not prepared: its
rem packages were built for that Python. The installer makes it again.
rem The version below is the one install.ps1 requires. "version_info" is
rem how virtualenv and uv write it (same rule as launcher.py).
set "VENV_READY="
if exist "%VENV%\Scripts\activate.bat" (
    findstr /b /c:"version = 3.14." /c:"version_info = 3.14." "%VENV%\pyvenv.cfg" >nul 2>&1 && set "VENV_READY=1"
)

if not defined VENV_READY (
    echo [Indexer] Environment not prepared on this machine yet.
    echo [Indexer] Running the installer ^(install.ps1^) first...
    powershell -NoProfile -ExecutionPolicy Bypass -File "%ROOT%install.ps1"
    if errorlevel 1 (
        echo.
        echo [Indexer] The installer ran into a problem. See the messages above.
        pause
        exit /b 1
    )
)

rem Rebuild PATH from the registry before starting anything.
rem
rem install.ps1 adds Tesseract, Ghostscript and Ollama to the user's PATH
rem and broadcasts WM_SETTINGCHANGE, but Explorer frequently does not act
rem on it -- and this script was started by Explorer, so it inherits the
rem environment Explorer had when *it* started, from before the install.
rem That is why a fresh install appeared to need a reboot: the install was
rem complete, the variable just had not reached the running processes.
rem Reading it back from the registry costs one PowerShell startup and
rem removes the reboot. A failure here is not fatal -- gclaude_indexer's
rem tools.py resolves the same programs by absolute path (tools.json), so
rem this is the first of two independent fixes, not the only one.
for /f "usebackq delims=" %%P in (`powershell -NoProfile -ExecutionPolicy Bypass -Command "$m=[Environment]::GetEnvironmentVariable('Path','Machine'); $u=[Environment]::GetEnvironmentVariable('Path','User'); ($m,$u -ne '' -join ';')" 2^>nul`) do set "PATH=%%P"

call "%VENV%\Scripts\activate.bat"

rem pythonw.exe does not open a console window. Use "python.exe"
rem here instead of "pythonw.exe" only if you need to see the server's
rem errors in the console while debugging.
echo [Indexer] Starting the GClaude Indexer server...
start "" /b "%VENV%\Scripts\pythonw.exe" "%ROOT%run_server.py"

rem Wait until the server answers instead of a fixed 2 seconds. A
rem server left over from the previous version is stopped first (see
rem start_server), which can take a few seconds; opening the browser before
rem the new one listens showed an error page. Gives up after ~30 s and opens
rem the browser anyway. Without curl.exe (Windows older than 1803), the old
rem fixed wait.
set "CURL=%SystemRoot%\System32\curl.exe"
if not exist "%CURL%" (
    timeout /t 3 /nobreak >nul
    goto open_browser
)
set /a WAITED=0
:wait_server
"%CURL%" -s -f -o nul --max-time 2 "%URL%/api/version" && goto open_browser
set /a WAITED+=1
if %WAITED% geq 30 goto open_browser
timeout /t 1 /nobreak >nul
goto wait_server

:open_browser

echo [Indexer] Opening %URL% in the browser...
start "" "%URL%"

endlocal
