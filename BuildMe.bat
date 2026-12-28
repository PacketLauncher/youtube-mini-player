@echo off

python -m PyInstaller --onefile --windowed --clean --noconfirm --name "YouTube Mini Player" --icon="YouTubeMiniPlayer.ico" --version-file="version_info.txt" --collect-all tkinterdnd2 --collect-submodules uiautomation --hidden-import pystray._win32 "YouTubeMiniPlayer.py"

if exist "YouTube Mini Player.exe" del "YouTube Mini Player.exe"

move "dist\YouTube Mini Player.exe"