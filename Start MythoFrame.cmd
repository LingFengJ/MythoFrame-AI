@echo off
setlocal
cd /d "%~dp0"

set "PYTHONPATH=%CD%\src;%PYTHONPATH%"
set "MYTHOFRAME_ROOT=%CD%"
if defined MYTHOFRAME_LAUNCH_ROOT set "MYTHOFRAME_ROOT=%MYTHOFRAME_LAUNCH_ROOT%"
set "MYTHOFRAME_RUN_ARGS=serve --open-browser"
if defined MYTHOFRAME_LAUNCH_ARGS set "MYTHOFRAME_RUN_ARGS=%MYTHOFRAME_LAUNCH_ARGS%"
if defined MYTHOFRAME_LAUNCH_CHECK set "MYTHOFRAME_RUN_ARGS=--help"

if exist "%CD%\.venv\Scripts\python.exe" goto run_venv

where py >nul 2>nul
if not errorlevel 1 (
    py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
    if not errorlevel 1 goto run_py
)

where python >nul 2>nul
if not errorlevel 1 (
    python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
    if not errorlevel 1 goto run_python
)

echo.
echo MythoFrame needs Python 3.10 or newer.
echo Install Python from https://www.python.org/downloads/ and run this file again.
echo.
pause
exit /b 1

:run_venv
if defined MYTHOFRAME_LAUNCH_CHECK echo Checking MythoFrame launcher...
if not defined MYTHOFRAME_LAUNCH_CHECK echo Starting MythoFrame at http://127.0.0.1:8765 ...
"%CD%\.venv\Scripts\python.exe" -m mythoframe --root "%MYTHOFRAME_ROOT%" %MYTHOFRAME_RUN_ARGS%
goto finished

:run_py
if defined MYTHOFRAME_LAUNCH_CHECK echo Checking MythoFrame launcher...
if not defined MYTHOFRAME_LAUNCH_CHECK echo Starting MythoFrame at http://127.0.0.1:8765 ...
py -3 -m mythoframe --root "%MYTHOFRAME_ROOT%" %MYTHOFRAME_RUN_ARGS%
goto finished

:run_python
if defined MYTHOFRAME_LAUNCH_CHECK echo Checking MythoFrame launcher...
if not defined MYTHOFRAME_LAUNCH_CHECK echo Starting MythoFrame at http://127.0.0.1:8765 ...
python -m mythoframe --root "%MYTHOFRAME_ROOT%" %MYTHOFRAME_RUN_ARGS%

:finished
set "MYTHOFRAME_EXIT=%ERRORLEVEL%"
if not "%MYTHOFRAME_EXIT%"=="0" (
    echo.
    echo MythoFrame stopped with exit code %MYTHOFRAME_EXIT%.
    pause
)
exit /b %MYTHOFRAME_EXIT%
