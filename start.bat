@echo off
cd /d "%~dp0"

if not exist ".venv" (
    echo Creating Python virtual environment...
    py -m venv .venv
)

echo Installing/updating dependencies...
call ".venv\Scripts\pip.exe" install --upgrade pip -q
call ".venv\Scripts\pip.exe" install -r requirements.txt -q

if not exist ".env" (
    copy ".env.example" ".env" >nul
    echo.
    echo Created .env from .env.example!
    echo Please open .env and set YOUTUBE_PLAYLIST_URL before running Alexa.
    echo.
)

echo Starting Alexa YouTube Playlist Relay on http://localhost:8000 ...
call ".venv\Scripts\uvicorn.exe" app.main:app --host 0.0.0.0 --port 8000 --proxy-headers
