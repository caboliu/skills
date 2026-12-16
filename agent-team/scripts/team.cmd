@echo off
setlocal DisableDelayedExpansion
set "SCRIPT_DIR=%~dp0"
set "PY_SCRIPT=%SCRIPT_DIR%team.py"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PY_EXE="
set "PY_PREFIX="

if defined AGENT_TEAM_PYTHON (
    set "PY_EXE=%AGENT_TEAM_PYTHON%"
    goto :run_py
)

for %%P in (
    "%USERPROFILE%\.local\bin\python3.13.exe"
    "%USERPROFILE%\.local\bin\python3.12.exe"
    "%USERPROFILE%\.local\bin\python3.11.exe"
    "%USERPROFILE%\.local\bin\python3.exe"
    "%USERPROFILE%\.local\bin\python.exe"
) do (
    if not defined PY_EXE if exist %%~P set "PY_EXE=%%~P"
)
if defined PY_EXE goto :run_py

where py >nul 2>&1
if %ERRORLEVEL%==0 (
    set "PY_EXE=py"
    set "PY_PREFIX=-3"
    goto :run_py
)

for %%C in (python3.13 python3.12 python3.11 python3 python) do (
    if not defined PY_EXE (
        for /f "delims=" %%F in ('where %%C 2^>nul') do (
            if not defined PY_EXE (
                echo %%F | findstr /i /c:"WindowsApps" >nul
                if errorlevel 1 set "PY_EXE=%%F"
            )
        )
    )
)
if defined PY_EXE goto :run_py

where uv >nul 2>&1
if %ERRORLEVEL%==0 (
    set "PY_EXE=uv"
    set "PY_PREFIX=run --no-project python"
    goto :run_py
)

echo [team] No working Python 3.11+ interpreter found. Set AGENT_TEAM_PYTHON or install Python 3.11+ (3.12+ recommended). 1>&2
exit /b 1

:run_py
if defined PY_PREFIX (
    "%PY_EXE%" %PY_PREFIX% "%PY_SCRIPT%" %*
) else (
    "%PY_EXE%" "%PY_SCRIPT%" %*
)
exit /b %ERRORLEVEL%
