@echo off
cd /d "%~dp0"

for /f "delims=" %%F in ('dir /b /a-d /o:-d "YouTubeMiniPlayer*.py" 2^>nul') do (
    python "%%F"
    exit /b
)