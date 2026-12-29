@echo off
cd /d "%~dp0"

for /f "delims=" %%F in ('dir /b /a-d /o:-d "YouTubeMiniPlayer*.py" 2^>nul') do (
    python -m PyInstaller --onefile --windowed --clean --noconfirm --name "YouTube Mini Player" --icon="YouTubeMiniPlayer.ico" --version-file="version_info.txt" --collect-all tkinterdnd2 --collect-submodules uiautomation --hidden-import pystray._win32 "%%F"
    if errorlevel 1 exit /b 1
    goto BuildComplete
)

echo No matching Python script found.
exit /b 1

:BuildComplete
move /y "dist\YouTube Mini Player.exe" ".\"