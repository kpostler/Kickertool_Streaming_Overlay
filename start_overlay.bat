@echo off
setlocal

cd /d "%~dp0"

set "PYTHON_BOOTSTRAP="

where python >nul 2>nul
if not errorlevel 1 (
  python -c "import sys" >nul 2>nul
  if not errorlevel 1 set "PYTHON_BOOTSTRAP=python"
)

if not defined PYTHON_BOOTSTRAP (
  where python3 >nul 2>nul
  if not errorlevel 1 (
    python3 -c "import sys" >nul 2>nul
    if not errorlevel 1 set "PYTHON_BOOTSTRAP=python3"
  )
)

if not defined PYTHON_BOOTSTRAP (
  where py >nul 2>nul
  if not errorlevel 1 (
    py -3 -c "import sys" >nul 2>nul
    if not errorlevel 1 set "PYTHON_BOOTSTRAP=py -3"
  )
)

if not defined PYTHON_BOOTSTRAP (
  echo Kein funktionsfaehiger Python-Interpreter gefunden.
  echo Geprueft wurden: python, python3, py -3
  pause
  exit /b 1
)

if not exist "requirements.txt" (
  echo requirements.txt wurde nicht gefunden.
  pause
  exit /b 1
)

if exist ".venv" if not exist ".venv\Scripts\python.exe" (
  echo Vorhandene .venv ist unvollstaendig oder defekt.
  echo Bitte loesche den Ordner .venv und starte das Skript erneut.
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo Erstelle virtuelle Umgebung in .venv...
  %PYTHON_BOOTSTRAP% -m venv .venv
  if errorlevel 1 (
    echo Verwendeter Interpreter: %PYTHON_BOOTSTRAP%
    goto venv_defekt
  )
)

if not exist ".venv\Scripts\python.exe" (
  echo Venv wurde nicht korrekt erstellt.
  pause
  exit /b 1
)

".venv\Scripts\python.exe" -m pip --version >nul 2>nul
if errorlevel 1 goto venv_defekt

echo Installiere oder aktualisiere Abhaengigkeiten...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 (
  ".venv\Scripts\python.exe" -c "import flask, flask_cors, requests" >nul 2>nul
  if errorlevel 1 (
    echo Requirements konnten nicht installiert werden. Besteht eine Internetverbindung?
    pause
    exit /b 1
  )
  echo Aktualisierung fehlgeschlagen, nutze die bereits installierten Pakete.
)

echo Starte Proxy...
start "Overlay Proxy" /D "%~dp0" cmd /k "".venv\Scripts\python.exe" proxy.py"

timeout /t 2 /nobreak >nul

echo Starte lokalen Webserver ohne Browser-Cache...
start "Overlay Webserver" /D "%~dp0" cmd /k "".venv\Scripts\python.exe" static_server.py"

timeout /t 2 /nobreak >nul

echo Oeffne Steuerseite...
start "" "http://127.0.0.1:8000/control.html?ts=%RANDOM%"

echo.
echo Jetzt kannst du in OBS diese Browser-Quellen verwenden:
echo   http://127.0.0.1:8000/Overlay.html
echo   http://127.0.0.1:8000/standings_full.html
echo   http://127.0.0.1:8000/standings_mini.html
echo   http://127.0.0.1:8000/bracket_mini.html
echo.
pause
exit /b 0

:venv_defekt
echo.
echo Die Python-Umgebung .venv ist unvollstaendig.
echo Haeufigste Ursache: Der Ordnerpfad ist zu lang fuer Windows.
echo Bitte den Projektordner an einen kurzen Ort legen, z. B. C:\Kicker-Overlay,
echo dort den Unterordner .venv loeschen, falls vorhanden, und das Skript neu starten.
echo Aktueller Ort: "%~dp0"
pause
exit /b 1
