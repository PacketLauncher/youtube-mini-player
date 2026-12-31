# YouTube Mini Player
A mini YouTube player that runs in the tray icons, uses the default web browser and allows to toggle the video overlay ON and OFF while playing in the background. It's highly recommended to use Brave browser for ads-free experience.

## License
Free for personal use.

## Author
Gal Shemesh (PacketLauncher): https://github.com/packetlauncher

## Requirements
- Windows 10 or Windows 11

## How to use
1. No installation is required! Just launch the `YouTube Mini Player.exe` file. The program will open in the system tray icons and by default shows a small window, asking you to either drag and drop or to paste a YouTube video link.
2. Drag and drop a video link or paste one from the clipboard to open the video in the mini player; it will start playing automatically. To open another video, just drag and drop another video link onto the playing video.
3. You may change the mini window size and position to your liking; your custom settings will be saved in a `settings.xml` file under `C:\Users\%username%\AppData\Local\YouTubeMiniPlayer`.
4. Left-click the tray icon to toggle the mini player overlay ON and OFF, which allows to hide it while it plays in the background.
6. Right-click the tray icon to open the context menu, from which you can show/hide the mini player, enter mini full screen mode*, and close the current playing video.

* Changing from normal to mini full screen mode takes about 3-4 seconds for the setting to load, and may flicker a large variant of the window for a slight moment before it refreshes in the mini player; I couldn't manage to make it faster, nor to hide this flickering behavior. It's not a big thing, but be my guest to fix it if you wish. If you succeed, please make a pull request.

## Changelog
v1.0.0.2
December 31, 2026
- Fixed navigation arrows sometimes not working.
- Fixed gap between forward arrow and minimize buttons.

v1.0.0.1
December 29, 2026
- Added a playing history list of 40 entries to the context menu:
  - History is saved in the XML and updates when a new video is opened, including when a video changes upon end when auto-play is ON.
  - Right-click on a history entry would open a context menu from which entries can be pinned so they don't get overwritten, unpinned, removed from the list individually, and cleared altogether.
  - Entries can also be dragged and dropped amongst each other to organize their order in both pinned and non-pinned lists respectively.
  - A musical note symbol will be shown to the end of the current selected entry to keep track which entry is playing.
- Added Back and Forward arrow buttons to the title bar for navigating videos back and forth.
- Show/hide states are now saved in the XML so the program could start minimized if launched from Windows startup.
- Context menus now follow system theme and support dark mode.

v1.0.0.0
December 28, 2026
- Initial release.


## Info for devs
The following info is for developers who wish to make further adjustments to the program for their own personal use:

1. Install Python if it's not already installed.
2. Open CMD window in the py script directory and install the following libraries if you don't have them:

   `py -m pip install pywin32 pystray pillow psutil tkinterdnd2 uiautomation`

   To making an EXE, you'd also need pyinstaller:
   
   `py -m pip install pyinstaller`

4. Test the Python script by running the `TestMe.bat` script.

5. Before creating the EXE, you may want to update its release number to showing in both the EXE details and in the program's About section. To doing so, edit the version_info.txt file and make sure to update ALL 4 lines accordingly before compiling the EXE:
	- filevers=(1, 0, 0, 0),
    - prodvers=(1, 0, 0, 0)
	- StringStruct('FileVersion', '1.0.0.0'),
	- StringStruct('ProductVersion', '1.0.0.0')

6. Create the EXE by running the `BuildMe.bat` script.

4. Once you're done, you may use the `Build_Leftovers_CleanUp.bat` script for cleaning up any leftovers afterwards.
