import os
import sys

if sys.platform != "win32":
    raise SystemExit("This prototype requires Windows.")

import base64
import ctypes
from contextlib import contextmanager
from ctypes import wintypes
import html
import re
import queue
from collections import deque
import signal
import threading
import uuid
import secrets
import json
import math
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import subprocess
import tempfile
import shutil
import webbrowser
import xml.etree.ElementTree as ET
import time
import tkinter as tk
from tkinter import messagebox
from tkinter import font as tkfont
from urllib.parse import urlsplit, parse_qs, urlencode
from pathlib import Path
import winreg

try:
    import win32api
    import win32con
    import win32gui
    import win32clipboard
    import win32process
    import psutil
    import pystray
    from PIL import Image, ImageDraw, ImageTk, ImageGrab
    from tkinterdnd2 import TkinterDnD, DND_TEXT, DND_FILES
except ImportError as exc:
    raise SystemExit(
        "Missing dependency: " + str(exc) +
        "\nInstall with: py -m pip install pywin32 pystray pillow psutil tkinterdnd2 uiautomation"
    ) from exc

# UI Automation is imported only by the isolated capture helper.
# A native COM/provider crash must not terminate the tray process.
auto = None

APP_NAME = "YouTube Mini Player"
WINDOW_CLASS = "Chrome_WidgetWin_1"
# Stable across versioned scripts and future packaged executables.
INSTANCE_MUTEX = r"Local\YouTubeMiniPlayer.3df690fa-1c6d-44d4-bbc2-e2f9b2a7a75a"


def application_version():
    def format_parts(parts):
        return ".".join(map(str, parts[:3] if parts[3] == 0 else parts))
    if getattr(sys, "frozen", False):
        try:
            info = win32api.GetFileVersionInfo(sys.executable, "\\")
            parts = [info["FileVersionMS"] >> 16, info["FileVersionMS"] & 0xffff,
                     info["FileVersionLS"] >> 16, info["FileVersionLS"] & 0xffff]
            return format_parts(parts)
        except Exception:
            return "Unknown"
    try:
        path = Path(__file__).resolve().with_name("version_info.txt")
        match = re.search(r"filevers\s*=\s*\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)",
                          path.read_text(encoding="utf-8-sig"))
        if match:
            return format_parts([int(x) for x in match.groups()])
    except OSError:
        pass
    return "Unknown"


def settings_path():
    base=Path(os.environ.get("LOCALAPPDATA") or Path.home()/"AppData"/"Local")
    return base/"YouTubeMiniPlayer"/"settings.xml"


def load_boolean_preference(name, default, path=None):
    try:
        root=ET.parse(path or settings_path()).getroot()
        value=(root.findtext(name,"true" if default else "false") or "").strip().lower()
        return value=="true"
    except (OSError,ET.ParseError,ValueError):
        return default


def load_layout_preference(path=None):
    return load_boolean_preference("MiniFullScreenMode", False, path)


def load_player_visibility(path=None):
    # Existing installations retain the original visible startup default.
    return load_boolean_preference("ShowPlayerOnStartup", True, path)


def save_boolean_preference(name, enabled, path=None):
    path=Path(path or settings_path())
    try:
        path.parent.mkdir(parents=True,exist_ok=True)
        try:
            root=ET.parse(path).getroot()
            if root.tag!="YouTubeMiniPlayerSettings":
                root=ET.Element("YouTubeMiniPlayerSettings")
        except (OSError,ET.ParseError,ValueError):
            root=ET.Element("YouTubeMiniPlayerSettings")
        node=root.find(name)
        if node is None:
            node=ET.SubElement(root,name)
        value="true" if enabled else "false"
        if node.text==value:
            return
        node.text=value
        tree=ET.ElementTree(root)
        temp=path.with_suffix(".tmp")
        ET.indent(tree,space="  ")
        tree.write(temp,encoding="utf-8",xml_declaration=True)
        os.replace(temp,path)
    except OSError as exc:
        print("Could not save preference:",name,type(exc).__name__,flush=True)


def save_layout_preference(enabled,path=None):
    save_boolean_preference("MiniFullScreenMode", enabled, path)


def save_player_visibility(shown,path=None):
    save_boolean_preference("ShowPlayerOnStartup", shown, path)


def acquire_single_instance():
    """Return the kernel API and mutex handle, or None if already running."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    ctypes.set_last_error(0)
    handle = kernel.CreateMutexW(None, False, INSTANCE_MUTEX)
    error = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(error)
    if error == 183:  # ERROR_ALREADY_EXISTS, checked immediately after CreateMutexW
        kernel.CloseHandle(handle)
        return None
    # Keep the handle open for the entire application lifetime. Windows will
    # release it automatically even if the process is terminated unexpectedly.
    return kernel, handle


def enable_dpi_awareness():
    try:
        # Per-monitor DPI aware v2 (Windows 10/11).
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass


def find_brave():
    reg_path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\brave.exe"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (0, winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, reg_path, 0, winreg.KEY_READ | view) as key:
                    path = os.path.expandvars(winreg.QueryValueEx(key, None)[0]).strip('"')
                    if os.path.isfile(path):
                        return path
            except OSError:
                pass
    for variable in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(variable)
        if base:
            candidate = Path(base) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe"
            if candidate.is_file():
                return str(candidate)
    return None


def youtube_url(raw):
    """Accept only ordinary HTTPS YouTube video URLs, including short links."""
    raw = raw.strip()
    if not raw:
        raise ValueError("Paste a YouTube video URL first.")
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parts = urlsplit(raw)
        host = (parts.hostname or "").lower()
        if parts.scheme not in ("http", "https") or parts.username or parts.password:
            raise ValueError
        if parts.port not in (None, 80, 443):
            raise ValueError
        params = parse_qs(parts.query)
        path = parts.path.rstrip("/")
        if host == "youtu.be":
            video = path.lstrip("/")
        elif host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"):
            if path == "/watch":
                video = params.get("v", [""])[0]
            elif path.startswith(("/shorts/", "/live/", "/embed/")):
                video = path.split("/")[2]
            else:
                raise ValueError
        else:
            raise ValueError
        if not video or len(video) != 11 or not all(c in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_" for c in video):
            raise ValueError
    except (ValueError, IndexError):
        raise ValueError("Enter a valid YouTube video link (watch, youtu.be, Shorts, or live).") from None
    query = {"v": video}
    for key in ("t", "start", "list", "index"):
        if params.get(key):
            query[key] = params[key][0]
    return "https://www.youtube.com/watch?" + urlencode(query)


HISTORY_LIMIT = 40


def history_key(url):
    try:
        return parse_qs(urlsplit(youtube_url(url)).query)["v"][0]
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def load_video_history(path=None):
    entries = []
    seen = set()
    try:
        root = ET.parse(path or settings_path()).getroot()
        for node in root.findall("History/Video"):
            url = node.get("url", "")
            key = history_key(url)
            if not key or key in seen:
                continue
            seen.add(key)
            pinned = node.get("pinned", "").strip().lower() in ("true", "1")
            entries.append((youtube_url(url), (node.text or "").strip() or key, pinned))
    except (OSError, ET.ParseError, ValueError):
        pass
    return trim_video_history(entries)


def group_video_history(entries):
    """Keep the pinned section first, preserving order within each section."""
    entries = tuple(entries)
    return tuple(entry for entry in entries if entry[2]) + tuple(
        entry for entry in entries if not entry[2])


def trim_video_history(entries):
    """Evict bottommost unpinned entries, never a pinned video."""
    entries = list(group_video_history(entries))
    for index in range(len(entries) - 1, -1, -1):
        if len(entries) <= HISTORY_LIMIT:
            break
        if not entries[index][2]:
            del entries[index]
    return tuple(entries)


def save_video_history(entries, path=None):
    path = Path(path or settings_path())
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            root = ET.parse(path).getroot()
            if root.tag != "YouTubeMiniPlayerSettings":
                root = ET.Element("YouTubeMiniPlayerSettings")
        except (OSError, ET.ParseError, ValueError):
            root = ET.Element("YouTubeMiniPlayerSettings")
        for old in root.findall("History"):
            root.remove(old)
        history = ET.SubElement(root, "History")
        for url, title, pinned in trim_video_history(entries):
            # Exclude invalid XML control characters from page titles.
            title = "".join(c for c in title if c in "\t\n\r" or
                            0x20 <= ord(c) <= 0xD7FF or
                            0xE000 <= ord(c) <= 0xFFFD or
                            0x10000 <= ord(c) <= 0x10FFFF)
            node = ET.SubElement(history, "Video", url=url)
            if pinned:
                node.set("pinned", "true")
            node.text = title
        tree = ET.ElementTree(root)
        ET.indent(tree, space="  ")
        temp = path.with_suffix(".tmp")
        tree.write(temp, encoding="utf-8", xml_declaration=True)
        os.replace(temp, path)
        return True
    except (OSError, ValueError) as exc:
        print("Could not save video history:", str(exc), flush=True)
        return False


def recent_video_entries(entries, url):
    url = youtube_url(url)
    key = history_key(url)
    existing = next((entry for entry in entries if history_key(entry[0]) == key), None)
    if existing and existing[2]:
        # Keep a pinned video's position and saved link when replaying it.
        return tuple(entries)
    title = existing[1] if existing else key
    return trim_video_history(((url, title, False),) + tuple(
        entry for entry in entries if history_key(entry[0]) != key
    ))


def dropped_youtube_url(raw, splitlist):
    """Accept browser URL text or an Internet Shortcut dropped by Explorer."""
    raw = html.unescape(str(raw)).strip()
    candidates = re.findall(r'https?://[^\s<>"{}]+', raw, flags=re.I)
    candidates.append(raw)
    try:
        files = splitlist(raw)
    except Exception:
        files = ()
    for item in files:
        path = Path(item)
        try:
            if path.suffix.lower() == ".url" and path.is_file() and path.stat().st_size <= 65536:
                data = path.read_bytes()
                text = data.decode("utf-16") if data.startswith((b"\xff\xfe", b"\xfe\xff")) else data.decode("utf-8-sig", errors="replace")
                match = re.search(r"^URL=(.+)$", text, re.I | re.M)
                if match:
                    candidates.append(match.group(1).strip())
        except (OSError, ValueError):
            pass
    for candidate in candidates:
        try:
            return youtube_url(candidate.strip().strip("{}").strip())
        except ValueError:
            continue
    raise ValueError("Drop a valid YouTube video link.")


def is_window_maximized(hwnd):
    """Call the native Win32 API; pywin32 does not expose IsZoomed in all versions."""
    user32=ctypes.WinDLL("user32",use_last_error=True)
    user32.IsZoomed.argtypes=(wintypes.HWND,)
    user32.IsZoomed.restype=wintypes.BOOL
    return bool(user32.IsZoomed(hwnd))


def window_identity(hwnd):
    """Return PID and process creation time, so a recycled HWND is not reused."""
    try:
        if not win32gui.IsWindow(hwnd) or win32gui.GetClassName(hwnd) != WINDOW_CLASS:
            return None
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        process = psutil.Process(pid)
        if process.name().lower() != "brave.exe":
            return None
        return pid, process.create_time()
    except Exception:
        return None


def mark_player_window(hwnd,identity,marker):
    """Attach an ownership marker to the exact app window, not Brave's process."""
    if window_identity(hwnd)!=identity:
        return False
    try:
        user32=ctypes.WinDLL("user32",use_last_error=True)
        user32.SetPropW.argtypes=(wintypes.HWND,wintypes.LPCWSTR,wintypes.HANDLE)
        user32.SetPropW.restype=wintypes.BOOL
        return bool(user32.SetPropW(hwnd,marker,1))
    except Exception:
        return False


def marked_player_window(hwnd,identity,marker):
    if window_identity(hwnd)!=identity:
        return False
    try:
        user32=ctypes.WinDLL("user32",use_last_error=True)
        user32.GetPropW.argtypes=(wintypes.HWND,wintypes.LPCWSTR)
        user32.GetPropW.restype=wintypes.HANDLE
        return user32.GetPropW(hwnd,marker)==1
    except Exception:
        return False


def cleanup_worker_main(args):
    """Wait for the tray process to exit, then close only its marked windows."""
    parent_pid,parent_created=int(args[0]),float(args[1])
    state_path=Path(args[2]).resolve()
    # Only consume a private scratch record created by this application.
    if (state_path.name!="windows.json" or
            not state_path.parent.name.startswith("YouTubeMiniPlayer-cleanup-") or
            state_path.parent.parent!=Path(tempfile.gettempdir()).resolve()):
        return
    parent_exited=False
    try:
        try:
            parent=psutil.Process(parent_pid)
            if parent.create_time()==parent_created:
                parent.wait()
        except psutil.NoSuchProcess:
            pass
        except psutil.Error:
            return  # Never act if the parent's exit cannot be verified.
        parent_exited=True
        try:
            records=json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError,ValueError):
            return
        if not isinstance(records,list):
            return
        for record in records:
            try:
                hwnd=int(record["hwnd"])
                identity=(int(record["pid"]),float(record["created"]))
                marker=str(record["marker"])
                if not re.fullmatch(r"YouTubeMiniPlayer\.owned\.[0-9a-f]{32}",marker):
                    continue
                if marked_player_window(hwnd,identity,marker):
                    # Do not terminate a shared Brave process. The marker also
                    # protects against reuse of a native HWND in the same PID.
                    close_window(hwnd,identity)
                    if marked_player_window(hwnd,identity,marker):
                        user32=ctypes.WinDLL("user32",use_last_error=True)
                        user32.RemovePropW.argtypes=(wintypes.HWND,wintypes.LPCWSTR)
                        user32.RemovePropW.restype=wintypes.HANDLE
                        user32.RemovePropW(hwnd,marker)
            except (KeyError,ValueError,TypeError,OSError):
                continue
    finally:
        if parent_exited:
            # Remove only our known state files, never an arbitrary directory.
            for path in (state_path,state_path.with_suffix(".tmp")):
                try: path.unlink(missing_ok=True)
                except OSError: pass
            try: state_path.parent.rmdir()
            except OSError: pass


def brave_windows(visible_only=False):
    result = set()

    def visit(hwnd, _):
        try:
            if win32gui.GetClassName(hwnd) == WINDOW_CLASS:
                if not visible_only or win32gui.IsWindowVisible(hwnd):
                    if window_identity(hwnd):
                        result.add(hwnd)
        except Exception:
            pass
        return True

    win32gui.EnumWindows(visit, None)
    return result


def close_window(hwnd, identity):
    """Close only the captured app window and verify that it actually closes.

    Brave can share its process with regular browser windows. Never terminate
    the process, and never broadcast close messages to other windows.
    """
    if not hwnd or identity is None:
        return True

    def still_open():
        return window_identity(hwnd) == identity

    def wait_closed(seconds):
        deadline = time.monotonic() + seconds
        while still_open() and time.monotonic() < deadline:
            time.sleep(0.05)
        return not still_open()

    if not still_open():
        return True

    # First try closing without showing or activating the window.
    try:
        win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
    except Exception:
        pass
    if wait_closed(1.5):
        return True

    # If a hidden Chromium window ignores WM_CLOSE, show it without stealing
    # focus, then request the same close operation as its title-bar X button.
    if still_open():
        try:
            if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
            if still_open():
                win32gui.PostMessage(hwnd, win32con.WM_SYSCOMMAND, win32con.SC_CLOSE, 0)
        except Exception:
            pass
    if wait_closed(2.0):
        return True

    if still_open():
        try:
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        except Exception:
            pass
    return wait_closed(1.5)


@contextmanager
def physical_window_coordinates():
    """Keep Win32 capture and placement in the same physical-pixel space."""
    previous=None
    setter=None
    try:
        setter=ctypes.windll.user32.SetThreadDpiAwarenessContext
        setter.argtypes=(ctypes.c_void_p,)
        setter.restype=ctypes.c_void_p
        previous=setter(ctypes.c_void_p(-4))
    except (AttributeError,OSError):
        pass
    try:
        yield
    finally:
        if previous and setter:
            setter(previous)


def physical_window_rect(hwnd):
    with physical_window_coordinates():
        return win32gui.GetWindowRect(hwnd)


def place_physical_window(hwnd, rect, after, flags):
    x,y,r,b=rect
    with physical_window_coordinates():
        win32gui.SetWindowPos(hwnd,after,x,y,r-x,b-y,flags)


def position_player(hwnd):
    monitor = win32api.MonitorFromPoint((0, 0), win32con.MONITOR_DEFAULTTOPRIMARY)
    left, top, right, bottom = win32api.GetMonitorInfo(monitor)["Work"]
    try:
        dpi = ctypes.windll.user32.GetDpiForWindow(hwnd) or 96
    except AttributeError:
        dpi = 96
    scale = dpi / 96
    width = min(round(640 * scale), right - left)
    height = min(round(440 * scale), bottom - top)
    margin = round(12 * scale)
    x = max(left, right - width - margin)
    y = max(top, bottom - height - margin)
    win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    win32gui.SetWindowPos(
        hwnd, win32con.HWND_NOTOPMOST, x, y, width, height,
        win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW
    )


def window_app_id(hwnd):
    """Return the Shell's per-window AppUserModelID (not the browser title)."""
    try:
        from win32com.propsys import propsys, pscon
        store = propsys.SHGetPropertyStoreForWindow(hwnd, propsys.IID_IPropertyStore)
        value = store.GetValue(pscon.PKEY_AppUserModel_ID).GetValue()
        return value if isinstance(value, str) and value else None
    except Exception:
        return None


def browser_process_gone(identity):
    try:
        return psutil.Process(identity[0]).create_time() != identity[1]
    except psutil.NoSuchProcess:
        return True
    except (psutil.Error, OSError):
        return False


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)
    ]

    @classmethod
    def parse(cls, value):
        return cls.from_buffer_copy(uuid.UUID(value).bytes_le)


def remove_taskbar_button(hwnd):
    """Use ITaskbarList.DeleteTab; preserve the window's ordinary title bar."""
    if not hwnd or not win32gui.IsWindow(hwnd):
        return False
    ole32 = ctypes.WinDLL("ole32")
    ole32.CoInitializeEx.argtypes = (wintypes.LPVOID, wintypes.DWORD)
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = ()
    ole32.CoUninitialize.restype = None
    ole32.CoCreateInstance.argtypes = (
        ctypes.POINTER(GUID), wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)
    )
    ole32.CoCreateInstance.restype = ctypes.c_long
    init = ole32.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
    if init < 0 and (init & 0xffffffff) != 0x80010106:
        return False
    obj = ctypes.c_void_p()
    vtable = None
    try:
        clsid = GUID.parse("56FDF344-FD6D-11D0-958A-006097C9A090")
        iid = GUID.parse("56FDF342-FD6D-11D0-958A-006097C9A090")
        hr = ole32.CoCreateInstance(ctypes.byref(clsid), None, 1, ctypes.byref(iid), ctypes.byref(obj))
        if hr < 0 or not obj:
            return False
        vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        hr_init = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vtable[3])
        delete_tab = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.HWND)(vtable[5])
        if hr_init(obj) < 0:
            return False
        return delete_tab(obj, hwnd) >= 0
    except Exception:
        return False
    finally:
        if vtable is not None and obj:
            try:
                release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])
                release(obj)
            except Exception:
                pass
        if init >= 0:
            ole32.CoUninitialize()


def matching_restored_player(snapshot, windows):
    """Require exact app identity, video title, a new process and uniqueness."""
    matches = []
    for hwnd in windows:
        identity = window_identity(hwnd)
        if not identity or identity == snapshot["identity"]:
            continue
        try:
            if window_app_id(hwnd) == snapshot["app_id"]:
                matches.append((hwnd, identity))
        except Exception:
            pass
    if len(matches) != 1:
        return None
    hwnd, identity = matches[0]
    try:
        if win32gui.GetWindowText(hwnd).strip() == snapshot["title"]:
            return hwnd, identity
    except Exception:
        pass
    return None


def embedded_start_seconds(url):
    params = parse_qs(urlsplit(url).query)
    value = params.get("start", params.get("t", ["0"]))[0].lower()
    if value.isdigit():
        return min(int(value), 864000)
    match = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", value)
    if match:
        h, m, sec = (int(x or 0) for x in match.groups())
        return min(h * 3600 + m * 60 + sec, 864000)
    return 0


def url_with_time(url, seconds):
    cleaned = youtube_url(url)
    parts = urlsplit(cleaned)
    params = parse_qs(parts.query)
    params.pop("start", None)
    params.pop("t", None)
    if seconds >= 1:
        params["t"] = [str(int(seconds))]
    return "https://www.youtube.com/watch?" + urlencode({k:v[0] for k,v in params.items()})


def accessible_time(text):
    """Parse current time from a clock or a spoken duration."""
    text = str(text or "").strip()
    prefix = re.split(r"\bout of\b|\bof\b|/", text, maxsplit=1, flags=re.I)[0]
    clock = re.search(r"(?<!\d)(\d{1,3}:\d{2}(?::\d{2})?)(?!\d)", prefix)
    if clock:
        seconds = 0
        for part in clock.group(1).split(":"):
            seconds = seconds * 60 + int(part)
        return float(seconds)
    units = re.findall(r"(\d+)\s*(hours?|minutes?|seconds?)\b", prefix, re.I)
    if units:
        return float(sum(int(n)*(3600 if unit.lower().startswith("hour") else
                                   60 if unit.lower().startswith("minute") else 1)
                         for n,unit in units))
    return None


def accessible_time_pair(text):
    """Find a current/total pair, not a standalone duration or percent."""
    text = str(text or "").strip()
    parts = re.split(r"\s+(?:out of|of)\s+|\s*/\s*", text, maxsplit=1, flags=re.I)
    if len(parts) == 2:
        current, total = map(accessible_time, parts)
        if current is not None and total is not None and 0 <= current <= total and total > 0:
            return current, total
    return None


def accessibility_snapshot(hwnd, identity):
    """Inspect the captured Brave window alone, including legacy and ARIA text."""
    result = {"url":None,"seconds":None,"playing":None,"captured":time.monotonic()}
    if auto is None:
        result["error"] = "Install uiautomation to carry over the current video and time."
        return result
    deadline = time.monotonic() + 5.0

    def walk(root, limit=1300):
        nodes = deque([root])
        count = 0
        while nodes and count < limit and time.monotonic() < deadline:
            node = nodes.popleft()
            count += 1
            yield node
            try:
                nodes.extend(node.GetChildren())
            except Exception:
                pass

    def attributes(node, names):
        for name in names:
            try:
                value = getattr(node, name)
                if value is not None and str(value).strip():
                    yield str(value)
            except Exception:
                pass

    def values(node):
        yield from attributes(node, ("Name", "HelpText", "FullDescription", "AriaProperties"))
        for method in ("GetValuePattern", "GetLegacyIAccessiblePattern"):
            try:
                pattern = getattr(node,method)()
                if pattern:
                    yield from attributes(pattern, ("Value", "Name", "Description", "Help"))
            except Exception:
                pass
        try:
            aria = node.GetPropertyValue(30102)  # UIA_AriaPropertiesPropertyId
            if aria:
                yield str(aria)
        except Exception:
            pass

    def put_time(value, source):
        if value is not None and math.isfinite(value) and 0 <= value <= 864000:
            result["seconds"] = float(value)
            result["captured"] = time.monotonic()
            result["time_source"] = source
            return True
        return False

    try:
        if window_identity(hwnd) != identity:
            return result
        with auto.UIAutomationInitializerInThread():
            root = auto.ControlFromHandle(hwnd)
            document = None
            for node in walk(root, 300):
                try:
                    if node.ControlTypeName != "DocumentControl":
                        continue
                    if document is None:
                        document = node
                    for value in values(node):
                        try:
                            result["url"] = youtube_url(value)
                            document = node
                            break
                        except ValueError:
                            pass
                    if result["url"]:
                        break
                    # The first web document in an app window is the watch page.
                    # Do not spend the whole scan on its off-screen descendants.
                    break
                except Exception:
                    pass

            ranges = []
            duration = None
            current_label = None
            fallback_pair = None
            previous_clock = None
            slash_seen = False
            live_badges = []
            search_root = document if document is not None else root
            for node in walk(search_root):
                try:
                    name = (node.Name or "").strip()
                    lower = name.lower()
                    kind = node.ControlTypeName
                    automation_id = str(getattr(node,"AutomationId","") or "").lower()
                    if ("youtube video player" in lower or automation_id == "movie_player") and "video_rect" not in result:
                        try:
                            rect = node.BoundingRectangle
                            if rect.right>rect.left and rect.bottom>rect.top:
                                result["video_rect"] = (rect.left,rect.top,rect.right,rect.bottom)
                        except Exception:
                            pass
                    if kind in ("ButtonControl","TextControl","GroupControl"):
                        live_button=(kind=="ButtonControl" and
                                     (lower in ("live","live now","watch live") or
                                      bool(re.search(r"\b(?:jump|go|return|skip) to live(?: edge)?\b",lower))))
                        if live_button or re.fullmatch(r"(?:jump to live(?: edge)?|go to live|live edge)",lower):
                            result["live"] = True
                        elif lower in ("live","live now","watching live"):
                            try:
                                q=node.BoundingRectangle
                                live_badges.append(((q.left+q.right)//2,(q.top+q.bottom)//2))
                            except Exception:
                                pass
                    if kind == "ButtonControl":
                        if re.fullmatch(r"(play|pause)(\s*\(k\))?",lower):
                            result["playing"] = lower.startswith("pause")
                    if kind == "SliderControl" and "volume" not in lower:
                        is_seek = any(x in lower+" "+automation_id for x in ("seek","progress","timeline","scrub"))
                        for value in values(node):
                            pair = accessible_time_pair(value)
                            if pair:
                                duration = pair[1]
                                if put_time(pair[0], "seek slider timestamp"):
                                    break
                            if is_seek:
                                # ARIA may encode valuetext=... in a property list.
                                match = re.search(r"(?:^|;)valuetext=([^;]+)",value,re.I)
                                parsed = accessible_time(match.group(1) if match else value)
                                if parsed is not None and put_time(parsed,"seek slider text"):
                                    break
                                # Chromium may expose only numeric ARIA values.
                                now_attr=re.search(r"(?:^|;)\s*valuenow=([0-9.]+)",value,re.I)
                                max_attr=re.search(r"(?:^|;)\s*valuemax=([0-9.]+)",value,re.I)
                                if now_attr and max_attr:
                                    try:
                                        now_v,max_v=float(now_attr.group(1)),float(max_attr.group(1))
                                        if max_v>100 and 0<=now_v<=max_v and put_time(now_v,"seek slider ARIA seconds"):
                                            break
                                    except ValueError:
                                        pass
                        if is_seek and result["seconds"] is None:
                            try:
                                pattern = node.GetRangeValuePattern()
                                ranges.append((float(pattern.Value), float(pattern.Minimum), float(pattern.Maximum)))
                            except Exception:
                                pass
                    elif kind in ("TextControl","GroupControl","CustomControl"):
                        if "time-current" in automation_id or lower.startswith("current time"):
                            current_label = accessible_time(name)
                        elif "time-duration" in automation_id or lower.startswith("duration"):
                            duration = accessible_time(name)
                        pair = accessible_time_pair(name)
                        if pair and ("time" in lower or re.fullmatch(r"\s*\d{1,3}:\d{2}(?::\d{2})?\s*/\s*\d{1,3}:\d{2}(?::\d{2})?\s*",name)):
                            fallback_pair = pair
                        if kind == "TextControl":
                            if name == "/" and previous_clock is not None:
                                slash_seen = True
                            elif re.fullmatch(r"\d{1,3}:\d{2}(?::\d{2})?", name):
                                clock = accessible_time(name)
                                if slash_seen and previous_clock is not None and clock is not None and 0 <= previous_clock <= clock:
                                    fallback_pair = (previous_clock,clock)
                                previous_clock, slash_seen = clock, False
                            elif name:
                                previous_clock, slash_seen = None, False
                    if result["seconds"] is not None and result["playing"] is not None and result["url"]:
                        break
                except Exception:
                    pass

            if "video_rect" in result:
                vx,vy,vr,vb=result["video_rect"]
                if any(vx<=px<vr and vy<=py<vb for px,py in live_badges):
                    result["live"]=True
            if result["seconds"] is None:
                if current_label is not None:
                    put_time(current_label,"current-time label")
                elif fallback_pair is not None:
                    duration = fallback_pair[1]
                    put_time(fallback_pair[0],"current/total display")
                elif duration is not None and duration > 0:
                    for value, minimum, maximum in ranges:
                        if minimum == 0 and maximum > 0 and 0 <= value <= maximum:
                            if abs(maximum-duration) <= 2:
                                put_time(value,"time range")
                                break
                            if abs(maximum-100) < 0.001:
                                put_time(value/100*duration,"percentage range and duration")
                                break
            if result["seconds"] is None and not result.get("live"):
                for value,minimum,maximum in ranges:
                    # The YouTube seek control commonly exposes its range
                    # directly in seconds (a 0..100 range is ambiguous).
                    if minimum==0 and 100<maximum<=864000 and 0<=value<=maximum:
                        if put_time(value,"seek slider numerical range"):
                            break
            if result["seconds"] is None and not result.get("live"):
                result["error"] = "The YouTube timestamp was not exposed by accessibility."
    except Exception as exc:
        result["error"] = type(exc).__name__
    if window_identity(hwnd) != identity:
        return {"url":None,"seconds":None,"playing":None,"captured":time.monotonic()}
    return result


def timestamped_link(raw):
    """Require an explicit, valid start timestamp; never substitute zero."""
    url = youtube_url(raw)
    params = parse_qs(urlsplit(url).query)
    value = params.get("t", params.get("start", [""]))[0]
    if not re.fullmatch(r"(?i)(?:\d+|(?=\d)(?:\d+h)?(?:\d+m)?(?:\d+s)?)", value):
        raise ValueError("The copied link does not include a playback timestamp.")
    return url, float(embedded_start_seconds(url))


CAPTURE_COVER_HWND = None
CAPTURE_COVER_PARENT = None


def point_window(hwnd, point):
    """Return the actual child at a point only if it belongs to this app HWND."""
    try:
        child=win32gui.WindowFromPoint(point)
        user32=ctypes.WinDLL("user32",use_last_error=True)
        user32.GetAncestor.argtypes=(wintypes.HWND,wintypes.UINT)
        user32.GetAncestor.restype=wintypes.HWND
        top=user32.GetAncestor(child,2) if child else None
        if top==hwnd:
            return child
        if top and top==CAPTURE_COVER_HWND and win32process.GetWindowThreadProcessId(top)[1]==CAPTURE_COVER_PARENT:
            x1,y1,x2,y2=win32gui.GetWindowRect(hwnd)
            if not (x1<=point[0]<x2 and y1<=point[1]<y2):
                return None
            target=hwnd
            # Resolve the real renderer child using only the owned HWND tree.
            user32.ChildWindowFromPointEx.argtypes=(wintypes.HWND,wintypes.POINT,wintypes.UINT)
            user32.ChildWindowFromPointEx.restype=wintypes.HWND
            for _ in range(8):
                x,y=win32gui.ScreenToClient(target,point)
                next_child=user32.ChildWindowFromPointEx(target,wintypes.POINT(x,y),7)
                if not next_child or next_child==target:
                    break
                target=next_child
            return target if user32.GetAncestor(target,2)==hwnd else None
    except Exception:
        pass
    return None


def packed_point(point):
    return (int(point[0]) & 0xffff) | ((int(point[1]) & 0xffff) << 16)


def activate_player(hwnd, identity):
    """Give foreground focus to the specific player following a tray action."""
    if window_identity(hwnd) != identity:
        return False
    if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
        return False

    def wait_focus(seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if win32gui.GetForegroundWindow() == hwnd:
                return True
            time.sleep(0.025)
        return win32gui.GetForegroundWindow() == hwnd

    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        pass
    if wait_focus(0.25):
        return True

    # The tray popup may own foreground on another GUI thread. Temporarily
    # attach to that thread's input queue, then detach immediately.
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.AttachThreadInput.argtypes = (wintypes.DWORD, wintypes.DWORD, wintypes.BOOL)
    user32.AttachThreadInput.restype = wintypes.BOOL
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    current_thread = kernel32.GetCurrentThreadId()
    attached = []
    try:
        foreground = win32gui.GetForegroundWindow()
        foreground_thread = win32process.GetWindowThreadProcessId(foreground)[0] if foreground else 0
        player_thread = win32process.GetWindowThreadProcessId(hwnd)[0]
        for thread in dict.fromkeys((foreground_thread, player_thread)):
            if thread and thread != current_thread:
                if user32.AttachThreadInput(current_thread, thread, True):
                    attached.append(thread)
        if window_identity(hwnd) == identity:
            win32gui.BringWindowToTop(hwnd)
            try:
                win32gui.SetForegroundWindow(hwnd)
            except Exception:
                pass
    except Exception:
        pass
    finally:
        for thread in reversed(attached):
            user32.AttachThreadInput(current_thread, thread, False)
    return wait_focus(0.45)


def send_window_click(hwnd,identity,point,right=False,context_message=False):
    """Deliver mouse coordinates to the owned window, never the desktop cursor."""
    if window_identity(hwnd)!=identity or win32gui.GetForegroundWindow()!=hwnd:
        return False
    target=point_window(hwnd,point)
    if not target:
        return False
    try:
        if context_message:
            win32gui.PostMessage(target,win32con.WM_CONTEXTMENU,target,packed_point(point))
            return True
        local=win32gui.ScreenToClient(target,point)
        position=packed_point(local)
        down=win32con.WM_RBUTTONDOWN if right else win32con.WM_LBUTTONDOWN
        up=win32con.WM_RBUTTONUP if right else win32con.WM_LBUTTONUP
        flags=win32con.MK_RBUTTON if right else win32con.MK_LBUTTON
        # Intentionally no SetCursorPos, SendInput, or global mouse_event.
        win32gui.PostMessage(target,down,flags,position)
        win32gui.PostMessage(target,up,0,position)
        return True
    except Exception:
        return False


def copy_current_video_link(hwnd, identity, active, video_rect=None):
    """Invoke YouTube's own current-time link command, scoped to our HWND.

    No URL is fetched. Simple text clipboard formats are backed up and restored;
    if the current clipboard contains complex objects, use manual handoff instead.
    """
    if auto is None or not active() or not activate_player(hwnd, identity):
        return None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
    user32.GetClipboardOwner.restype = wintypes.HWND
    sequence = user32.GetClipboardSequenceNumber
    menu_open = False
    copied_sequence = None
    previous_clipboard = None
    clipboard_window = None

    def safe():
        return (active() and window_identity(hwnd) == identity and
                win32gui.GetForegroundWindow() == hwnd and
                bool(win32gui.IsWindowVisible(hwnd)))

    def owns_point(point):
        try:
            return bool(point_window(hwnd,point))
        except Exception:
            return False

    def click(point, right=False, context_message=False):
        return safe() and send_window_click(hwnd,identity,point,right,context_message)

    def dismiss():
        nonlocal menu_open
        if menu_open and safe():
            win32api.keybd_event(win32con.VK_ESCAPE, 0, 0, 0)
            win32api.keybd_event(win32con.VK_ESCAPE, 0, win32con.KEYEVENTF_KEYUP, 0)
        menu_open = False

    def find_command(seconds):
        deadline = time.monotonic() + seconds
        with auto.UIAutomationInitializerInThread():
            while safe() and time.monotonic() < deadline:
                root = auto.ControlFromHandle(hwnd)
                nodes = deque([root])
                try:
                    focus = auto.GetFocusedControl()
                    for _ in range(4):
                        if focus is None:
                            break
                        rect = focus.BoundingRectangle
                        if not owns_point(((rect.left+rect.right)//2,(rect.top+rect.bottom)//2)):
                            break
                        nodes.appendleft(focus)
                        focus = focus.GetParentControl()
                except Exception:
                    pass
                count = 0
                while nodes and count < 1600 and time.monotonic() < deadline:
                    if count % 32 == 0 and not safe():
                        return None
                    node = nodes.popleft()
                    count += 1
                    try:
                        name = " ".join((node.Name or "").strip().lower().split())
                        if name == "copy video url at current time":
                            rect = node.BoundingRectangle
                            if rect.right > rect.left and rect.bottom > rect.top:
                                point = ((rect.left+rect.right)//2, (rect.top+rect.bottom)//2)
                                if owns_point(point) and safe() and sequence()==before:
                                    try:
                                        pattern=node.GetInvokePattern()
                                        if pattern:
                                            pattern.Invoke()
                                            return (point,True)
                                    except Exception:
                                        pass
                                    try:
                                        pattern=node.GetLegacyIAccessiblePattern()
                                        if pattern:
                                            pattern.DoDefaultAction()
                                            return (point,True)
                                    except Exception:
                                        pass
                                    return (point,False)
                        nodes.extend(node.GetChildren())
                    except Exception:
                        pass
                time.sleep(0.06)
        return None

    try:
        before = sequence()
        # Do not use OLE initialization/flush on the UI Automation apartment.
        # Preserve only text-like formats that can be reliably copied back.
        clipboard_window = win32gui.CreateWindowEx(0, "STATIC", "", 0,
                                                   0, 0, 0, 0, 0, 0, 0, None)
        win32clipboard.OpenClipboard(clipboard_window)
        try:
            data = []
            fmt = 0
            while True:
                fmt = win32clipboard.EnumClipboardFormats(fmt)
                if not fmt:
                    break
                if fmt not in (win32con.CF_TEXT,win32con.CF_UNICODETEXT,
                               win32con.CF_OEMTEXT,16):  # CF_LOCALE
                    if fmt < 0xC000:
                        return None
                    name = win32clipboard.GetClipboardFormatName(fmt).lower()
                    if name not in ("html format","uniformresourcelocator","uniformresourcelocatorw",
                                    "text/html","text/plain","text/uri-list",
                                    "chromium web custom mime data format",
                                    "canincludeinclipboardhistory","canuploadtocloudclipboard"):
                        return None
                content = win32clipboard.GetClipboardData(fmt)
                if not isinstance(content,(str,bytes)) or len(content)>1000000:
                    return None
                data.append((fmt,content))
            previous_clipboard = data
            before = sequence()
        finally:
            win32clipboard.CloseClipboard()
        left, top = win32gui.ClientToScreen(hwnd, (0, 0))
        _, _, width, height = win32gui.GetClientRect(hwnd)
        if width < 100 or height < 100:
            return None
        points = []
        if video_rect:
            x1,y1,x2,y2 = video_rect
            if x2>x1 and y2>y1:
                points.append(((x1+x2)//2,(y1+y2)//2))
        # The normal watch-page video is in the upper central content area.
        # A wrong hit only opens a menu; never select by position or index.
        points.extend([(left+int(width*.40),top+int(height*.28)),
                       (left+int(width*.40),top+int(height*.42))])
        item_point = None
        for point in dict.fromkeys(points):
            for context_message in (False,True):
                if not safe() or sequence()!=before:
                    return None
                if not click(point,right=True,context_message=context_message):
                    continue
                menu_open=True
                item_point=find_command(1.2)
                if item_point:
                    break
                dismiss()
            if item_point:
                break
        if not item_point:
            return None
        point,invoked=item_point
        if not invoked:
            if not safe() or sequence()!=before or not click(point):
                return None
        menu_open = False
        deadline = time.monotonic()+1.8
        while time.monotonic()<deadline and active():
            if sequence()!=before:
                try:
                    win32clipboard.OpenClipboard()
                    try:
                        if not win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                            return None
                        current = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
                        read_sequence = sequence()
                        owner = user32.GetClipboardOwner()
                    finally:
                        win32clipboard.CloseClipboard()
                    # Never restore over a change from another application.
                    if owner and win32process.GetWindowThreadProcessId(owner)[1] != identity[0]:
                        return None
                    copied_sequence = read_sequence
                    url, seconds = timestamped_link(str(current).strip())
                    return {"url":url,"seconds":seconds,"captured":time.monotonic(),
                            "time_source":"YouTube current-time link"}
                except ValueError:
                    return None
                except Exception:
                    pass
            time.sleep(.05)
        return None
    except Exception as exc:
        print("Current-time link fallback:",type(exc).__name__,flush=True)
        return None
    finally:
        dismiss()
        if copied_sequence is not None and previous_clipboard is not None and sequence()==copied_sequence:
            try:
                win32clipboard.OpenClipboard(clipboard_window)
                try:
                    if sequence()==copied_sequence:
                        win32clipboard.EmptyClipboard()
                        for fmt,content in previous_clipboard:
                            win32clipboard.SetClipboardData(fmt,content)
                finally:
                    win32clipboard.CloseClipboard()
            except Exception:
                print("Note: the previous clipboard could not be fully restored.",flush=True)
        if clipboard_window:
            try: win32gui.DestroyWindow(clipboard_window)
            except Exception: pass



def media_title_key(value):
    """Normalize the browser's caption and the media session's video title."""
    title=" ".join(str(value or "").split())
    title=re.sub(r"(?i)\s+-\s+Brave$","",title)
    title=re.sub(r"(?i)\s+-\s+YouTube$","",title)
    return title.strip().casefold()


MEDIA_SESSION_QUERY = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$managerType = [Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager, Windows.Media.Control, ContentType=WindowsRuntime]
$mediaType = [Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties, Windows.Media.Control, ContentType=WindowsRuntime]
$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() |
    Where-Object { $_.Name -eq 'AsTask' -and $_.IsGenericMethodDefinition -and
        $_.GetParameters().Count -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' } |
    Select-Object -First 1
if ($null -eq $asTask) { throw 'WinRT task bridge unavailable' }
function Await-Operation($operation,$resultType) {
    $task = $asTask.MakeGenericMethod($resultType).Invoke($null,@($operation))
    if (-not $task.Wait(2000)) { throw 'Media session request timed out' }
    return $task.Result
}
function Normalize-Title([string]$value) {
    $value = ($value -replace '\s+', ' ').Trim()
    $value = $value -replace '(?i)\s+-\s+Brave$',''
    $value = $value -replace '(?i)\s+-\s+YouTube$',''
    return $value.Trim()
}
$manager = Await-Operation ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager, Windows.Media.Control, ContentType=WindowsRuntime]::RequestAsync()) $managerType
$expectedTitle = Normalize-Title $env:YMP_MEDIA_TITLE
$expectedSource = $env:YMP_MEDIA_APPID
$matching = @()
foreach ($session in $manager.GetSessions()) {
    try {
        $source = [string]$session.SourceAppUserModelId
        if (($source -notmatch '(?i)brave') -and
            ([string]::IsNullOrWhiteSpace($expectedSource) -or $source -ine $expectedSource)) { continue }
        $media = Await-Operation ($session.TryGetMediaPropertiesAsync()) $mediaType
        if ((Normalize-Title $media.Title) -ine $expectedTitle) { continue }
        $timeline = $session.GetTimelineProperties()
        $playback = $session.GetPlaybackInfo()
        $rate = $playback.PlaybackRate
        if ($null -eq $rate) { $rate = 1.0 }
        $matching += [ordered]@{
            title = [string]$media.Title
            source = $source
            position = [double]$timeline.Position.TotalSeconds
            start = [double]$timeline.StartTime.TotalSeconds
            end = [double]$timeline.EndTime.TotalSeconds
            age = [double]([DateTimeOffset]::UtcNow - $timeline.LastUpdatedTime).TotalSeconds
            status = [string]$playback.PlaybackStatus
            rate = [double]$rate
        }
    } catch {
        # A disappearing session is not usable.
    }
}
ConvertTo-Json -InputObject @($matching) -Compress
"""
def media_timeline_snapshot(data,window_title,app_id):
    """Validate a unique matching Brave session and a usable finite timeline."""
    if isinstance(data,dict):
        data=[data]
    if not isinstance(data,list):
        return None
    expected=media_title_key(window_title)
    matching=[]
    for item in data:
        if not isinstance(item,dict):
            continue
        source=str(item.get("source","")).casefold()
        if "brave" not in source and (not app_id or source!=str(app_id).casefold()):
            continue
        if media_title_key(item.get("title"))!=expected or not expected:
            continue
        matching.append(item)
    # Never choose between multiple tabs/sessions with identical titles.
    if len(matching)!=1:
        return None
    item=matching[0]
    try:
        position,start,end,age,rate=(float(item[k]) for k in ("position","start","end","age","rate"))
        if not all(math.isfinite(v) for v in (position,start,end,age,rate)):
            return None
        if end<=start or start<0 or end>864000 or not start<=position<=end+2:
            return None
        status=str(item.get("status","")).casefold()
        if status not in ("playing","paused"):
            return None
        if age<-2 or age>max(end-start+120,180):
            return None
        if status=="playing":
            if not 0<rate<=16:
                rate=1.0
            position+=max(0.0,age)*rate
        if position>end+2:
            return None
        return {"seconds":max(start,min(end,position)),"playing":status=="playing",
                "captured":time.monotonic(),"time_source":"Windows media session"}
    except (ValueError,TypeError,KeyError,OverflowError):
        return None


def read_media_session(hwnd,identity):
    """Read Windows' existing playback metadata, without interacting with Brave."""
    if window_identity(hwnd)!=identity:
        return None
    title=win32gui.GetWindowText(hwnd)
    if not media_title_key(title):
        return None
    app_id=window_app_id(hwnd) or ""
    # Use the built-in Windows PowerShell / WinRT bridge. No module installation
    # or user-visible window, and no clipboard/pause/keyboard interaction.
    system_root=Path(os.environ.get("SystemRoot",r"C:\Windows"))
    powershell=system_root/"System32"/"WindowsPowerShell"/"v1.0"/"powershell.exe"
    if not powershell.is_file():
        return None
    env=os.environ.copy()
    env["YMP_MEDIA_TITLE"]=title
    env["YMP_MEDIA_APPID"]=app_id
    command=base64.b64encode(MEDIA_SESSION_QUERY.encode("utf-16-le")).decode("ascii")
    try:
        completed=subprocess.run([str(powershell),"-NoLogo","-NoProfile","-NonInteractive",
                                  "-EncodedCommand",command],
            stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
            timeout=3,check=True,env=env,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        data=json.loads(completed.stdout.decode("utf-8-sig"))
        if window_identity(hwnd)!=identity or win32gui.GetWindowText(hwnd)!=title:
            return None
        return media_timeline_snapshot(data,title,app_id)
    except (OSError,subprocess.SubprocessError,ValueError,UnicodeError):
        return None


def history_renderer_windows(hwnd):
    """Restrict all accessibility queries to the mini-player's own renderer."""
    renderers = []
    def collect(child, _):
        try:
            if win32gui.GetClassName(child) == "Chrome_RenderWidgetHostHWND":
                renderers.append(child)
        except Exception:
            pass
        return True
    try:
        win32gui.EnumChildWindows(hwnd, collect, None)
    except Exception:
        pass
    return sorted(renderers, key=lambda child: not win32gui.IsWindowVisible(child))


def history_document_url(value):
    if not isinstance(value, str):
        return None
    try:
        # A document value can be a watch URL, but never a thumbnail or
        # recommendation. Reject non-URL text, even if it resembles a title.
        if not value.strip().lower().startswith(("http://", "https://")):
            return None
        return youtube_url(value)
    except ValueError:
        return None


def history_document_matches(name, caption):
    name = str(name or "").strip()
    return (not name.lower().removesuffix(" - brave").endswith(" - youtube")
            or media_title_key(name) == media_title_key(caption))


def history_msaa_url(hwnd, caption, active, diagnostics):
    """Use Chromium's MSAA document accValue instead of the UIA bridge."""
    try:
        import comtypes
        from comtypes import GUID as COM_GUID, COMMETHOD, HRESULT, BSTR
        from comtypes.automation import IDispatch, VARIANT
        from ctypes import POINTER, byref, c_long

        class HistoryAccessible(IDispatch):
            _iid_ = COM_GUID("{618736E0-3C3D-11CF-810C-00AA00389B71}")
            # IAccessible's first seven slots after IDispatch. Names are
            # local; declarations preserve the native vtable and ABI.
            _methods_ = [
                COMMETHOD([], HRESULT, "AccParent", (["out"], POINTER(POINTER(IDispatch)), "parent")),
                COMMETHOD([], HRESULT, "AccChildCount", (["out"], POINTER(c_long), "count")),
                COMMETHOD([], HRESULT, "AccChild", (["in"], VARIANT, "child"),
                          (["out"], POINTER(POINTER(IDispatch)), "dispatch")),
                COMMETHOD([], HRESULT, "AccName", (["in"], VARIANT, "child"),
                          (["out"], POINTER(BSTR), "name")),
                COMMETHOD([], HRESULT, "AccValue", (["in"], VARIANT, "child"),
                          (["out"], POINTER(BSTR), "value")),
                COMMETHOD([], HRESULT, "AccDescription", (["in"], VARIANT, "child"),
                          (["out"], POINTER(BSTR), "description")),
                COMMETHOD([], HRESULT, "AccRole", (["in"], VARIANT, "child"),
                          (["out"], POINTER(VARIANT), "role")),
            ]

        oleacc = ctypes.OleDLL("oleacc")
        get_object = oleacc.AccessibleObjectFromWindow
        get_object.argtypes = (wintypes.HWND, wintypes.DWORD, POINTER(COM_GUID),
                               POINTER(POINTER(HistoryAccessible)))
        get_object.restype = HRESULT
        accessible_children = oleacc.AccessibleChildren
        accessible_children.argtypes = (POINTER(HistoryAccessible), c_long, c_long,
                                        POINTER(VARIANT), POINTER(c_long))
        accessible_children.restype = HRESULT
        roots = history_renderer_windows(hwnd) + [hwnd]
        deadline = time.monotonic() + 5.0
        documents = 0
        for root in roots:
            if not active() or time.monotonic() >= deadline:
                break
            try:
                acc = POINTER(HistoryAccessible)()
                # OBJID_CLIENT, IID_IAccessible. Does not activate the window.
                get_object(root, 0xFFFFFFFC, byref(HistoryAccessible._iid_), byref(acc))
                if not acc:
                    continue
            except Exception:
                continue
            nodes = deque([acc])
            visited = 0
            while nodes and visited < 120 and time.monotonic() < deadline and active():
                node = nodes.popleft()
                visited += 1
                try:
                    role = node.AccRole(VARIANT(0))
                    role = getattr(role, "value", role)
                    # ROLE_SYSTEM_DOCUMENT. A document without a URL is not
                    # traversed, so embedded frames/links cannot be selected.
                    if role == 0x0F:
                        documents += 1
                        name = node.AccName(VARIANT(0))
                        if history_document_matches(name, caption):
                            url = history_document_url(node.AccValue(VARIANT(0)))
                            if url:
                                diagnostics.append("MSAA document URL")
                                return url
                        continue
                    count = min(100, max(0, int(node.AccChildCount())))
                    if not count:
                        continue
                    items = (VARIANT * count)()
                    obtained = c_long()
                    accessible_children(node, 0, count, items, byref(obtained))
                    for i in range(min(count, max(0, obtained.value))):
                        try:
                            # Only object children can be web documents.
                            if items[i].vt != 9:  # VT_DISPATCH
                                continue
                            child = items[i].value
                            interface = getattr(child, "_comobj", child)
                            nodes.append(interface.QueryInterface(HistoryAccessible))
                        except Exception:
                            pass
                except Exception:
                    pass
        diagnostics.append("MSAA documents=" + str(documents))
    except Exception as exc:
        diagnostics.append("MSAA " + type(exc).__name__)
    return None


def history_uia_url(hwnd, caption, active, diagnostics):
    global auto
    try:
        import uiautomation as auto
        with auto.UIAutomationInitializerInThread():
            deadline = time.monotonic() + 4.0
            documents = 0
            roots = history_renderer_windows(hwnd) + [hwnd]
            for root in roots:
                if not active() or time.monotonic() >= deadline:
                    break
                try:
                    nodes = deque([auto.ControlFromHandle(root)])
                except Exception:
                    continue
                count = 0
                while nodes and count < 240 and time.monotonic() < deadline and active():
                    node = nodes.popleft()
                    count += 1
                    try:
                        if (node.ControlTypeName == "DocumentControl" or
                                str(getattr(node, "AutomationId", "")).lower() == "rootwebarea"):
                            documents += 1
                            if not history_document_matches(node.Name, caption):
                                continue
                            candidates = []
                            for prop in (30045, 30093):
                                try:
                                    candidates.append(node.GetPropertyValue(prop))
                                except Exception:
                                    pass
                            for attr in ("Name", "HelpText", "FullDescription"):
                                try:
                                    candidates.append(getattr(node, attr))
                                except Exception:
                                    pass
                            for method in ("GetValuePattern", "GetLegacyIAccessiblePattern"):
                                try:
                                    pattern = getattr(node, method)()
                                    if pattern:
                                        candidates.append(pattern.Value)
                                except Exception:
                                    pass
                            for value in candidates:
                                url = history_document_url(value)
                                if url:
                                    diagnostics.append("UIA document URL")
                                    return url
                            continue
                        nodes.extend(node.GetChildren())
                    except Exception:
                        pass
            diagnostics.append("UIA documents=" + str(documents))
    except Exception as exc:
        diagnostics.append("UIA " + type(exc).__name__)
    return None


def history_probe_worker_main(args):
    """Read only the mini-player's document URL, without sending input."""
    hwnd, pid, created, parent_pid = int(args[0]), int(args[1]), float(args[2]), int(args[3])
    output = Path(args[4])
    identity = (pid, created)
    def active():
        return psutil.pid_exists(parent_pid) and window_identity(hwnd) == identity
    if not active():
        return
    caption = win32gui.GetWindowText(hwnd).strip()
    diagnostics = ["renderer windows=" + str(len(history_renderer_windows(hwnd)))]
    url = history_msaa_url(hwnd, caption, active, diagnostics)
    if not url and active():
        url = history_uia_url(hwnd, caption, active, diagnostics)
    if active() and win32gui.GetWindowText(hwnd).strip() == caption:
        temp = output.with_suffix(".tmp")
        temp.write_text(json.dumps({"url": url, "caption": caption,
                                    "diagnostics": "; ".join(diagnostics)}), encoding="utf-8")
        os.replace(temp, output)


def capture_worker_main(args):
    global auto
    hwnd,pid,created,parent_pid=int(args[0]),int(args[1]),float(args[2]),int(args[3])
    output=Path(args[4])
    known_url=args[5] if len(args)>5 else ""
    known_title=args[6] if len(args)>6 else ""
    identity=(pid,created)
    def active():
        return psutil.pid_exists(parent_pid) and window_identity(hwnd)==identity
    def publish(capture):
        temporary=output.with_suffix(".tmp")
        temporary.write_text(json.dumps(capture),encoding="utf-8")
        os.replace(temporary,output)
    if not active():
        return
    initial_title=win32gui.GetWindowText(hwnd)
    # Existing URL is reusable only when the native caption matches the
    # original video, including the YouTube suffix. Do not infer a new URL
    # from a video title or inspect the user's browsing history.
    if (not known_title or not known_url or
        initial_title.strip().casefold().removesuffix(" - brave").strip()!=
        known_title.strip().casefold().removesuffix(" - brave").strip()):
        known_url=""
    else:
        try:
            known_url=youtube_url(known_url)
        except ValueError:
            known_url=""
    media=read_media_session(hwnd,identity)
    if not active() or win32gui.GetWindowText(hwnd)!=initial_title:
        return
    if media and known_url:
        media["url"]=known_url
        publish(media)
        return
    # Passive accessibility read, only if necessary. No focus change,
    # virtual right-click, menu, clipboard operation or pause command.
    try:
        import uiautomation as auto
    except Exception:
        auto=None
    capture=accessibility_snapshot(hwnd,identity)
    if not active() or win32gui.GetWindowText(hwnd)!=initial_title:
        return
    if not capture.get("url") and known_url:
        capture["url"]=known_url
    if capture.get("seconds") is None:
        if media is None and capture.get("url") and not capture.get("live"):
            media=read_media_session(hwnd,identity)
        if media and time.monotonic()-media["captured"]<6:
            capture.update(media)
            capture.pop("error",None)
    publish(capture)


def masked_copy_worker_main(args):
    global auto,CAPTURE_COVER_HWND,CAPTURE_COVER_PARENT
    hwnd,pid,created,parent_pid=int(args[0]),int(args[1]),float(args[2]),int(args[3])
    output=Path(args[4])
    cover=int(args[5])
    identity=(pid,created)
    CAPTURE_COVER_HWND=cover or None
    CAPTURE_COVER_PARENT=parent_pid
    def active():
        try:
            if not (psutil.pid_exists(parent_pid) and window_identity(hwnd)==identity
                    and win32gui.IsWindowVisible(hwnd) and not win32gui.IsIconic(hwnd)):
                return False
            # Cover zero means screenshot concealment was unavailable.
            # Use the same scoped player operation without a cover.
            return not cover or (win32gui.IsWindow(cover) and win32gui.IsWindowVisible(cover)
                    and win32process.GetWindowThreadProcessId(cover)[1]==parent_pid)
        except Exception:
            return False
    try:
        import uiautomation as auto
    except Exception:
        return
    if not active():
        return
    observed=accessibility_snapshot(hwnd,identity)
    if observed.get("live"):
        result=observed
    elif observed.get("seconds") is not None and observed.get("url"):
        result=observed
    else:
        result=copy_current_video_link(hwnd,identity,active,observed.get("video_rect"))
        if result is None and (observed.get("live") or observed.get("url")):
            result=observed
    if result and active():
        tmp=output.with_suffix(".tmp")
        tmp.write_text(json.dumps(result),encoding="utf-8")
        os.replace(tmp,output)


def autoplay_worker_main(args):
    """Try the mini player's accessible Play control in a separate process."""
    global auto
    hwnd,pid,created,parent_pid=int(args[0]),int(args[1]),float(args[2]),int(args[3])
    attempt=int(args[4])
    identity=(pid,created)
    def active():
        return (psutil.pid_exists(parent_pid) and window_identity(hwnd)==identity
                and bool(win32gui.IsWindowVisible(hwnd)))
    if not active():
        return
    try:
        import uiautomation as auto
    except Exception:
        return
    deadline=time.monotonic()+3.0
    try:
        with auto.UIAutomationInitializerInThread():
            nodes=deque([auto.ControlFromHandle(hwnd)])
            count=0
            while nodes and count<900 and time.monotonic()<deadline:
                if count%20==0 and not active():
                    return
                node=nodes.popleft()
                count+=1
                try:
                    name=" ".join((node.Name or "").strip().lower().split())
                    kind=node.ControlTypeName
                    if kind=="ButtonControl" and re.fullmatch(r"play(?: video| \(k\))?",name):
                        rect=node.BoundingRectangle
                        point=((rect.left+rect.right)//2,(rect.top+rect.bottom)//2)
                        x1,y1,x2,y2=win32gui.GetWindowRect(hwnd)
                        if not active() or not (x1<=point[0]<x2 and y1<=point[1]<y2) or not node.IsEnabled:
                            continue
                        # A first attempt uses the native accessible action.
                        if attempt==1 or win32gui.GetForegroundWindow()!=hwnd:
                            try:
                                pattern=node.GetInvokePattern()
                                if pattern:
                                    pattern.Invoke()
                                    return
                            except Exception:
                                pass
                            if send_window_click(hwnd,identity,point):
                                return
                        else:
                            # A physical keyboard activation is allowed only
                            # after focusing this very Play control. It moves
                            # no mouse and never targets a different app.
                            try:
                                node.SetFocus()
                                focused=auto.GetFocusedControl()
                                focused_name=" ".join((focused.Name or "").strip().lower().split())
                                focus_rect=focused.BoundingRectangle
                                focus_point=((focus_rect.left+focus_rect.right)//2,
                                             (focus_rect.top+focus_rect.bottom)//2)
                                if (active() and win32gui.GetForegroundWindow()==hwnd
                                        and re.fullmatch(r"play(?: video| \(k\))?",focused_name)
                                        and point_window(hwnd,focus_point)):
                                    win32api.keybd_event(win32con.VK_RETURN,0,0,0)
                                    win32api.keybd_event(win32con.VK_RETURN,0,win32con.KEYEVENTF_KEYUP,0)
                                    return
                            except Exception:
                                pass
                            if send_window_click(hwnd,identity,point):
                                return
                    nodes.extend(node.GetChildren())
                except Exception:
                    pass
    except Exception:
        pass


def embed_page(session, origin):
    vid = parse_qs(urlsplit(session["url"]).query)["v"][0]
    options = {
        "enablejsapi": "1", "origin": origin, "autoplay": "0",
        "controls": "1", "playsinline": "1", "fs": "1",
    }
    if not session.get("live") and embedded_start_seconds(session["url"]):
        options["start"]=str(embedded_start_seconds(session["url"]))
    original = parse_qs(urlsplit(session["url"]).query)
    if original.get("list"):
        options["list"] = original["list"][0]
    src = "https://www.youtube.com/embed/" + vid + "?" + urlencode(options)
    return """<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="strict-origin-when-cross-origin">
<title>""" + html.escape(session["marker"]) + """</title>
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#000}
iframe{display:block;border:0;width:100%;height:100%}</style></head>
<body><iframe id="player" title="YouTube video player" src='""" + html.escape(src, quote=True) + """'
allow="autoplay; encrypted-media; picture-in-picture; fullscreen"
referrerpolicy="strict-origin-when-cross-origin" allowfullscreen></iframe>
<script>
let player=null, ready=false, error=0, attached=false, startSent=false, blocked=false, everPlayed=false;
let startTarget=0, startVideo='', wantPlay=false, corrected=false, startAt=0, cueAfterBlock=false, reporting=false, liveStart=false;
const videoId=""" + json.dumps(vid) + """;
const generation=""" + json.dumps(session.get("generation",0)) + """;
const base=location.pathname.endsWith('/') ? location.pathname.slice(0,-1) : location.pathname;
const initialTitle=""" + json.dumps(session.get("title") or "YouTube Mini Player").replace("<","\\u003c") + """;
function snapshot(){
  let seconds=0, url='', title='', state=-1, live=false, liveKnown=false;
  if (player && ready) {
    try { seconds=player.getCurrentTime()||0; } catch(e){}
    try { url=player.getVideoUrl()||''; } catch(e){}
    try { const v=player.getVideoData(); title=v?.title||''; live=v?.isLive===true;
          liveKnown=typeof v?.isLive==='boolean' && !!title; } catch(e){}
    try { state=player.getPlayerState(); } catch(e){}
  }
  return {generation,ready,error,seconds,url,title,state,blocked,everPlayed,startSent,live,liveKnown};
}
async function report(){
  if(reporting)return;
  reporting=true;
  const data=snapshot();
  try {
    const r=await fetch(base+'/report',{method:'POST',headers:{'Content-Type':'application/json'},
       cache:'no-store',body:JSON.stringify(data)});
    if(r.ok){
      const command=await r.json();
      if(command.generation!==generation){location.reload();return;}
      attached=!!command.attached;
      if(attached){
        document.title=data.title ? data.title+' - YouTube' : initialTitle;
        if(ready && !startSent && !error){
          startSent=true;
          startTarget=Number.isFinite(command.start_seconds)?Math.max(0,command.start_seconds):0;
          startVideo=videoId; liveStart=!!command.live;
          wantPlay=!!command.want_play;
          startAt=performance.now();
          try {
            const request={videoId:startVideo};
            if(!command.live)request.startSeconds=startTarget;
            if(wantPlay){
              player.getIframe().focus();
              player.loadVideoById(request);
            } else {
              player.cueVideoById(request);
            }
          } catch(e){}
        } else if(startSent && wantPlay && data.state===1 && !corrected &&
                  performance.now()-startAt<12000 && startTarget>10){
          // Some player versions report an initial zero before metadata is
          // ready. Correct once only if playback actually began at the start.
          if(data.seconds>=0 && data.seconds<Math.min(5,startTarget/3)){
            corrected=true;
            try { player.seekTo(startTarget,true); } catch(e){}
          } else if(Math.abs(data.seconds-startTarget)<10){
            corrected=true;
          }
        }
      }
    }
  } catch(e){} finally { reporting=false; }
}
window.onYouTubeIframeAPIReady=function(){
  player=new YT.Player('player',{events:{
    onReady:function(){ready=true;report();},
    onError:function(e){error=Number(e.data)||5;report();},
    onStateChange:function(e){if(e.data===1){blocked=false;everPlayed=true;} report();},
    onAutoplayBlocked:function(){
      blocked=true;
      if(startSent && wantPlay && !cueAfterBlock && !everPlayed){
        cueAfterBlock=true;
        // A real play gesture can now begin from the requested position
        // even if the browser prevented scripted autoplay.
        try { const request={videoId:startVideo}; if(!liveStart)request.startSeconds=startTarget; player.cueVideoById(request); } catch(e){}
      }
      try{player.getIframe().focus();}catch(e){}
      report();
    }
  }});
};
// Poll quickly during startup, then return to the ordinary reporting rate.
async function poll(){await report();setTimeout(poll,everPlayed?1000:200);}
poll();
document.addEventListener('visibilitychange',report);
</script><script src="https://www.youtube.com/iframe_api"></script></body></html>"""


class EmbedHost(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), EmbedRequestHandler)
        self.lock = threading.Lock()
        self.sessions = {}
        self.origin = "http://127.0.0.1:" + str(self.server_address[1])
        self.worker = threading.Thread(target=self.serve_forever, daemon=True, name="MiniPlayerEmbedHost")
        self.worker.start()

    def create(self, url, title, want_play=True, live=False, without_time=False):
        token = secrets.token_hex(24)
        marker = "YouTube Mini Player [" + token[:10] + "]"
        with self.lock:
            self.sessions[token] = {"url":url,"title":title,"marker":marker,
                                    "attached":False,"ready":False,"error":0,
                                    "seconds":0.0,"video_url":"","video_title":"",
                                    "want_play":bool(want_play),"start_seconds":embedded_start_seconds(url),
                                    "blocked":False,"playback_state":-1,"reported_at":0.0,
                                    "ever_played":False,"start_sent":False,
                                    "generation":0,"live":bool(live),"live_known":bool(live),"without_time":bool(without_time)}
        return token, marker, self.origin + "/youtube-mini-player/" + token

    def replace_video(self, token, url):
        # The current document will notice the new generation and reload
        # within its existing Brave app window. Ignore old in-flight reports.
        with self.lock:
            session=self.sessions.get(token)
            if not session or not session["attached"]:
                return False
            session.update(url=url,title=None,ready=False,error=0,seconds=0.0,
                           video_url="",video_title="",want_play=True,
                           start_seconds=embedded_start_seconds(url),blocked=False,
                           playback_state=-1,reported_at=0.0,ever_played=False,
                           start_sent=False,live=False,live_known=False,without_time=False,
                           generation=session["generation"]+1)
            return True

    def state(self, token):
        with self.lock:
            session = self.sessions.get(token)
            return dict(session) if session else None

    def attach(self, token, start_seconds=None):
        with self.lock:
            if token in self.sessions:
                session = self.sessions[token]
                session["attached"] = True
                if start_seconds is not None:
                    session["start_seconds"] = max(0.0,min(float(start_seconds),864000))

    def discard(self, token):
        if token:
            with self.lock:
                self.sessions.pop(token, None)

    def stop(self):
        self.shutdown()
        self.server_close()


class EmbedRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def lookup(self):
        if self.headers.get("Host") != self.server.origin.split("://",1)[1]:
            return None, None, None
        match = re.fullmatch(r"/youtube-mini-player/([a-f0-9]{48})(/report)?", urlsplit(self.path).path)
        if not match:
            return None, None, None
        token, route = match.groups()
        return token, route, self.server.state(token)

    def respond(self, data, kind):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(data)
        except OSError:
            pass

    def do_GET(self):
        token, route, session = self.lookup()
        if not session or route:
            self.send_error(404)
            return
        self.respond(embed_page(session,self.server.origin).encode("utf-8"), "text/html; charset=utf-8")

    def do_POST(self):
        token, route, session = self.lookup()
        if not session or route != "/report" or self.headers.get("Origin") not in (None,self.server.origin):
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length","0"))
            if not 0 < length <= 8192:
                raise ValueError
            data = json.loads(self.rfile.read(length))
            if not isinstance(data,dict):
                raise ValueError
            seconds = float(data.get("seconds",0))
            if not math.isfinite(seconds):
                seconds=0
            error = int(data.get("error",0))
            playback_state = int(data.get("state",-1))
            title = str(data.get("title",""))[:500]
            video_url = ""
            if data.get("url"):
                try:
                    video_url = youtube_url(str(data["url"]))
                except ValueError:
                    pass
        except (ValueError,TypeError,OverflowError):
            self.send_error(400)
            return
        with self.server.lock:
            state = self.server.sessions.get(token)
            if state is None:
                self.send_error(404)
                return
            if data.get("generation") != state["generation"]:
                command={"generation":state["generation"]}
                self.respond(json.dumps(command).encode("utf-8"), "application/json")
                return
            state["live"]=state["live"] or bool(data.get("live",False))
            state["live_known"]=state["live_known"] or bool(data.get("liveKnown",False))
            state["ready"] = bool(data.get("ready"))
            state["error"] = error
            state["seconds"] = max(0,min(seconds,864000))
            state["blocked"] = bool(data.get("blocked",False))
            state["ever_played"] = state["ever_played"] or bool(data.get("everPlayed",False))
            state["start_sent"] = bool(data.get("startSent",False))
            state["playback_state"] = playback_state
            state["reported_at"] = time.monotonic()
            if video_url:
                if history_key(video_url) != history_key(state["video_url"]):
                    state["video_title"] = ""
                state["video_url"] = video_url
            if title and video_url:
                state["video_title"] = title
            command = {"attached":state["attached"],"want_play":state["want_play"],
                       "start_seconds":state["start_seconds"],"generation":state["generation"],
                       "live":state["live"] or state["without_time"]}
        self.respond(json.dumps(command).encode("utf-8"), "application/json")


def video_icon(size=64):
    """Render at 4x the requested resolution, then antialias exactly once."""
    size = max(16, int(size))
    n = size * 4
    image = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    def px(value):
        return round(value * n / 64)
    draw.rounded_rectangle(
        (px(4), px(12), px(60)-1, px(52)-1),
        radius=px(10), fill=(255, 0, 40, 255)
    )
    draw.polygon(
        ((px(26), px(22)), (px(26), px(42)), (px(43), px(32))),
        fill=(255, 255, 255, 255)
    )
    return image.resize((size, size), Image.Resampling.LANCZOS)


def tray_image():
    return video_icon(64)


def windows_dark_theme():
    try:
        path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


_native_menu_theme_api = None
_native_menu_theme_mode = None


def windows_high_contrast():
    class HIGHCONTRASTW(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwFlags", wintypes.DWORD),
                    ("lpszDefaultScheme", wintypes.LPWSTR)]

    try:
        info = HIGHCONTRASTW()
        info.cbSize = ctypes.sizeof(info)
        query = ctypes.windll.user32.SystemParametersInfoW
        query.argtypes = (wintypes.UINT, wintypes.UINT, wintypes.LPVOID, wintypes.UINT)
        query.restype = wintypes.BOOL
        if query(0x0042, info.cbSize, ctypes.byref(info), 0):  # SPI_GETHIGHCONTRAST
            return bool(info.dwFlags & 1)
    except Exception:
        pass
    return False


def apply_native_menu_theme():
    """Match the Windows app theme for this process's native popup menus."""
    global _native_menu_theme_api, _native_menu_theme_mode
    try:
        version = sys.getwindowsversion()
        # Ordinal 135 has a different signature on Windows 10 1809.
        # SetPreferredAppMode is available on 1903 and later.
        if version.major != 10 or version.build < 18362:
            return
        if _native_menu_theme_api is False:
            return
        if _native_menu_theme_api is None:
            try:
                dll = ctypes.WinDLL("uxtheme.dll", use_last_error=True)
                preferred = dll[135]  # SetPreferredAppMode
                preferred.argtypes = (ctypes.c_int,)
                preferred.restype = ctypes.c_int
                flush = dll[136]  # FlushMenuThemes
                flush.argtypes = ()
                flush.restype = None
                _native_menu_theme_api = (dll, preferred, flush)
            except (OSError, AttributeError):
                _native_menu_theme_api = False
                return
        # Do not override the accessibility scheme when High Contrast is on.
        mode = 0 if windows_high_contrast() else (2 if windows_dark_theme() else 3)
        if mode != _native_menu_theme_mode:
            _, preferred, flush = _native_menu_theme_api
            preferred(mode)
            flush()
            _native_menu_theme_mode = mode
    except Exception:
        # These optional Windows theme exports are not a public API.
        # Keep the original native menus usable on unsupported builds.
        pass


def tk_window_handle(root):
    """Tk's native title bar belongs to its outer Win32 wrapper HWND."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
    user32.GetAncestor.restype = wintypes.HWND
    hwnd = root.winfo_id()
    return user32.GetAncestor(hwnd, 2) or hwnd  # GA_ROOT


def window_dpi(root):
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetDpiForWindow.argtypes = (wintypes.HWND,)
        user32.GetDpiForWindow.restype = wintypes.UINT
        dpi = user32.GetDpiForWindow(tk_window_handle(root))
        if dpi:
            return int(dpi)
    except (OSError, AttributeError):
        pass
    return max(96, round(root.winfo_fpixels("1i")))


def set_dark_titlebar(root, dark):
    try:
        hwnd = tk_window_handle(root)
        dwm = ctypes.WinDLL("dwmapi", use_last_error=True)
        dwm.DwmSetWindowAttribute.argtypes = (
            wintypes.HWND, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD
        )
        dwm.DwmSetWindowAttribute.restype = ctypes.c_long
        mode = ctypes.c_int(int(dark))
        for attribute in (20, 19):  # Windows 11/current Windows 10, then older Windows 10
            if dwm.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(mode), ctypes.sizeof(mode)) == 0:
                break
        win32gui.SetWindowPos(
            hwnd, 0, 0, 0, 0, 0,
            win32con.SWP_FRAMECHANGED | win32con.SWP_NOMOVE |
            win32con.SWP_NOSIZE | win32con.SWP_NOZORDER |
            win32con.SWP_NOACTIVATE
        )
        win32gui.RedrawWindow(hwnd, None, None, win32con.RDW_FRAME | win32con.RDW_INVALIDATE | win32con.RDW_UPDATENOW)
    except Exception:
        pass


def get_work_area(hwnd=None, point=None):
    if point is not None:
        monitor = win32api.MonitorFromPoint(point,win32con.MONITOR_DEFAULTTONEAREST)
    else:
        monitor = win32api.MonitorFromWindow(hwnd,win32con.MONITOR_DEFAULTTONEAREST)
    return win32api.GetMonitorInfo(monitor)["Work"]


def dialog_position(rect, work, margin, placement="clamp"):
    left,top,right,bottom = rect
    wl,wt,wr,wb = work
    width,height = right-left,bottom-top
    if placement == "corner":
        x,y = wr-width-margin,wb-height-margin
    elif placement == "center":
        x,y = wl+(wr-wl-width)//2,wt+(wb-wt-height)//2
    else:
        x,y = left,top
    return (max(wl,min(x,wr-width)), max(wt,min(y,wb-height)))


def keep_dialog_in_work_area(win, placement="clamp", point=None):
    if not win.winfo_exists() or win.state()=="withdrawn":
        return
    try:
        hwnd = tk_window_handle(win)
        rect = win32gui.GetWindowRect(hwnd)
        work = get_work_area(hwnd,point)
        margin = max(1,round(12*window_dpi(win)/96))
        x,y = dialog_position(rect,work,margin,placement)
        if (x,y) != rect[:2]:
            win32gui.SetWindowPos(hwnd,0,x,y,0,0,win32con.SWP_NOSIZE |
                                  win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE)
    except Exception:
        pass


class HistoryDragPreview:
    """Click-through native drag image or insertion marker, on the tray thread."""
    def __init__(self, owner, rect, color=None, alpha=255):
        self.hwnd = None
        self.size = (rect[2] - rect[0], rect[3] - rect[1])
        self.position = None
        width, height = self.size
        if width <= 0 or height <= 0:
            raise ValueError("Invalid drag preview size.")
        gdi = ctypes.windll.gdi32
        user32 = ctypes.windll.user32

        class BLENDFUNCTION(ctypes.Structure):
            _fields_ = [("BlendOp", wintypes.BYTE), ("BlendFlags", wintypes.BYTE),
                        ("SourceConstantAlpha", wintypes.BYTE), ("AlphaFormat", wintypes.BYTE)]

        gdi.CreateCompatibleDC.argtypes = (wintypes.HDC,)
        gdi.CreateCompatibleDC.restype = wintypes.HDC
        gdi.CreateCompatibleBitmap.argtypes = (wintypes.HDC, ctypes.c_int, ctypes.c_int)
        gdi.CreateCompatibleBitmap.restype = wintypes.HBITMAP
        gdi.SelectObject.argtypes = (wintypes.HDC, wintypes.HANDLE)
        gdi.SelectObject.restype = wintypes.HANDLE
        gdi.BitBlt.argtypes = (wintypes.HDC, ctypes.c_int, ctypes.c_int,
                               ctypes.c_int, ctypes.c_int, wintypes.HDC,
                               ctypes.c_int, ctypes.c_int, wintypes.DWORD)
        gdi.BitBlt.restype = wintypes.BOOL
        gdi.DeleteObject.argtypes = (wintypes.HANDLE,)
        gdi.DeleteObject.restype = wintypes.BOOL
        gdi.DeleteDC.argtypes = (wintypes.HDC,)
        gdi.DeleteDC.restype = wintypes.BOOL
        update = user32.UpdateLayeredWindow
        update.argtypes = (wintypes.HWND, wintypes.HDC, ctypes.POINTER(wintypes.POINT),
                           ctypes.POINTER(wintypes.SIZE), wintypes.HDC,
                           ctypes.POINTER(wintypes.POINT), wintypes.DWORD,
                           ctypes.POINTER(BLENDFUNCTION), wintypes.DWORD)
        update.restype = wintypes.BOOL
        screen = win32gui.GetDC(0)
        memory = bitmap = previous = brush = None
        try:
            memory = gdi.CreateCompatibleDC(screen)
            bitmap = gdi.CreateCompatibleBitmap(screen, width, height)
            if not memory or not bitmap:
                raise OSError("Could not allocate the drag preview.")
            previous = gdi.SelectObject(memory, bitmap)
            if not previous:
                raise OSError("Could not select the drag preview bitmap.")
            if color is None:
                # Copy only the selected menu row, including its actual title,
                # checkmark, colors and DPI-dependent font.
                if not gdi.BitBlt(memory, 0, 0, width, height, screen,
                                  rect[0], rect[1], 0x40CC0020):  # SRCCOPY | CAPTUREBLT
                    raise OSError("Could not copy the history row.")
            else:
                brush = win32gui.CreateSolidBrush(color)
                win32gui.FillRect(memory, (0, 0, width, height), brush)
            self.hwnd = win32gui.CreateWindowEx(
                win32con.WS_EX_LAYERED | win32con.WS_EX_TRANSPARENT |
                win32con.WS_EX_TOOLWINDOW | win32con.WS_EX_NOACTIVATE |
                win32con.WS_EX_TOPMOST,
                "STATIC", "", win32con.WS_POPUP | win32con.WS_DISABLED,
                rect[0], rect[1], width, height, owner, 0,
                win32api.GetModuleHandle(None), None)
            destination = wintypes.POINT(rect[0], rect[1])
            size = wintypes.SIZE(width, height)
            origin = wintypes.POINT(0, 0)
            blend = BLENDFUNCTION(0, 0, alpha, 0)
            if not update(self.hwnd, screen, ctypes.byref(destination), ctypes.byref(size),
                          memory, ctypes.byref(origin), 0, ctypes.byref(blend), 2):  # ULW_ALPHA
                raise OSError("Could not create the layered drag image.")
        except Exception:
            self.destroy()
            raise
        finally:
            if previous and memory:
                gdi.SelectObject(memory, previous)
            if bitmap:
                gdi.DeleteObject(bitmap)
            if brush:
                win32gui.DeleteObject(brush)
            if memory:
                gdi.DeleteDC(memory)
            win32gui.ReleaseDC(0, screen)

    def show_at(self, x, y):
        position = (x, y)
        if self.hwnd and position != self.position:
            win32gui.SetWindowPos(self.hwnd, win32con.HWND_TOPMOST, x, y, 0, 0,
                                  win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE |
                                  win32con.SWP_SHOWWINDOW)
            self.position = position

    def hide(self):
        if self.hwnd and self.position is not None:
            win32gui.ShowWindow(self.hwnd, win32con.SW_HIDE)
            self.position = None

    def destroy(self):
        if self.hwnd:
            try:
                win32gui.DestroyWindow(self.hwnd)
            except Exception:
                pass
            self.hwnd = None
        self.position = None


class HistoryTrayIcon(pystray.Icon):
    """Native Windows tray popup with a right-click action on history entries.

    Keep the tracking menus independent of pystray's cached menu, which may be
    refreshed by the Tk thread while the user is browsing the history.
    """
    WM_MENURBUTTONUP = 0x0122
    TPM_RECURSE = 0x0001
    TPM_RETURNCMD = 0x0100
    TPM_RIGHTALIGN = 0x0008
    TPM_BOTTOMALIGN = 0x0020

    def __init__(self, app, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.app = app
        self.history_popup = None
        self.history_commands = {}
        self.history_rows = {}
        self.history_section_separator = None
        self.history_context_active = False
        self.history_click_selection = None
        self.history_menu_player_key = None
        self.history_drag_image = None
        self.history_drag_marker = None
        self.history_drag_preview_failed = False
        self._message_handlers[self.WM_MENURBUTTONUP] = self.on_history_right_click

    def track_popup(self, menu, flags, x, y):
        fn = ctypes.windll.user32.TrackPopupMenuEx
        fn.argtypes = (wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
                       wintypes.HWND, wintypes.LPVOID)
        fn.restype = wintypes.UINT
        return fn(menu, flags | self.TPM_RETURNCMD, x, y, self._menu_hwnd, None)

    def history_url_at_position(self, menu, position):
        if not self.history_popup or int(menu) != int(self.history_popup) or position < 0:
            return None
        get_id = ctypes.windll.user32.GetMenuItemID
        get_id.argtypes = (wintypes.HMENU, ctypes.c_int)
        get_id.restype = wintypes.UINT
        return self.history_commands.get(get_id(menu, position))

    def history_url_at_point(self, x, y):
        if not self.history_popup:
            return None
        user32 = ctypes.windll.user32
        hit_test = user32.MenuItemFromPoint
        hit_test.argtypes = (wintypes.HWND, wintypes.HMENU, wintypes.POINT)
        hit_test.restype = ctypes.c_int
        point = wintypes.POINT(x, y)
        position = hit_test(None, self.history_popup, point)
        return self.history_url_at_position(self.history_popup, position)

    def request_history_context(self, url, point):
        if not url or self.history_context_active or url not in self.history_commands.values():
            return False
        # The parent menu must keep tracking while the context popup tracks
        # recursively. Suppress our mouse hook for the nested popup itself.
        self.history_context_active = True
        try:
            self.show_history_context(url, point)
        finally:
            self.history_context_active = False
        return True

    def history_menu_window(self, point):
        try:
            hwnd = win32gui.WindowFromPoint(point)
            if (win32gui.GetClassName(hwnd) == "#32768" and
                    win32process.GetWindowThreadProcessId(hwnd)[0] ==
                    ctypes.windll.kernel32.GetCurrentThreadId()):
                return hwnd
        except Exception:
            pass
        return None

    def refresh_open_history(self, popup_window):
        """Repaint the existing popup without ending its tracking loop."""
        try:
            win32gui.DrawMenuBar(self._menu_hwnd)
        except Exception:
            pass
        if (popup_window and win32gui.IsWindow(popup_window) and
                win32gui.GetClassName(popup_window) == "#32768"):
            win32gui.InvalidateRect(popup_window, None, True)
            win32gui.UpdateWindow(popup_window)

    def history_command_for_url(self, url):
        return next((i for i, value in self.history_commands.items()
                     if value == url), None)

    def update_history_section_separator(self, old_position_removed=False):
        old = self.history_section_separator
        pinned_count = sum(row[2] for row in self.history_rows.values())
        position = 2 + pinned_count if 0 < pinned_count < len(self.history_rows) else None
        if old == position and not old_position_removed:
            return
        if old is not None and not old_position_removed:
            win32gui.DeleteMenu(self.history_popup, old, win32con.MF_BYPOSITION)
        self.history_section_separator = None
        if position is not None:
            insert = ctypes.windll.user32.InsertMenuW
            insert.argtypes = (wintypes.HMENU, wintypes.UINT, wintypes.UINT,
                               ctypes.c_size_t, wintypes.LPCWSTR)
            insert.restype = wintypes.BOOL
            if not insert(self.history_popup, position,
                          win32con.MF_BYPOSITION | win32con.MF_SEPARATOR, 0, None):
                raise OSError("Could not insert the history section separator.")
            self.history_section_separator = position

    def remove_open_history_item(self, url, popup_window):
        command = self.history_command_for_url(url)
        if command is None:
            return
        try:
            if self.history_section_separator is not None:
                win32gui.DeleteMenu(self.history_popup, self.history_section_separator,
                                    win32con.MF_BYPOSITION)
                self.history_section_separator = None
            win32gui.DeleteMenu(self.history_popup, command, win32con.MF_BYCOMMAND)
            self.history_commands.pop(command, None)
            self.history_rows.pop(command, None)
            self.app.actions.put(("history_remove", url))
            self.update_history_section_separator()
            if not self.history_commands:
                win32gui.EnableMenuItem(self.history_popup, 10,
                                       win32con.MF_BYCOMMAND | win32con.MF_GRAYED)
                win32gui.AppendMenu(self.history_popup, win32con.MF_STRING |
                                   win32con.MF_GRAYED, 11, "(Empty)")
            self.refresh_open_history(popup_window)
        except Exception as exc:
            print("Could not refresh the open history menu:", type(exc).__name__, str(exc), flush=True)

    def set_open_history_pin(self, command, pinned, popup_window):
        url, title, _ = self.history_rows[command]
        commands = list(self.history_commands)
        original = [self.history_rows[id_] for id_ in commands]
        rows = list(original)
        rows[commands.index(command)] = (url, title, pinned)
        reordered = group_video_history(rows)
        changed = []
        try:
            for i, row in enumerate(reordered):
                if row != original[i]:
                    self.replace_open_history_row(commands[i], row)
                    changed.append(i)
            self.update_history_section_separator()
        except Exception as exc:
            for i in changed:
                try:
                    self.replace_open_history_row(commands[i], original[i])
                except Exception:
                    pass
            try:
                self.update_history_section_separator()
            except Exception:
                pass
            print("Could not update the history pin:", type(exc).__name__, str(exc), flush=True)
            return
        self.app.actions.put(("history_pin", (url, pinned)))
        try:
            self.refresh_open_history(popup_window)
        except Exception:
            pass

    def replace_open_history_row(self, command, row):
        url, title, pinned = row
        flags = win32con.MF_BYCOMMAND | win32con.MF_STRING
        if pinned:
            flags |= win32con.MF_CHECKED
        modify = ctypes.windll.user32.ModifyMenuW
        modify.argtypes = (wintypes.HMENU, wintypes.UINT, wintypes.UINT,
                           ctypes.c_size_t, wintypes.LPCWSTR)
        modify.restype = wintypes.BOOL
        if not modify(self.history_popup, command, flags, command, self.menu_text(title, url)):
            raise OSError("Could not update the history row.")
        self.history_rows[command] = row
        self.history_commands[command] = url

    def move_open_history_item(self, command, direction, popup_window):
        commands = list(self.history_commands)
        target = commands.index(command) + direction
        if 0 <= target < len(commands):
            self.move_open_history_item_to(command, commands[target], popup_window)

    def move_open_history_item_to(self, command, neighbor, popup_window):
        commands = list(self.history_commands)
        if command not in commands or neighbor not in commands or command == neighbor:
            return
        if self.history_rows[command][2] != self.history_rows[neighbor][2]:
            return  # Pins and ordinary history have separate ordering.
        index, target = commands.index(command), commands.index(neighbor)
        original = [self.history_rows[id_] for id_ in commands]
        reordered = list(original)
        reordered.insert(target, reordered.pop(index))
        changed = []
        try:
            # Keep the native menu tracking and its command IDs intact.
            # Move into the target row, shifting intermediate items by one.
            for i in range(min(index, target), max(index, target)+1):
                self.replace_open_history_row(commands[i], reordered[i])
                changed.append(i)
        except Exception as exc:
            for i in changed:
                try:
                    self.replace_open_history_row(commands[i], original[i])
                except Exception:
                    pass
            print("Could not move the history item:", type(exc).__name__, str(exc), flush=True)
            return
        self.app.actions.put(("history_move", (original[index][0], original[target][0])))
        try:
            self.refresh_open_history(popup_window)
        except Exception:
            pass

    def history_pointer_url(self, point):
        # MenuItemFromPoint alone can describe a hidden or obscured submenu.
        # Only act on a visible native popup belonging to this tray thread.
        if not self.history_popup or not self.history_menu_window(point):
            return None
        return self.history_url_at_point(*point)

    def history_row_rect(self, command):
        if command is None or not self.history_popup:
            return None
        user32 = ctypes.windll.user32
        count = user32.GetMenuItemCount
        count.argtypes = (wintypes.HMENU,)
        count.restype = ctypes.c_int
        get_id = user32.GetMenuItemID
        get_id.argtypes = (wintypes.HMENU, ctypes.c_int)
        get_id.restype = wintypes.UINT
        get_rect = user32.GetMenuItemRect
        get_rect.argtypes = (wintypes.HWND, wintypes.HMENU, wintypes.UINT,
                             ctypes.POINTER(wintypes.RECT))
        get_rect.restype = wintypes.BOOL
        for i in range(count(self.history_popup)):
            if get_id(self.history_popup, i) == command:
                rect = wintypes.RECT()
                if get_rect(None, self.history_popup, i, ctypes.byref(rect)):
                    if rect.right > rect.left and rect.bottom > rect.top:
                        return rect.left, rect.top, rect.right, rect.bottom
                break
        return None

    def history_drop_slot(self, source, point):
        target = self.history_pointer_url(point)
        command = self.history_command_for_url(source)
        neighbor = self.history_command_for_url(target) if target else None
        if command is None or neighbor is None:
            return None
        if self.history_rows[command][2] != self.history_rows[neighbor][2]:
            return None
        rect = self.history_row_rect(neighbor)
        if not rect:
            return None
        commands = list(self.history_commands)
        start, target_index = commands.index(command), commands.index(neighbor)
        below = 2*point[1] >= rect[1] + rect[3]
        boundary = target_index + int(below)
        # Inserting after removal of the source shifts later indices left.
        final_index = boundary - int(start < boundary)
        final_index = max(0, min(len(commands)-1, final_index))
        return command, commands[final_index], rect, rect[3] if below else rect[1]

    def clear_history_drag_preview(self):
        for preview in (self.history_drag_image, self.history_drag_marker):
            if preview:
                preview.destroy()
        self.history_drag_image = self.history_drag_marker = None
        self.history_drag_preview_failed = False

    def update_history_drag_preview(self, source, point):
        if self.history_drag_preview_failed:
            return
        try:
            if self.history_drag_image is None:
                rect = self.history_row_rect(self.history_command_for_url(source))
                if not rect:
                    return
                self.history_drag_image = HistoryDragPreview(self._menu_hwnd, rect, alpha=225)
            image = self.history_drag_image
            width, height = image.size
            margin = max(8, height // 3)
            work = get_work_area(point=point)
            x = point[0] + margin
            if x + width > work[2]:
                x = point[0] - margin - width
            x = max(work[0], min(x, work[2] - width))
            y = point[1] + margin
            if y + height > work[3]:
                y = point[1] - margin - height
            y = max(work[1], min(y, work[3] - height))
            # Determine the slot before positioning the overlays.
            slot = self.history_drop_slot(source, point)
            image.show_at(x, y)
            if not slot:
                if self.history_drag_marker:
                    self.history_drag_marker.hide()
                return
            _, _, rect, line_y = slot
            thickness = max(2, round((rect[3]-rect[1]) / 10))
            inset = max(2, thickness)
            line_rect = (rect[0]+inset, line_y-thickness//2,
                         rect[2]-inset, line_y-thickness//2+thickness)
            size = (line_rect[2]-line_rect[0], thickness)
            marker = self.history_drag_marker
            if marker is None or marker.size != size:
                if marker:
                    marker.destroy()
                self.history_drag_marker = HistoryDragPreview(
                    self._menu_hwnd, line_rect, color=win32api.RGB(0, 120, 215))
            self.history_drag_marker.show_at(line_rect[0], line_rect[1])
        except Exception as exc:
            self.clear_history_drag_preview()
            self.history_drag_preview_failed = True
            print("History drag preview:", type(exc).__name__, str(exc), flush=True)

    def finish_history_left_gesture(self, source, point, dragging):
        # Remove both preview windows before hit-testing the final location.
        self.clear_history_drag_preview()
        target = self.history_pointer_url(point)
        if dragging:
            slot = self.history_drop_slot(source, point)
            if slot:
                command, neighbor, _, _ = slot
                self.move_open_history_item_to(command, neighbor, self.history_menu_window(point))
            return
        if source == target and source in self.history_commands.values():
            self.history_click_selection = source
            end_menu = ctypes.windll.user32.EndMenu
            end_menu.argtypes = ()
            end_menu.restype = wintypes.BOOL
            if not end_menu():
                self.history_click_selection = None

    @contextmanager
    def history_menu_mouse_hook(self):
        """Track history drags before the native menu consumes the click.

        The low-level left-button hook exists only while our tray menu is open.
        It leaves all clicks outside our history rows alone. The existing
        thread-local message hook still handles history right-clicks and is
        also the fallback if the low-level hook cannot be installed.
        """
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hook_type = ctypes.WINFUNCTYPE(wintypes.LPARAM, ctypes.c_int,
                                       wintypes.WPARAM, wintypes.LPARAM)
        call_next = user32.CallNextHookEx
        call_next.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        call_next.restype = wintypes.LPARAM
        set_hook = user32.SetWindowsHookExW
        set_hook.argtypes = (ctypes.c_int, hook_type, wintypes.HINSTANCE, wintypes.DWORD)
        set_hook.restype = wintypes.HANDLE
        unhook = user32.UnhookWindowsHookEx
        unhook.argtypes = (wintypes.HANDLE,)
        unhook.restype = wintypes.BOOL
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        class MSLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD),
                        ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                        ("dwExtraInfo", ctypes.c_size_t)]

        right_pressed = False
        drag_url = None
        drag_start = None
        dragging = False
        drag_x = max(4, user32.GetSystemMetrics(68))  # SM_CXDRAG
        drag_y = max(4, user32.GetSystemMetrics(69))  # SM_CYDRAG

        def left_gesture(message, point):
            nonlocal drag_url, drag_start, dragging
            if message in (0x0201, 0x0203, 0x00A1):  # left down
                if self.history_context_active:
                    return False
                self.clear_history_drag_preview()
                drag_url = self.history_pointer_url(point)
                drag_start = point if drag_url else None
                dragging = False
                # Consume the press itself: otherwise the native menu can
                # enter click tracking and execute the row before our drop.
                return bool(drag_url)
            if not drag_start or message not in (0x0200, 0x00A0, 0x0202, 0x00A2):
                return False
            if (abs(point[0] - drag_start[0]) >= drag_x or
                    abs(point[1] - drag_start[1]) >= drag_y):
                dragging = True
            if message in (0x0202, 0x00A2):  # left up
                source, was_dragging = drag_url, dragging
                drag_url = drag_start = None
                dragging = False
                try:
                    self.finish_history_left_gesture(source, point, was_dragging)
                except Exception as exc:
                    print("History drop:", type(exc).__name__, str(exc), flush=True)
                # Always consume the matching release, even for a drop
                # outside the list, so it cannot accidentally play a video.
                return True
            if dragging:
                self.update_history_drag_preview(drag_url, point)
            return False  # Keep the native hover highlight following the pointer.

        @hook_type
        def low_level_mouse(code, wparam, lparam):
            try:
                if code == 0 and lparam and wparam in (0x0200, 0x0201, 0x0202):
                    # Avoid any hit testing on unrelated movement.
                    if wparam != 0x0200 or drag_start is not None:
                        msg = ctypes.cast(lparam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                        if left_gesture(wparam, (msg.pt.x, msg.pt.y)):
                            return 1
            except Exception as exc:
                print("History left mouse hook:", type(exc).__name__, str(exc), flush=True)
            return call_next(None, code, wparam, lparam)

        mouse_handle = None

        @hook_type
        def filter_message(code, wparam, lparam):
            nonlocal right_pressed
            try:
                if code == 2 and lparam and not self.history_context_active:  # MSGF_MENU
                    msg = ctypes.cast(lparam, ctypes.POINTER(wintypes.MSG)).contents
                    point = (msg.pt.x, msg.pt.y)
                    # A captured low-level press/release never reaches this
                    # hook. If the low-level hook was unavailable or removed
                    # by Windows, the menu filter still handles the gesture.
                    if left_gesture(msg.message, point):
                        return 1
                    if msg.message in (0x0204, 0x0206, 0x00A4):  # right down/double-click
                        self.clear_history_drag_preview()
                        right_pressed = bool(self.history_url_at_point(*point))
                        if right_pressed:
                            return 1
                    elif msg.message in (0x0205, 0x00A5):  # right up
                        url = self.history_url_at_point(*point)
                        was_pressed = right_pressed
                        right_pressed = False
                        if url:
                            self.request_history_context(url, point)
                            return 1
                        if was_pressed:
                            return 1
            except Exception as exc:
                print("History menu mouse hook:", type(exc).__name__, str(exc), flush=True)
            return call_next(None, code, wparam, lparam)

        handle = None
        try:
            # WH_MOUSE_LL calls back on this same tray thread, before Windows
            # queues the mouse message for native menu tracking.
            mouse_handle = set_hook(14, low_level_mouse, win32api.GetModuleHandle(None), 0)
            handle = set_hook(-1, filter_message, None, kernel32.GetCurrentThreadId())
            if not mouse_handle:
                print("History drag hook unavailable; using the menu message hook.", flush=True)
            if not handle:
                print("History menu mouse hook unavailable; using native menu messages.", flush=True)
            yield
        finally:
            self.clear_history_drag_preview()
            if handle:
                unhook(handle)
            if mouse_handle:
                unhook(mouse_handle)

    def show_history_context(self, url, point):
        command = self.history_command_for_url(url)
        if command is None:
            return
        _, _, pinned = self.history_rows[command]
        commands = list(self.history_commands)
        index = commands.index(command)
        can_move_up = index > 0 and self.history_rows[commands[index-1]][2] == pinned
        can_move_down = index < len(commands)-1 and self.history_rows[commands[index+1]][2] == pinned
        popup_window = self.history_menu_window(point)
        context = win32gui.CreatePopupMenu()
        try:
            win32gui.AppendMenu(context, win32con.MF_STRING, 2,
                               "Unpin from list" if pinned else "Pin to list")
            win32gui.AppendMenu(context, win32con.MF_STRING |
                               (0 if can_move_up else win32con.MF_GRAYED), 3, "Move up")
            win32gui.AppendMenu(context, win32con.MF_STRING |
                               (0 if can_move_down else win32con.MF_GRAYED), 4, "Move down")
            win32gui.AppendMenu(context, win32con.MF_SEPARATOR, 0, "")
            win32gui.AppendMenu(context, win32con.MF_STRING, 1, "Remove from list")
            x, y = point
            # TPM_RECURSE keeps the parent/History list alive.
            selected = self.track_popup(context, self.TPM_RECURSE, x, y)
        finally:
            win32gui.DestroyMenu(context)
        if selected == 1:
            self.remove_open_history_item(url, popup_window)
        elif selected == 2:
            self.set_open_history_pin(command, not pinned, popup_window)
        elif selected == 3:
            self.move_open_history_item(command, -1, popup_window)
        elif selected == 4:
            self.move_open_history_item(command, 1, popup_window)

    def current_player_history_key(self):
        hwnd, identity, url = self.app.player_hwnd, self.app.player_identity, self.app.player_url
        if hwnd and identity and window_identity(hwnd) == identity:
            return history_key(url)
        return None

    def menu_text(self, title, url):
        title = " ".join(title.split())
        if len(title) > 100:
            title = title[:97] + "..."
        label = title.replace("&", "&&")
        if self.history_menu_player_key and history_key(url) == self.history_menu_player_key:
            label += "  ♪"
        return label

    def _on_notify(self, wparam, lparam):
        if lparam != win32con.WM_RBUTTONUP:
            return super()._on_notify(wparam, lparam)
        # Refresh the theme before opening, never while a menu is tracking.
        apply_native_menu_theme()
        menu = submenu = None
        attached = False
        commands = {}
        entries = self.app.history
        # Snapshot the loaded video with the menu's history snapshot. This
        # also keeps its indicator attached to the URL during in-place edits.
        self.history_menu_player_key = self.current_player_history_key()
        self.history_context_active = False
        self.history_click_selection = None
        try:
            menu = win32gui.CreatePopupMenu()
            submenu = win32gui.CreatePopupMenu()
            self.history_popup = submenu
            self.history_commands = {}
            self.history_rows = {}
            self.history_section_separator = None
            def item(target, id_, label, action, checked=False, enabled=True):
                flags = win32con.MF_STRING
                if checked:
                    flags |= win32con.MF_CHECKED
                if not enabled:
                    flags |= win32con.MF_GRAYED
                win32gui.AppendMenu(target, flags, id_, label)
                commands[id_] = action

            def separator(target):
                win32gui.AppendMenu(target, win32con.MF_SEPARATOR, 0, "")

            item(submenu, 10, "Clear list", "history_clear", enabled=bool(entries))
            separator(submenu)
            for index, (url, title, pinned) in enumerate(entries):
                if index > 0 and not pinned and entries[index-1][2]:
                    self.history_section_separator = index + 2
                    separator(submenu)
                id_ = 100 + index
                self.history_commands[id_] = url
                self.history_rows[id_] = (url, title, pinned)
                item(submenu, id_, self.menu_text(title, url), ("history_play", url), checked=pinned)
            flags = win32con.MF_POPUP | (win32con.MF_GRAYED if not entries else 0)
            win32gui.AppendMenu(menu, flags, submenu, "History")
            attached = True
            separator(menu)
            item(menu, 1, "Show / Hide player", "toggle", checked=self.app.tray_player_shown)
            item(menu, 2, "Mini full screen mode", "fullscreen", checked=self.app.mini_fullscreen)
            separator(menu)
            item(menu, 3, "Close video", "close",
                 enabled=bool(self.app.player_hwnd and self.app.player_identity))
            separator(menu)
            item(menu, 4, "About", "about")
            item(menu, 5, "Exit", "exit")
            try:
                win32gui.SetForegroundWindow(self._hwnd)
            except Exception:
                pass
            x, y = win32gui.GetCursorPos()
            with self.history_menu_mouse_hook():
                selected = self.track_popup(menu, self.TPM_RIGHTALIGN | self.TPM_BOTTOMALIGN, x, y)
            if self.history_click_selection is not None:
                if self.history_click_selection in self.history_commands.values():
                    self.app.actions.put(("history_play", self.history_click_selection))
            elif selected in commands:
                # A removed item must never become a replay command, even
                # if Windows reports a stale selection after an in-place edit.
                if selected < 100:
                    self.app.actions.put(commands[selected])
                elif selected in self.history_commands:
                    self.app.actions.put(("history_play", self.history_commands[selected]))
        except Exception as exc:
            print("History tray menu:", type(exc).__name__, str(exc), flush=True)
            # Preserve the ordinary tray actions if native menu creation fails.
            if not attached:
                return super()._on_notify(wparam, lparam)
        finally:
            self.history_popup = None
            self.history_commands = {}
            self.history_rows = {}
            self.history_section_separator = None
            self.history_context_active = False
            self.history_click_selection = None
            self.history_menu_player_key = None
            if menu:
                win32gui.DestroyMenu(menu)
            if submenu and not attached:
                win32gui.DestroyMenu(submenu)
            try:
                win32gui.PostMessage(self._hwnd, win32con.WM_NULL, 0, 0)
            except Exception:
                pass
        return 0

    def on_history_right_click(self, position, menu):
        # Native fallback when the system delivers the documented message.
        if not self.history_context_active:
            url = self.history_url_at_position(menu, position)
            if url:
                self.request_history_context(url, win32gui.GetCursorPos())
        return 0


def refine_minimize_rect(hwnd, estimate, window_rect, dpi, pitch):
    """Use Chromium's real caption-button hit area instead of DWM estimates."""
    x1, y1, x2, y2 = estimate
    left, top, right, bottom = window_rect
    user32 = ctypes.windll.user32
    send = user32.SendMessageTimeoutW
    send.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                     wintypes.LPARAM, wintypes.UINT, wintypes.UINT,
                     ctypes.POINTER(ctypes.c_size_t))
    send.restype = wintypes.LPARAM
    y = (y1+y2)//2
    deadline = time.monotonic() + 0.045

    def is_minimize(x):
        if time.monotonic() >= deadline or not (-32768 <= x <= 32767 and -32768 <= y <= 32767):
            raise TimeoutError
        result = ctypes.c_size_t()
        packed = (x & 0xffff) | ((y & 0xffff) << 16)
        if not send(hwnd, 0x0084, 0, packed, 2, 12, ctypes.byref(result)):  # WM_NCHITTEST
            raise TimeoutError
        return result.value == 8  # HTMINBUTTON

    try:
        center = next((x for x in ((x1+x2)//2, right-round(2.5*pitch),
                                  (x1+x2)//2+pitch//4, (x1+x2)//2-pitch//4)
                       if left <= x < right and is_minimize(x)), None)
        if center is not None:
            # Find both boundaries of the contiguous Minimize hit region.
            lo, hi = max(left, center-2*pitch), center
            while lo < hi:
                mid = (lo+hi)//2
                if is_minimize(mid):
                    hi = mid
                else:
                    lo = mid+1
            actual_left = lo
            lo, hi = center, min(right-1, center+2*pitch)
            while lo < hi:
                mid = (lo+hi+1)//2
                if is_minimize(mid):
                    lo = mid
                else:
                    hi = mid-1
            actual_right = lo+1
            width = actual_right-actual_left
            if 0.65*pitch <= width <= 1.35*pitch:
                return (actual_left, y1, actual_right, y2), width
    except Exception:
        pass
    # Some Chromium builds expose caption controls as client-area buttons.
    # Their standard caption buttons occupy three ~46-DIP slots ending at
    # the visible frame edge (not GetWindowRect's invisible resize border).
    try:
        visible = wintypes.RECT()
        dwm = ctypes.windll.dwmapi.DwmGetWindowAttribute
        dwm.argtypes = (wintypes.HWND, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD)
        dwm.restype = ctypes.c_long
        nominal = round(46*dpi/96)
        if (0.85*nominal <= pitch <= 1.15*nominal and
                dwm(hwnd, 9, ctypes.byref(visible), ctypes.sizeof(visible)) == 0):
            edge = visible.right - 3*nominal
            # Only correct a small discrepancy in the reported title bar.
            if left <= edge < right and 0 < edge-x1 <= round(16*dpi/96):
                return (edge, y1, edge+nominal, y2), nominal
    except Exception:
        pass
    return estimate, pitch


def navigation_button_rect(hwnd):
    """Find the native caption-button strip in physical screen coordinates."""
    user32 = ctypes.windll.user32
    left, top, right, bottom = physical_window_rect(hwnd)
    dpi = user32.GetDpiForWindow(hwnd) or 96
    scale = dpi / 96.0

    def valid(rect):
        x1, y1, x2, y2 = rect
        return (left <= x1 < x2 <= right and top <= y1 < y2 <= bottom
                and 18*scale <= x2-x1 <= 85*scale
                and 12*scale <= y2-y1 <= 55*scale and y1-top <= 22*scale
                and right-x2 <= 175*scale)

    # Chromium uses the Windows caption layout for its app-mode frame. The
    # title-bar info exposes individual native caption button rectangles.
    class TITLEBARINFOEX(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcTitleBar", wintypes.RECT),
                    ("rgstate", wintypes.DWORD * 6), ("rgrect", wintypes.RECT * 6)]
    try:
        info = TITLEBARINFOEX()
        info.cbSize = ctypes.sizeof(info)
        send = user32.SendMessageTimeoutW
        send.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                         wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t))
        send.restype = wintypes.LPARAM
        result = ctypes.c_size_t()
        if send(hwnd, 0x033F, 0, ctypes.addressof(info), 2, 40, ctypes.byref(result)):
            r = info.rgrect[2]  # minimize
            rect = (r.left, r.top, r.right, r.bottom)
            if not info.rgstate[2] & (0x8000 | 0x1 | 0x10000) and valid(rect):
                # Match the spacing of the adjacent native caption buttons.
                maximize = info.rgrect[3]
                maximize_rect = (maximize.left, maximize.top,
                                 maximize.right, maximize.bottom)
                pitch = rect[2] - rect[0]
                if not info.rgstate[3] & (0x8000 | 0x10000) and valid(maximize_rect):
                    native_pitch = round((maximize.left + maximize.right -
                                          r.left - r.right) / 2)
                    if 0.75*pitch <= native_pitch <= 1.25*pitch:
                        pitch = native_pitch
                rect, pitch = refine_minimize_rect(hwnd, rect, (left, top, right, bottom), dpi, pitch)
                return rect, dpi, pitch
    except Exception:
        pass
    try:
        r = wintypes.RECT()
        dwm = ctypes.windll.dwmapi.DwmGetWindowAttribute
        dwm.argtypes = (wintypes.HWND, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD)
        dwm.restype = ctypes.c_long
        # DWMWA_CAPTION_BUTTON_BOUNDS describes the three caption buttons
        # relative to the HWND, including any invisible resize border.
        if dwm(hwnd, 5, ctypes.byref(r), ctypes.sizeof(r)) == 0:
            x1, y1 = left+r.left, top+r.top
            width = round((r.right-r.left)/3)
            rect = (x1, y1, x1+width, top+r.bottom)
            if valid(rect):
                rect, width = refine_minimize_rect(hwnd, rect, (left, top, right, bottom), dpi, width)
                return rect, dpi, width
    except Exception:
        pass
    return None


def navigation_strip_rect(minimize, dpi, window_rect, pitch=None):
    x1, y1, x2, y2 = minimize
    width = pitch if pitch else x2-x1
    # The strip must finish exactly at Minimize's left edge. Do not leave
    # any of the browser's underlying title text exposed between buttons.
    right = x1
    # Keep the original icon and a reasonable amount of the caption visible.
    if right-2*width < window_rect[0] + round(80*dpi/96):
        return None
    # Keep only the real one-DIP outer frame line exposed, matching the
    # native caption button's hover background at high DPI.
    inset = max(1, round(dpi/96))
    if y2-y1 <= inset:
        return None
    return (right-2*width, y1+inset, right, y2)


def native_menu_active(hwnd, include_move_size=False):
    """Avoid cross-process caption/menu queries during native modal loops."""
    class GUITHREADINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
            ("hwndActive", wintypes.HWND), ("hwndFocus", wintypes.HWND),
            ("hwndCapture", wintypes.HWND), ("hwndMenuOwner", wintypes.HWND),
            ("hwndMoveSize", wintypes.HWND), ("hwndCaret", wintypes.HWND),
            ("rcCaret", wintypes.RECT),
        ]

    try:
        thread_id, _ = win32process.GetWindowThreadProcessId(hwnd)
        if not thread_id:
            return True
        info = GUITHREADINFO()
        info.cbSize = ctypes.sizeof(info)
        get_info = ctypes.windll.user32.GetGUIThreadInfo
        get_info.argtypes = (wintypes.DWORD, ctypes.POINTER(GUITHREADINFO))
        get_info.restype = wintypes.BOOL
        if not get_info(thread_id, ctypes.byref(info)):
            return True
        # GUI_INMENUMODE | GUI_SYSTEMMENUMODE | GUI_POPUPMENUMODE.
        return bool(info.hwndMenuOwner or info.flags & (0x1E if include_move_size else 0x1C))
    except Exception:
        # If the menu state cannot be verified, avoid disturbing the menu.
        return True


def native_navigation_state(hwnd):
    """Read Brave's native navigation command states if it exposes them.

    Refresh the menu state without displaying/opening a menu. Chromium builds
    that use a Views-only system menu will not expose these command IDs.
    """
    try:
        user32 = ctypes.windll.user32
        get_menu = user32.GetSystemMenu
        get_menu.argtypes = (wintypes.HWND, wintypes.BOOL)
        get_menu.restype = wintypes.HMENU
        state = user32.GetMenuState
        state.argtypes = (wintypes.HMENU, wintypes.UINT, wintypes.UINT)
        state.restype = wintypes.UINT
        send = user32.SendMessageTimeoutW
        send.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                         wintypes.LPARAM, wintypes.UINT, wintypes.UINT,
                         ctypes.POINTER(ctypes.c_size_t))
        send.restype = wintypes.LPARAM
        menu = get_menu(hwnd, False)
        if not menu:
            return None
        # No menu is ever shown. Ask the browser's native system-menu handler
        # to update the command states, using a short cross-process timeout.
        result = ctypes.c_size_t()
        if not send(hwnd, 0x0117, menu, 1 << 16, 2, 30, ctypes.byref(result)):
            return None
        menu = get_menu(hwnd, False)
        if not menu:
            return None
        # Stable Chromium command IDs: IDC_BACK, IDC_FORWARD.
        flags = [state(menu, command, 0) for command in (33000, 33001)]
        if any(value == 0xFFFFFFFF for value in flags):
            return None
        return tuple(not bool(value & 0x03) for value in flags)
    except Exception:
        return None


class PlayerNavigationHistory:
    """Session navigation, including videos opened in replacement windows."""
    def __init__(self):
        self.pages = []
        self.urls = []
        self.windows = []
        self.index = -1
        self.observed = None
        self.expected = None
        self.confirmed_index = -1
        self.deadline = 0.0

    def append(self, key, window, url):
        index = self.confirmed_index + 1
        self.pages[index:] = [key]
        self.urls[index:] = [url or "https://www.youtube.com/watch?v="+key]
        self.windows[index:] = [window]
        self.index = self.confirmed_index = index

    def observe(self, key, now, window=None, url=None):
        if self.expected is not None and now >= self.deadline:
            self.index = self.confirmed_index
            self.expected = None
        if not key or key == self.observed:
            return
        self.observed = key
        if (self.expected is not None and self.pages[self.expected] == key
                and self.windows[self.expected] == window):
            self.index = self.expected
        else:
            # Only treat an adjacent page as browser Back/Forward if that
            # entry was visited in this same native browser window.
            self.index = self.confirmed_index
            if (self.index > 0 and self.pages[self.index-1] == key
                    and self.windows[self.index-1] == window):
                self.index -= 1
            elif (self.index+1 < len(self.pages) and self.pages[self.index+1] == key
                  and self.windows[self.index+1] == window):
                self.index += 1
            else:
                self.append(key, window, url)
        self.confirmed_index = self.index
        self.expected = None
        if url and self.index >= 0:
            self.urls[self.index] = url

    def attach(self, key, window, url, target=None):
        """Commit a successful replacement; never advance on a failed launch."""
        if not key:
            return
        if (target is not None and 0 <= target < len(self.pages)
                and self.pages[target] == key):
            self.index = self.confirmed_index = target
        elif self.confirmed_index >= 0 and self.pages[self.confirmed_index] == key:
            # Reloading the same video or changing its layout is not a new
            # navigation entry.
            self.index = self.confirmed_index
        else:
            self.append(key, window, url)
        self.windows[self.index] = window
        self.urls[self.index] = url
        self.observed = key
        self.expected = None

    def availability(self):
        return self.index > 0, 0 <= self.index < len(self.pages)-1

    def destination(self, direction):
        target = self.index + (-1 if direction == 0 else 1)
        if 0 <= target < len(self.pages):
            return target, self.urls[target], self.windows[target]
        return None

    def requested(self, direction, now):
        destination = self.destination(direction)
        if destination:
            self.index = self.expected = destination[0]
            self.deadline = now + 30.0


class PlayerNavigationStrip:
    """Two small, non-activating, owned Win32 caption buttons.

    The controls belong to this process, not the browser. A normal owned
    popup follows its owner's z order, without making the player topmost.
    """
    WM_MOUSELEAVE = 0x02A3
    WM_APPCOMMAND = 0x0319
    WS_EX_NOACTIVATE = 0x08000000

    class TOOLINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("uFlags", wintypes.UINT),
                    ("hwnd", wintypes.HWND), ("uId", ctypes.c_size_t),
                    ("rect", wintypes.RECT), ("hinst", wintypes.HINSTANCE),
                    ("lpszText", wintypes.LPWSTR), ("lParam", wintypes.LPARAM),
                    ("lpReserved", wintypes.LPVOID)]

    class TRACKMOUSEEVENT(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                    ("hwndTrack", wintypes.HWND), ("dwHoverTime", wintypes.DWORD)]

    def __init__(self, app):
        self.app = app
        self.hwnd = self.tooltip = None
        self.owner = self.identity = None
        self.rect = self.owner_rect = None
        self.minimize_rect = None
        self.caption_background = None
        self.caption_sample_next = 0.0
        self.caption_hover_until = 0.0
        self.tooltip_tools = [False, False]
        self.hover = -1
        self.pressed = -1
        self.enabled = (False, False)
        self.navigation_history = PlayerNavigationHistory()
        self.native_state = None
        self.native_state_next = 0.0
        self.dark = None
        self.dpi = 96
        self.geometry_key = None
        self.geometry_anchor = None
        self.geometry_settle_until = 0.0
        self.location_hook = None
        self.location_callback = None
        self.retry_at = 0.0
        self.last_warning = False
        self.labels = [ctypes.create_unicode_buffer("Back (Alt+Left)"),
                       ctypes.create_unicode_buffer("Forward (Alt+Right)")]
        self.class_name = "YouTubeMiniPlayerNavigationStrip"
        self.instance = win32api.GetModuleHandle(None)
        self.window_class = win32gui.WNDCLASS()
        self.window_class.hInstance = self.instance
        self.window_class.lpszClassName = self.class_name
        self.window_class.lpfnWndProc = self.wndproc
        self.window_class.hCursor = win32gui.LoadCursor(0, win32con.IDC_ARROW)
        self.window_class.hbrBackground = 0
        self.atom = None

    def create(self, owner, identity):
        self.destroy(reset_history=False)
        if self.atom is None:
            self.atom = win32gui.RegisterClass(self.window_class)
        self.owner, self.identity = owner, identity
        self.hwnd = win32gui.CreateWindowEx(
            win32con.WS_EX_TOOLWINDOW | self.WS_EX_NOACTIVATE,
            self.class_name, "", win32con.WS_POPUP,
            0, 0, 1, 1, owner, 0, self.instance, None)
        # Suppress the companion HWND's own DWM frame; the real player's
        # active/inactive frame must remain uninterrupted. Older Windows
        # versions simply ignore these unsupported attributes.
        try:
            dwm = ctypes.windll.dwmapi.DwmSetWindowAttribute
            dwm.argtypes = (wintypes.HWND, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD)
            dwm.restype = ctypes.c_long
            no_border = wintypes.DWORD(0xFFFFFFFE)  # DWMWA_COLOR_NONE
            square = wintypes.DWORD(1)  # DWMWCP_DONOTROUND
            dwm(self.hwnd, 34, ctypes.byref(no_border), ctypes.sizeof(no_border))
            dwm(self.hwnd, 33, ctypes.byref(square), ctypes.sizeof(square))
        except Exception:
            pass
        self.create_tooltip()
        self.install_location_hook()

    def install_location_hook(self):
        # Out-of-context WinEvents are delivered to this thread's message
        # loop; no DLL injection, subclassing or modifying Brave is needed.
        try:
            user32 = ctypes.windll.user32
            callback_type = ctypes.WINFUNCTYPE(
                None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND,
                wintypes.LONG, wintypes.LONG, wintypes.DWORD, wintypes.DWORD)
            hook = user32.SetWinEventHook
            hook.argtypes = (wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE,
                             callback_type, wintypes.DWORD, wintypes.DWORD,
                             wintypes.DWORD)
            hook.restype = wintypes.HANDLE
            thread, pid = win32process.GetWindowThreadProcessId(self.owner)
            self.location_callback = callback_type(self.on_owner_location)
            self.location_hook = hook(0x800B, 0x800B, None, self.location_callback,
                                      pid, thread, 0x0002)  # LOCATIONCHANGE, SKIPOWNPROCESS
        except Exception:
            self.location_hook = None
            self.location_callback = None

    def remove_location_hook(self):
        if self.location_hook:
            try:
                unhook = ctypes.windll.user32.UnhookWinEvent
                unhook.argtypes = (wintypes.HANDLE,)
                unhook.restype = wintypes.BOOL
                unhook(self.location_hook)
            except Exception:
                pass
        self.location_hook = None
        self.location_callback = None

    def on_owner_location(self, hook, event, hwnd, object_id, child_id, thread, event_time):
        if (hook != self.location_hook or hwnd != self.owner or object_id != 0
                or child_id != 0 or not self.hwnd or not self.geometry_anchor):
            return
        app = self.app
        if ((app.player_hwnd, app.player_identity) != (self.owner, self.identity)
                or app.capture_pending or app.exiting or app.exit_requested
                or (app.pending and app.pending.get("navigation_target") is None)):
            return
        try:
            if (not win32gui.IsWindow(self.hwnd) or not win32gui.IsWindowVisible(hwnd)
                    or win32gui.IsIconic(hwnd)):
                self.hide()
                return
            if not win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE) & win32con.WS_CAPTION:
                self.hide()
                return
            key = self.owner_geometry(hwnd)
            # Never perform slow cross-process caption hit tests here.
            if key[1:] != self.geometry_anchor[0][1:]:
                self.hide()
            else:
                self.follow_owner_geometry(key, time.monotonic())
        except Exception:
            # The normal polling path handles recreation and recovery.
            pass

    @staticmethod
    def owner_geometry(hwnd):
        return (physical_window_rect(hwnd),
                ctypes.windll.user32.GetDpiForWindow(hwnd) or 96,
                is_window_maximized(hwnd))

    def follow_owner_geometry(self, key, now):
        """Track the measured caption anchor without asking Brave to hit-test."""
        if not self.geometry_anchor:
            return False
        anchor_key, minimize, pitch = self.geometry_anchor
        if key[1:] != anchor_key[1:]:
            return False
        owner_rect, dpi, maximized = key
        if owner_rect != self.owner_rect:
            # Caption controls stay fixed relative to the top/right edges
            # while the normal window is dragged or resized.
            dx = owner_rect[2] - anchor_key[0][2]
            dy = owner_rect[1] - anchor_key[0][1]
            translated = (minimize[0]+dx, minimize[1]+dy,
                          minimize[2]+dx, minimize[3]+dy)
            new_rect = navigation_strip_rect(translated, dpi, owner_rect, pitch)
            self.owner_rect = owner_rect
            self.minimize_rect = translated
            self.geometry_settle_until = now + 0.15
            if not new_rect:
                self.rect = None
                self.hide()
            elif new_rect != self.rect or not win32gui.IsWindowVisible(self.hwnd):
                self.rect = new_rect
                place_physical_window(self.hwnd, new_rect, 0,
                    win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW)
            return True
        return now < self.geometry_settle_until

    def create_tooltip(self):
        try:
            class ICC(ctypes.Structure):
                _fields_ = [("dwSize", wintypes.DWORD), ("dwICC", wintypes.DWORD)]
            info = ICC(ctypes.sizeof(ICC), 0xFF)
            ctypes.windll.comctl32.InitCommonControlsEx(ctypes.byref(info))
            self.tooltip = win32gui.CreateWindowEx(
                win32con.WS_EX_TOOLWINDOW | self.WS_EX_NOACTIVATE,
                "tooltips_class32", "", win32con.WS_POPUP | 0x01 | 0x02,
                0, 0, 0, 0, self.hwnd, 0, self.instance, None)
            # Register tooltip regions only for enabled arrows, after the
            # strip has been positioned. Disabled arrows have no tool at all.
            self.tooltip_tools = [False, False]
            win32gui.SendMessage(self.tooltip, 0x0403, 3, 600)  # initial delay
            win32gui.SendMessage(self.tooltip, 0x0401, 1, 0)  # TTM_ACTIVATE
        except Exception:
            if self.tooltip:
                try:
                    win32gui.DestroyWindow(self.tooltip)
                except Exception:
                    pass
            self.tooltip = None

    def tool_info(self, i, width, height):
        ti = self.TOOLINFO()
        ti.cbSize = ctypes.sizeof(ti)
        ti.uFlags = 0x10  # TTF_SUBCLASS
        ti.hwnd = self.hwnd
        ti.uId = i+1
        ti.rect = wintypes.RECT(i*width//2, 0, (i+1)*width//2, height)
        ti.lpszText = ctypes.cast(self.labels[i], wintypes.LPWSTR)
        return ti

    def update_tooltip(self, width, height):
        if self.tooltip:
            if any(registered and not enabled for registered, enabled
                   in zip(self.tooltip_tools, self.enabled)):
                win32gui.SendMessage(self.tooltip, 0x041C, 0, 0)  # TTM_POP
            for i in range(2):
                ti = self.tool_info(i, width, height)
                if self.enabled[i]:
                    if self.tooltip_tools[i]:
                        win32gui.SendMessage(self.tooltip, 0x0434, 0, ctypes.addressof(ti))  # TTM_NEWTOOLRECTW
                    else:
                        self.tooltip_tools[i] = bool(win32gui.SendMessage(
                            self.tooltip, 0x0432, 0, ctypes.addressof(ti)))  # TTM_ADDTOOLW
                elif self.tooltip_tools[i]:
                    win32gui.SendMessage(self.tooltip, 0x0433, 0, ctypes.addressof(ti))  # TTM_DELTOOLW
                    self.tooltip_tools[i] = False

    def destroy(self, reset_history=True):
        self.remove_location_hook()
        self.hide()
        for target in (self.tooltip, self.hwnd):
            if target:
                try:
                    if win32gui.IsWindow(target):
                        win32gui.DestroyWindow(target)
                except Exception:
                    pass
        self.tooltip = self.hwnd = None
        self.owner = self.identity = None
        self.rect = self.owner_rect = self.geometry_key = None
        self.geometry_anchor = None
        self.geometry_settle_until = 0.0
        self.minimize_rect = None
        self.caption_background = None
        self.caption_sample_next = 0.0
        self.caption_hover_until = 0.0
        self.tooltip_tools = [False, False]
        self.enabled = (False, False)
        if reset_history:
            self.navigation_history = PlayerNavigationHistory()
        self.native_state = None
        self.native_state_next = 0.0

    def hide(self):
        if self.hwnd:
            try:
                if self.tooltip:
                    win32gui.SendMessage(self.tooltip, 0x041C, 0, 0)  # TTM_POP
                if win32gui.IsWindowVisible(self.hwnd):
                    win32gui.ShowWindow(self.hwnd, win32con.SW_HIDE)
            except Exception:
                pass
        self.hover = self.pressed = -1

    def set_enabled(self, enabled):
        enabled = tuple(bool(v) for v in enabled)
        if enabled == self.enabled:
            return
        self.enabled = enabled
        if self.hover >= 0 and not enabled[self.hover]:
            self.hover = -1
        if self.pressed >= 0 and not enabled[self.pressed]:
            self.pressed = -1
        if self.hwnd:
            if self.rect:
                x, y, r, b = self.rect
                self.update_tooltip(r-x, b-y)
            win32gui.InvalidateRect(self.hwnd, None, False)

    def refresh_navigation_state(self, now):
        self.navigation_history.observe(history_key(self.app.player_url), now,
                                        (self.owner, self.identity), self.app.player_url)
        if now >= self.native_state_next:
            if native_menu_active(self.owner, include_move_size=True):
                # Preserve the last known arrow states and let Brave finish
                # tracking its menu before sending another WM_INITMENUPOPUP.
                self.native_state_next = now + 0.25
            else:
                self.native_state = native_navigation_state(self.owner)
                self.native_state_next = now + (1.0 if self.native_state is not None else 5.0)
        fallback = self.navigation_history.availability()
        # Brave's native command flags may stay disabled even after a
        # YouTube watch-page navigation. Verified per-window video changes
        # are independent evidence that a Back/Forward destination exists.
        native = self.native_state or (False, False)
        self.set_enabled(tuple(a or b for a, b in zip(native, fallback)))

    def sync(self):
        app = self.app
        hwnd, identity = app.player_hwnd, app.player_identity
        navigation_replacement = bool(app.pending and
                                      app.pending.get("navigation_target") is not None)
        if (not hwnd or (app.pending and not navigation_replacement)
                or app.capture_pending or app.exiting or app.exit_requested or
                not win32gui.IsWindow(hwnd) or not win32gui.IsWindowVisible(hwnd)
                or win32gui.IsIconic(hwnd)):
            self.hide()
            if hwnd != self.owner:
                self.destroy(reset_history=not hwnd and not app.pending)
            return
        now = time.monotonic()
        if now < self.retry_at:
            return
        try:
            if ((hwnd, identity) != (self.owner, self.identity) or not self.hwnd
                    or not win32gui.IsWindow(self.hwnd)):
                if window_identity(hwnd) != identity:
                    self.destroy()
                    return
                self.create(hwnd, identity)
            dark = bool(app.drop_dark)
            if self.dark != dark:
                self.dark = dark
                self.caption_background = None
                self.caption_sample_next = 0.0
                win32gui.InvalidateRect(self.hwnd, None, True)
            if not win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE) & win32con.WS_CAPTION:
                self.hide()
                self.geometry_key = self.geometry_anchor = None
                return
            geometry_key = self.owner_geometry(hwnd)
            owner_rect, dpi, maximized = geometry_key
            # Fast fallback for missed WinEvents. Defer native caption/menu
            # queries until the owner has stopped moving for a short interval.
            if self.follow_owner_geometry(geometry_key, now):
                return
            if (self.geometry_anchor and geometry_key[1:] == self.geometry_anchor[0][1:]
                    and geometry_key != self.geometry_key
                    and native_menu_active(hwnd, include_move_size=True)):
                return
            if geometry_key != self.geometry_key or not self.rect:
                native = navigation_button_rect(hwnd)
                if not native:
                    self.hide()
                    self.rect = None
                    self.retry_at = now + 1.0
                    return
                minimize, dpi, pitch = native
                new_rect = navigation_strip_rect(minimize, dpi, owner_rect, pitch)
                if not new_rect:
                    self.hide()
                    self.rect = None
                    self.retry_at = now + 1.0
                    return
                self.rect, self.dpi = new_rect, dpi
                self.minimize_rect = minimize
                self.caption_sample_next = 0.0
                self.owner_rect, self.geometry_key = owner_rect, geometry_key
                self.geometry_anchor = (geometry_key, minimize, pitch)
                self.geometry_settle_until = 0.0
                x, y, r, b = self.rect
                self.update_tooltip(r-x, b-y)
                place_physical_window(self.hwnd, self.rect, 0,
                    win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW)
                win32gui.InvalidateRect(self.hwnd, None, True)
            elif not win32gui.IsWindowVisible(self.hwnd):
                win32gui.ShowWindow(self.hwnd, win32con.SW_SHOWNOACTIVATE)
            # Keep previous arrow states during an arrow-driven replacement.
            if not navigation_replacement:
                self.refresh_navigation_state(now)
            self.sample_caption_background(now)
        except Exception as exc:
            self.destroy(reset_history=False)
            self.retry_at = now + 2.0
            if not self.last_warning:
                self.last_warning = True
                print("Navigation buttons:",type(exc).__name__,str(exc),flush=True)

    def sample_caption_background(self, now):
        """Match the browser's own caption color, including its inactive state."""
        if not self.minimize_rect:
            return
        x1, y1, x2, y2 = self.minimize_rect
        try:
            mx, my = win32gui.GetCursorPos()
            # Brave's native hover fill can persist briefly when the cursor
            # crosses into our owned strip. Never sample it as the normal
            # background, even if the pointer is over a disabled arrow.
            left = self.rect[0] if self.rect else x1
            right = self.owner_rect[2] if self.owner_rect else x2
            if left <= mx < right and y1 <= my < y2:
                self.caption_hover_until = now + 0.5
                return
            if now < max(self.caption_sample_next, self.caption_hover_until):
                return
            self.caption_sample_next = now + 0.5
            # Sample plain pixels to the sides of the native button glyph.
            # Only read pixels currently visible on the verified mini-player;
            # never use an overlapping application's color.
            points = [(x1+(x2-x1)*a//10, y1+(y2-y1)*b//10)
                      for a, b in ((2, 3), (2, 7), (8, 3), (8, 7))]
            if not all(point_window(self.owner, point) for point in points):
                return
            dc = win32gui.GetDC(0)
            try:
                colors = [win32gui.GetPixel(dc, x, y) for x, y in points]
            finally:
                win32gui.ReleaseDC(0, dc)
            if any(color == -1 or color == 0xFFFFFFFF for color in colors):
                return
            channels = [((c & 255), ((c >> 8) & 255), ((c >> 16) & 255)) for c in colors]
            if any(max(row[i] for row in channels)-min(row[i] for row in channels)>8
                   for i in range(3)):
                return
            rgb = tuple(round(sum(row[i] for row in channels)/len(channels)) for i in range(3))
            color = self.rgb(*rgb)
            if color != self.caption_background:
                self.caption_background = color
                win32gui.InvalidateRect(self.hwnd, None, False)
        except Exception:
            # Use the theme-aware default if the platform cannot sample it.
            pass

    @staticmethod
    def rgb(r, g, b):
        return win32api.RGB(r, g, b)

    def paint(self, hwnd):
        dc, ps = win32gui.BeginPaint(hwnd)
        try:
            _, _, width, height = win32gui.GetClientRect(hwnd)
            dark = bool(self.dark)
            base = self.caption_background
            if base is None:
                base = self.rgb(29, 30, 35) if dark else self.rgb(245, 245, 245)
            highlight = self.rgb(62, 62, 65) if dark else self.rgb(222, 222, 222)
            pressed = self.rgb(80, 80, 83) if dark else self.rgb(207, 207, 207)
            fg = self.rgb(245, 245, 245) if dark else self.rgb(35, 35, 35)
            disabled_fg = self.rgb(108, 108, 111) if dark else self.rgb(166, 166, 166)
            for i in range(2):
                x1, x2 = i*width//2, (i+1)*width//2
                enabled = self.enabled[i]
                col = (pressed if self.pressed==i else (highlight if self.hover==i else base)) if enabled else base
                brush = win32gui.CreateSolidBrush(col)
                try:
                    win32gui.FillRect(dc, (x1, 0, x2, height), brush)
                finally:
                    win32gui.DeleteObject(brush)
                cx, cy = (x1+x2)//2, height//2
                radius = max(3, round(5*self.dpi/96))
                shaft = max(radius, round(7*self.dpi/96))
                direction = -1 if i==0 else 1
                pen = win32gui.CreatePen(win32con.PS_SOLID, max(1, round(self.dpi/96)),
                                         fg if enabled else disabled_fg)
                old = win32gui.SelectObject(dc, pen)
                try:
                    tip = cx + direction*shaft
                    win32gui.MoveToEx(dc, cx-direction*shaft, cy)
                    win32gui.LineTo(dc, tip, cy)
                    win32gui.MoveToEx(dc, tip-direction*radius, cy-radius)
                    win32gui.LineTo(dc, tip, cy)
                    win32gui.LineTo(dc, tip-direction*radius, cy+radius)
                finally:
                    win32gui.SelectObject(dc, old)
                    win32gui.DeleteObject(pen)
        finally:
            win32gui.EndPaint(hwnd, ps)

    def index_at(self, hwnd, lparam):
        x = ctypes.c_short(lparam & 0xffff).value
        y = ctypes.c_short((lparam >> 16) & 0xffff).value
        _, _, w, h = win32gui.GetClientRect(hwnd)
        if 0 <= x < w and 0 <= y < h:
            return int(x >= w//2)
        return -1

    def navigate(self, index):
        hwnd = self.owner
        if (index not in (0, 1) or not self.enabled[index] or not hwnd or self.app.pending or
                self.app.capture_pending or self.app.player_hwnd != hwnd or
                window_identity(hwnd) != self.identity):
            return
        destination = self.navigation_history.destination(index)
        if destination and (self.app.player_mode == "mini" or
                            destination[2] != (hwnd, self.identity)):
            # The target was in a window that no longer exists (or was
            # embedded without browser history). Reopen the remembered URL,
            # retaining the session cursor rather than appending a new entry.
            self.app.actions.put(("navigation_play", (index, hwnd, self.identity)))
            return
        # Keep actual browser navigation for entries in the same window.
        win32gui.PostMessage(hwnd, self.WM_APPCOMMAND, hwnd, (index+1)<<16)
        now = time.monotonic()
        if self.app.player_mode == "normal":
            self.navigation_history.requested(index, now)
        if self.app.player_mode == "normal":
            native = self.native_state or (False, False)
            fallback = self.navigation_history.availability()
            self.set_enabled(tuple(a or b for a, b in zip(native, fallback)))
        self.native_state_next = 0.0
        # Promptly ask the existing passive history reader to confirm the
        # navigation, without waiting for its ordinary periodic interval.
        self.app.history_probe_next = min(self.app.history_probe_next, now + 0.4)

    def wndproc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == win32con.WM_PAINT:
                self.paint(hwnd)
                return 0
            if msg == win32con.WM_ERASEBKGND:
                return 1
            if msg == win32con.WM_MOUSEACTIVATE:
                return 3  # MA_NOACTIVATE (still deliver clicks)
            if msg == win32con.WM_MOUSEMOVE:
                index = self.index_at(hwnd, lparam)
                if index >= 0 and not self.enabled[index]:
                    index = -1
                if index != self.hover:
                    self.hover = index
                    win32gui.InvalidateRect(hwnd, None, False)
                    tme = self.TRACKMOUSEEVENT(ctypes.sizeof(self.TRACKMOUSEEVENT), 2, hwnd, 0)
                    ctypes.windll.user32.TrackMouseEvent(ctypes.byref(tme))
                return 0
            if msg == self.WM_MOUSELEAVE:
                self.hover = self.pressed = -1
                win32gui.InvalidateRect(hwnd, None, False)
                return 0
            if msg == win32con.WM_LBUTTONDOWN:
                self.pressed = self.index_at(hwnd, lparam)
                if self.pressed >= 0 and not self.enabled[self.pressed]:
                    self.pressed = -1
                win32gui.InvalidateRect(hwnd, None, False)
                return 0
            if msg == win32con.WM_LBUTTONUP:
                index = self.index_at(hwnd, lparam)
                if index >= 0 and index == self.pressed:
                    self.navigate(index)
                self.pressed = -1
                win32gui.InvalidateRect(hwnd, None, False)
                return 0
        except Exception as exc:
            if not self.last_warning:
                self.last_warning = True
                print("Navigation buttons:",type(exc).__name__,str(exc),flush=True)
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)


class MiniPlayer:
    def __init__(self):
        show_on_startup = load_player_visibility()
        apply_native_menu_theme()
        self.root = TkinterDnD.Tk()
        self.root.withdraw()
        self.root.title(APP_NAME)
        self.root.resizable(False, False)
        self.root.attributes("-topmost", True)  # Only the drop target; the player remains normal.
        self.root.protocol("WM_DELETE_WINDOW", self.hide_launcher)
        self.actions = queue.Queue()
        self.navigation_strip = PlayerNavigationStrip(self)
        self.history = load_video_history()
        self.history_probe = None
        self.history_probe_dir = None
        self.history_probe_window = None
        self.history_probe_deadline = 0.0
        self.history_probe_next = 0.0
        self.history_probe_caption = None
        self.history_probe_failed_caption = None
        self.history_clear_caption = None
        self.brave = find_brave()
        self.player_hwnd = None
        self.player_identity = None
        self.switch_bounds = None
        self.placement_serial = 0
        self.pending = None
        self.exiting = False
        self.exit_requested = False
        self.console_exit_requested = False
        self.managed_windows = {}
        self.cleanup_markers = {}
        self.cleanup_dir = None
        self.cleanup_process = None
        self.cleanup_state = None
        self.cleanup_signature = None
        self.cleanup_retry_at = 0.0
        self.player_snapshot = None
        self.last_player_visible = False
        self.recovery = None
        self.recovery_allowed = True
        self.mini_fullscreen = load_layout_preference()  # Persistent layout preference.
        self.embedding_fallback = False  # Current video requires the ordinary YouTube page.
        self.player_mode = "normal"
        self.player_url = None
        self.original_title = None
        self.embed_token = None
        self.embed_host = None
        self.embed_failure_handled = None
        self.capture_pending = False
        self.prefer_masked_capture = False
        self.drag_origin = None
        self.drag_button_down = False
        self.drag_overlay = None
        self.drag_overlay_rect = None
        self.drag_overlay_target = None
        self.drag_overlay_active = False
        self.drag_released_at = None
        self.drag_target_retry_at = 0.0
        self.transition_cover = None
        self.transition_cover_image = None
        self.capture_process = None
        self.capture_dir = None
        self.manual_timestamp_target = None
        self.about_window = None
        self.about_appearance = None
        self.launcher_last_size = None
        self.launcher_clamp_scheduled = False
        self.embed_autoplay_tried = None
        self.embed_autoplay_attempts = 0
        self.embed_autoplay_last = 0.0
        self.autoplay_process = None
        self.autoplay_deadline = 0.0
        self.embed_attached_at = 0.0

        self.drop_dpi = None
        self.drop_dark = None
        self.last_appearance_check = 0.0
        self.drop_font = tkfont.Font(root=self.root, family="Segoe UI", size=-12)
        self.status_font = tkfont.Font(root=self.root, family="Segoe UI", size=-11)
        self.drop_frame = tk.Frame(self.root, borderwidth=0, highlightthickness=0)
        self.drop_frame.pack(fill="both", expand=True)
        # An empty one-pixel spacer supplies a natural minimum width; this
        # also works when Tk marks a window non-resizable.
        self.width_spacer = tk.Frame(self.drop_frame, height=1, borderwidth=0, highlightthickness=0)
        self.width_spacer.pack()
        self.logo = tk.Label(self.drop_frame, borderwidth=0, highlightthickness=0)
        self.logo.pack()
        self.prompt = tk.Label(
            self.drop_frame, text="Drag and drop a YouTube video link here",
            anchor="center", font=self.drop_font, borderwidth=0
        )
        self.prompt.pack()
        self.hint = tk.Label(
            self.drop_frame, text="Or press Ctrl+V to paste a link",
            anchor="center", font=self.drop_font, borderwidth=0
        )
        self.hint.pack()
        self.status = tk.StringVar(value="" if self.brave else "Brave was not found.")
        self.status_label = tk.Label(
            self.drop_frame, textvariable=self.status, anchor="center",
            justify="center", font=self.status_font, borderwidth=0
        )
        self.status_label.pack()
        for target in (self.root, self.drop_frame, self.width_spacer, self.logo, self.prompt, self.hint, self.status_label):
            target.drop_target_register(DND_TEXT, DND_FILES)
            target.dnd_bind("<<Drop>>", self.on_drop)
        self.root.bind("<Control-v>", self.on_paste)
        self.root.bind("<Control-V>", self.on_paste)
        self.root.bind("<Escape>", self.hide_launcher)
        self.root.bind("<Configure>", self.on_launcher_configure, add="+")

        self.root.update_idletasks()
        self.refresh_drop_appearance(force=True)
        self.root.update_idletasks()
        if show_on_startup:
            self.root.deiconify()
            self.root.update_idletasks()
            self.place_launcher()
            self.root.after_idle(self.finish_launcher_map)

        # Only the invisible default action is bold in a native Windows
        # menu. The visible item is a regular, independently checkable item.
        self.tray_player_shown=self.root.state() not in ("withdrawn","iconic")
        self.icon = HistoryTrayIcon(
            self, "YouTubeMiniPlayer", tray_image(), APP_NAME,
            pystray.Menu(
                pystray.MenuItem("Show / Hide shortcut", self.enqueue("toggle"),
                                 default=True, visible=False),
                pystray.MenuItem("Show / Hide player", self.enqueue("toggle"),
                                 checked=lambda item: self.tray_player_shown),
                pystray.MenuItem("Mini full screen mode", self.enqueue("fullscreen"), checked=lambda item: self.mini_fullscreen),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Close video", self.enqueue("close"),
                                 enabled=lambda item: bool(self.player_hwnd and self.player_identity)),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("About", self.enqueue("about")),
                pystray.MenuItem("Exit", self.enqueue("exit"))
            )
        )
        # On Windows pystray can run its message loop on a worker.
        # Own that thread explicitly rather than leaving run_detached() to
        # create a non-daemon worker that could keep the CLI alive on exit.
        self.tray_stopping = False
        self.tray_thread = threading.Thread(
            target=self.icon.run, name="YouTubeMiniPlayerTray", daemon=True
        )
        self.tray_thread.start()
        self.root.after(100, self.tick)
        self.root.after(15, self.poll_link_drag)
        self.root.after(100, self.poll_navigation_strip)

    def refresh_drop_appearance(self, force=False):
        dpi = window_dpi(self.root)
        dark = windows_dark_theme()
        dpi_changed = dpi != self.drop_dpi
        theme_changed = dark != self.drop_dark
        if dpi_changed:
            scale = dpi / 96
            def dip(n):
                return max(1, round(n * scale))
            self.drop_font.configure(size=-dip(12))
            self.status_font.configure(size=-dip(11))
            self.drop_frame.configure(padx=dip(16), pady=dip(16))
            self.logo.pack_configure(pady=(0, dip(8)))
            self.prompt.pack_configure(pady=(0, dip(8)))
            self.status_label.pack_configure(pady=(dip(6), 0))
            self.status_label.configure(wraplength=dip(300))
            # Keep the full application name comfortably visible beside the
            # native caption buttons even at 200% and 300% DPI.
            self.root.minsize(dip(340), 1)
            self.width_spacer.configure(width=dip(308), height=1)
            self.drop_image = ImageTk.PhotoImage(video_icon(dip(84)), master=self.root)
            self.logo.configure(image=self.drop_image)
            # Supply multiple native-size icons so Windows can choose an
            # appropriately sharp title-bar/taskbar icon at any DPI.
            icon_sizes = sorted({16, 20, 24, 32, 40, 48, 64, 96, dip(16)}, reverse=True)
            self.window_icons = [ImageTk.PhotoImage(video_icon(n), master=self.root) for n in icon_sizes]
            self.root.iconphoto(True, *self.window_icons)
            self.drop_dpi = dpi
        if theme_changed or force:
            background = "#202020" if dark else "#f0f0f0"
            foreground = "#f5f5f5" if dark else "#111111"
            secondary = "#cccccc" if dark else "#333333"
            self.root.configure(background=background)
            self.drop_frame.configure(background=background)
            self.width_spacer.configure(background=background)
            self.logo.configure(background=background)
            self.prompt.configure(background=background, foreground=foreground)
            self.hint.configure(background=background, foreground=secondary)
            self.status_label.configure(background=background, foreground=foreground)
            set_dark_titlebar(self.root, dark)
            self.drop_dark = dark

    def place_launcher(self):
        # The work area excludes the taskbar on any edge. Use the true native
        # outer frame, not Tk's requested client height, including DPI borders.
        keep_dialog_in_work_area(self.root,"corner",win32gui.GetCursorPos())

    def finish_launcher_map(self):
        if not self.exiting and self.root.state()!="withdrawn":
            self.refresh_drop_appearance(force=True)
            self.root.update_idletasks()
            keep_dialog_in_work_area(self.root)

    def on_launcher_configure(self,event):
        if event.widget is not self.root:
            return
        size=(event.width,event.height)
        if size==self.launcher_last_size:
            return
        self.launcher_last_size=size
        if not self.launcher_clamp_scheduled:
            self.launcher_clamp_scheduled=True
            self.root.after_idle(self.clamp_launcher)

    def clamp_launcher(self):
        self.launcher_clamp_scheduled=False
        if not self.exiting:
            keep_dialog_in_work_area(self.root)

    def open_about(self):
        win = self.about_window
        if win is not None and win.winfo_exists():
            win.deiconify()
            win.lift()
            win.focus_force()
            return
        win = self.about_window = tk.Toplevel(self.root)
        win.withdraw()
        win.attributes("-alpha",0.0)
        about_point=win32gui.GetCursorPos()
        win.title("About " + APP_NAME)
        win.resizable(False,False)
        win.attributes("-topmost",True)
        win.iconphoto(False,*self.window_icons)
        self.about_appearance = None
        self.about_heading = tk.Label(win,text=APP_NAME)
        self.about_heading.pack()
        self.about_version = tk.Label(win,text="Version "+application_version())
        self.about_version.pack()
        self.about_author = tk.Label(win,text="Written by Gal Shemesh (PacketLauncher)")
        self.about_author.pack()
        self.about_link = tk.Label(win,text="github.com/packetlauncher",cursor="hand2",takefocus=True)
        self.about_link.pack()
        def navigate(event=None):
            webbrowser.open("https://github.com/packetlauncher")
        self.about_link.bind("<Button-1>",navigate)
        self.about_link.bind("<Return>",navigate)
        def close(event=None):
            self.about_window=None
            self.about_appearance=None
            win.destroy()
        self.about_ok = tk.Button(win,text="OK",width=14,command=close,default="active")
        self.about_ok.pack()
        win.protocol("WM_DELETE_WINDOW",close)
        win.bind("<Escape>",close)
        self.about_ok.bind("<Return>",close)
        # Tk needs a mapped native frame to resolve the true outer size and
        # monitor DPI. Map at zero opacity; reveal only at its final center.
        self.refresh_about_appearance(force=True)
        win.update_idletasks()
        win.deiconify()
        win.update_idletasks()
        keep_dialog_in_work_area(win,"center",about_point)
        def reveal():
            if self.about_window is not win or not win.winfo_exists():
                return
            self.refresh_about_appearance(force=True)
            win.update_idletasks()
            keep_dialog_in_work_area(win,"center",about_point)
            win.update_idletasks()
            win.attributes("-alpha",1.0)
            win.lift()
            win.focus_force()
            self.about_ok.focus_set()
        win.after_idle(reveal)

    def refresh_about_appearance(self,force=False):
        win=self.about_window
        if win is None or not win.winfo_exists():
            return
        dpi=window_dpi(win)
        dark=windows_dark_theme()
        if not force and self.about_appearance==(dpi,dark):
            return
        def px(n): return max(1,round(n*dpi/96))
        background="#202020" if dark else "#f0f0f0"
        foreground="#f5f5f5" if dark else "#111111"
        link_color="#77baff" if dark else "#0066cc"
        font=("Segoe UI",-px(12))
        win.configure(bg=background)
        win.minsize(px(330),1)
        for label in (self.about_heading,self.about_version,self.about_author,self.about_link):
            label.configure(bg=background,fg=foreground,font=font)
        self.about_heading.configure(font=("Segoe UI",-px(16),"bold"))
        self.about_heading.pack_configure(padx=px(20),pady=(px(18),px(4)))
        self.about_version.pack_configure(pady=(0,px(6)))
        self.about_author.pack_configure(padx=px(18))
        self.about_link.configure(fg=link_color,font=("Segoe UI",-px(12),"underline"))
        self.about_link.pack_configure(pady=(px(5),px(12)))
        self.about_ok.configure(font=font,bg="#333333" if dark else "#e8e8e8",fg=foreground,
                                activebackground="#444444" if dark else "#dddddd",
                                activeforeground=foreground,highlightbackground=background,
                                relief="flat",borderwidth=0,padx=px(8),pady=px(5))
        self.about_ok.pack_configure(pady=(0,px(18)))
        set_dark_titlebar(win,dark)
        self.about_appearance=(dpi,dark)
        win.update_idletasks()
        keep_dialog_in_work_area(win)

    def enqueue(self, action):
        def callback(icon, item):
            self.actions.put(action)
        return callback

    def set_history(self, entries):
        entries = trim_video_history(entries)
        if entries == self.history:
            return True
        if save_video_history(entries):
            self.history = entries
            return True
        return False

    def record_history(self, url):
        return self.set_history(recent_video_entries(self.history, url))

    def update_history_title(self, title):
        key = history_key(self.player_url)
        if not key or not title:
            return
        title = " ".join(title.split())
        if not title or title.lower() in ("youtube", "brave", "new tab", APP_NAME.lower()):
            return
        self.set_history((url, title if history_key(url) == key else old_title, pinned)
                         for url, old_title, pinned in self.history)

    def observe_history_video(self, url, title=None, caption=None):
        """Record a verified change of video, not repeated metadata updates."""
        key = history_key(url)
        if not key:
            return
        previous_key = history_key(self.player_url)
        if key != previous_key:
            # Also observe verified navigation while the player is hidden.
            # The title-bar poll only runs its state refresh when visible.
            strip = self.navigation_strip
            if self.player_hwnd and self.player_identity:
                now = time.monotonic()
                window = (self.player_hwnd, self.player_identity)
                if not strip.navigation_history.observed:
                    strip.navigation_history.observe(previous_key, now, window, self.player_url)
                strip.navigation_history.observe(key, now, window, url)
                strip.native_state_next = 0.0
            # Normal playback may have advanced while the list was being cleared.
            suppress = (caption is not None and self.history_clear_caption == caption)
            self.history_clear_caption = None
            self.player_url = youtube_url(url)
            self.original_title = caption
            if not suppress:
                self.record_history(self.player_url)
            print("Current video changed:", key, flush=True)
        elif caption is not None:
            self.original_title = caption
            if self.history_clear_caption == caption:
                self.history_clear_caption = None
        if title:
            self.update_history_title(title)

    def stop_history_probe(self):
        process, directory = self.history_probe, self.history_probe_dir
        self.history_probe = self.history_probe_dir = None
        if process is not None:
            try:
                if process.poll() is None:
                    process.terminate()
            except Exception:
                pass
        if directory:
            shutil.rmtree(directory, ignore_errors=True)

    def reset_history_probe(self):
        self.stop_history_probe()
        self.history_probe_window = None
        self.history_probe_caption = None
        self.history_probe_failed_caption = None
        self.history_probe_next = 0.0
        self.history_clear_caption = None

    def poll_normal_history(self, hwnd, caption):
        # Detached UIA helper: a slow COM provider cannot stall Tk or playback.
        # Probe promptly on caption changes, with a periodic check for different
        # videos with identical titles. All results are checked against the HWND.
        identity = self.player_identity
        window = (hwnd, identity)
        if self.history_probe_window != window:
            self.reset_history_probe()
            self.history_probe_window = window
        now = time.monotonic()
        if caption != self.history_probe_caption:
            self.stop_history_probe()
            self.history_probe_caption = caption
            self.history_probe_next = now + 0.8
            if self.history_clear_caption != caption:
                self.history_clear_caption = None
        if self.history_probe is not None:
            code = self.history_probe.poll()
            if code is None and now < self.history_probe_deadline:
                return
            result = {}
            try:
                result = json.loads((Path(self.history_probe_dir)/"history.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
            self.stop_history_probe()
            if (isinstance(result, dict) and result.get("url") and
                    result.get("caption") == caption and window_identity(hwnd) == identity
                    and self.player_hwnd == hwnd and self.player_identity == identity):
                title = caption.strip()
                if title.lower().endswith(" - brave"):
                    title = title[:-len(" - Brave")].strip()
                if title.lower().endswith(" - youtube"):
                    title = title[:-len(" - YouTube")].strip()
                if (history_key(result["url"]) == history_key(self.player_url)
                        and self.original_title and caption != self.original_title):
                    # The title may advance before the accessibility document's
                    # URL. Keep the old title/URL pair and retry promptly.
                    if self.history_probe_failed_caption != caption:
                        self.history_probe_failed_caption = caption
                        print("History URL still refers to the previous video:",
                              result.get("diagnostics", ""), flush=True)
                    self.history_probe_next = now + 3.0
                else:
                    if history_key(result["url"]) != history_key(self.player_url):
                        print("History navigation:", result.get("diagnostics", ""), flush=True)
                    self.observe_history_video(result["url"], title, caption)
                    self.history_probe_failed_caption = None
                    self.history_probe_next = now + 20.0
            else:
                # Accessibility may temporarily be unavailable as a page loads.
                changed = caption != self.original_title
                if self.history_probe_failed_caption != caption:
                    self.history_probe_failed_caption = caption
                    print("History URL not available:", result.get("diagnostics", "")
                          if isinstance(result, dict) and result else
                          ("helper timed out" if code is None else f"helper exited ({code})"), flush=True)
                    self.history_probe_next = now + (3.0 if changed else 20.0)
                else:
                    if changed and self.history_probe_failed_caption == caption:
                        # A title change without an exposed URL cannot safely
                        # be turned into a playable history entry.
                        self.history_probe_next = now + 15.0
                    else:
                        self.history_probe_next = now + 20.0
            return
        if now < self.history_probe_next:
            return
        try:
            self.history_probe_dir = tempfile.mkdtemp(prefix="YouTubeMiniPlayer-history-")
            command = [sys.executable]
            if not getattr(sys, "frozen", False):
                command.append(str(Path(__file__).resolve()))
            command.extend(["--history-probe-worker", str(hwnd), str(identity[0]),
                            str(identity[1]), str(os.getpid()),
                            str(Path(self.history_probe_dir)/"history.json")])
            self.history_probe = subprocess.Popen(command, shell=False,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.history_probe_deadline = now + 15.0
        except Exception as exc:
            self.stop_history_probe()
            self.history_probe_next = now + 20.0
            print("History URL probe:", type(exc).__name__, flush=True)

    def replay_history(self, url):
        if self.pending or self.capture_pending or self.exiting or self.exit_requested:
            return
        if not any(history_key(old) == history_key(url) for old, _, _ in self.history):
            return
        self.manual_timestamp_target = None
        if self.valid_player() or self.try_recover_player():
            if not win32gui.IsWindowVisible(self.player_hwnd) or win32gui.IsIconic(self.player_hwnd):
                self.reveal_player(self.player_hwnd, self.player_identity)
        self.play(url, replace_in_place=True)

    def replay_navigation(self, direction, hwnd, identity):
        if (self.pending or self.capture_pending or self.exiting or self.exit_requested
                or (self.player_hwnd, self.player_identity) != (hwnd, identity)
                or not self.valid_player()):
            return
        destination = self.navigation_strip.navigation_history.destination(direction)
        if not destination:
            return
        target, url, _ = destination
        self.placement_serial += 1
        self.switch_bounds = None
        self.manual_timestamp_target = None
        if self.launch_video(url, self.player_mode, switching=True,
                             embedding_fallback=self.embedding_fallback,
                             navigation_target=target):
            self.record_history(url)

    def clear_history(self):
        if self.history and messagebox.askyesno(
                APP_NAME, "Are you sure that you want to delete recent files list?",
                parent=self.root, default=messagebox.NO):
            clear_pinned = not any(pinned for _, _, pinned in self.history)
            if not clear_pinned:
                clear_pinned = messagebox.askyesno(
                    APP_NAME, "Do you also want to delete pinned videos?",
                    parent=self.root, default=messagebox.NO)
            if self.player_hwnd and self.player_mode == "normal":
                try:
                    caption = win32gui.GetWindowText(self.player_hwnd).strip()
                    self.history_clear_caption = caption if caption != self.original_title else None
                except Exception:
                    pass
            elif self.player_mode == "mini" and self.embed_host and self.embed_token:
                state = self.embed_host.state(self.embed_token)
                if state and state.get("start_sent") and state.get("video_url"):
                    self.observe_history_video(state["video_url"], state.get("video_title"))
            self.set_history(() if clear_pinned else
                             (entry for entry in self.history if entry[2]))

    def remove_history(self, url):
        key = history_key(url)
        self.set_history(entry for entry in self.history if history_key(entry[0]) != key)

    def pin_history(self, url, pinned):
        key = history_key(url)
        self.set_history((old, title, pinned if history_key(old) == key else was_pinned)
                         for old, title, was_pinned in self.history)

    def move_history(self, url, neighbor_url):
        entries = list(self.history)
        key, neighbor_key = history_key(url), history_key(neighbor_url)
        index = next((i for i, entry in enumerate(entries) if history_key(entry[0]) == key), None)
        target = next((i for i, entry in enumerate(entries) if history_key(entry[0]) == neighbor_key), None)
        if (index is not None and target is not None and index != target
                and entries[index][2] == entries[target][2]):
            entries.insert(target, entries.pop(index))
            self.set_history(entries)

    def track_player_window(self,hwnd,identity):
        self.managed_windows[hwnd]=identity
        marker="YouTubeMiniPlayer.owned."+uuid.uuid4().hex
        if mark_player_window(hwnd,identity,marker):
            self.cleanup_markers[hwnd]=(identity,marker)
        else:
            self.cleanup_markers.pop(hwnd,None)
        # Publish immediately, before the detected window starts playback.
        self.sync_cleanup_worker()

    def sync_cleanup_worker(self):
        for hwnd,(identity,marker) in list(self.cleanup_markers.items()):
            if self.managed_windows.get(hwnd)!=identity:
                self.cleanup_markers.pop(hwnd,None)
        records=[{"hwnd":hwnd,"pid":identity[0],"created":identity[1],"marker":marker}
                 for hwnd,(identity,marker) in sorted(self.cleanup_markers.items())]
        if not records and not self.cleanup_dir:
            return
        now=time.monotonic()
        if now<self.cleanup_retry_at:
            return
        try:
            if not self.cleanup_dir:
                self.cleanup_dir=tempfile.mkdtemp(prefix="YouTubeMiniPlayer-cleanup-")
                self.cleanup_state=Path(self.cleanup_dir)/"windows.json"
            signature=json.dumps(records,sort_keys=True)
            if signature!=self.cleanup_signature or not self.cleanup_state.is_file():
                self.cleanup_state.parent.mkdir(parents=True,exist_ok=True)
                tmp=self.cleanup_state.with_suffix(".tmp")
                tmp.write_text(signature,encoding="utf-8")
                os.replace(tmp,self.cleanup_state)
                self.cleanup_signature=signature
            if not records:
                return
            if self.cleanup_process is None or self.cleanup_process.poll() is not None:
                command=[sys.executable]
                env=os.environ.copy()
                if not getattr(sys,"frozen",False):
                    command.append(str(Path(__file__).resolve()))
                else:
                    # This helper must safely outlive a one-file EXE, with its
                    # own extraction directory instead of the parent's.
                    env["PYINSTALLER_RESET_ENVIRONMENT"]="1"
                command.extend(["--cleanup-worker",str(os.getpid()),
                                str(psutil.Process(os.getpid()).create_time()),str(self.cleanup_state)])
                self.cleanup_process=subprocess.Popen(command,shell=False,env=env,stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        except (OSError,psutil.Error):
            self.cleanup_retry_at=now+2.0
            print("Could not start/update the player cleanup helper.",flush=True)

    def remember_player(self):
        hwnd = self.player_hwnd
        if not hwnd or window_identity(hwnd) != self.player_identity:
            return
        try:
            self.last_player_visible=bool(win32gui.IsWindowVisible(hwnd) and not win32gui.IsIconic(hwnd))
            app_id = window_app_id(hwnd)
            title = win32gui.GetWindowText(hwnd).strip()
            title_key = title.lower().removesuffix(" - brave").strip()
            if self.player_mode == "normal" and self.original_title is None and title_key.endswith(" - youtube"):
                self.original_title = title
            if not self.pending and not self.capture_pending:
                if self.player_mode == "normal":
                    if self.original_title == title and title_key.endswith(" - youtube"):
                        clean_title = title.removesuffix(" - Brave").strip()
                        self.update_history_title(clean_title[:-len(" - YouTube")].strip())
                    if title_key.endswith(" - youtube"):
                        self.poll_normal_history(hwnd, title)
                elif self.player_mode == "mini" and self.embed_host and self.embed_token:
                    self.stop_history_probe()
                    state = self.embed_host.state(self.embed_token)
                    if state and state.get("video_url") and state.get("start_sent") and not state.get("error"):
                        self.observe_history_video(state["video_url"], state.get("video_title"))
            # Do not use a common ID already shared by a regular Brave window,
            # or a generic loading title, as a recovery identity.
            if not app_id or "youtube" not in app_id.lower():
                # Never treat an unrecognized or generic Brave app ID as
                # belonging to our player, even if its title matches.
                self.player_snapshot = None
                return
            if title_key in ("", "youtube", "brave", "new tab"):
                return
            if any(window_app_id(other) == app_id for other in brave_windows() if other != hwnd):
                self.player_snapshot = None
                return
            self.player_snapshot = {
                "identity": self.player_identity, "app_id": app_id, "title": title,
                "mode": self.player_mode, "url": self.player_url,
                "embedding_fallback": self.embedding_fallback,
                "embed_token": self.embed_token, "original_title": self.original_title,
                "visible": bool(win32gui.IsWindowVisible(hwnd) and not win32gui.IsIconic(hwnd)),
                "rect": win32gui.GetWindowRect(hwnd)
            }
        except Exception:
            pass

    def valid_player(self):
        if self.player_hwnd and window_identity(self.player_hwnd) == self.player_identity:
            return True
        if self.player_hwnd and self.recovery_allowed and self.player_snapshot:
            if self.player_snapshot["identity"] == self.player_identity:
                self.recovery = {
                    **self.player_snapshot, "lost_at": time.monotonic(),
                    "confirmed": False, "deadline": time.monotonic() + 300
                }
        was_visible=self.last_player_visible
        had_player=bool(self.player_hwnd)
        self.navigation_strip.destroy()
        self.reset_history_probe()
        self.player_hwnd = None
        self.player_identity = None
        self.player_snapshot = None
        self.last_player_visible=False
        if had_player and getattr(self,"icon",None) is not None:
            # pystray's native menu needs refreshing when the HWND disappears.
            self.icon.update_menu()
        if (had_player and was_visible and self.recovery_allowed and not self.pending
                and not self.exiting and not self.exit_requested):
            # Return to the drop window on native title-bar close, including
            # when Brave's last window closes. Recovery tracking is retained.
            self.status.set("")
            self.show_launcher()
        return False

    def try_recover_player(self):
        if not self.recovery or self.pending or self.exiting:
            return False
        snapshot = self.recovery
        now = time.monotonic()
        if now > snapshot["deadline"]:
            self.recovery = None
            return False
        if not snapshot["confirmed"]:
            if not browser_process_gone(snapshot["identity"]):
                if now - snapshot["lost_at"] > 8:
                    # Normal window closure with the Brave process still alive.
                    self.recovery = None
                return False
            snapshot["confirmed"] = True
        match = matching_restored_player(snapshot, brave_windows())
        if not match:
            return False
        hwnd, identity = match
        self.player_hwnd = hwnd
        self.player_identity = identity
        self.track_player_window(hwnd,identity)
        self.recovery = None
        self.player_mode = snapshot.get("mode", "normal")
        self.player_url = snapshot.get("url")
        self.embed_token = snapshot.get("embed_token")
        self.original_title = snapshot.get("original_title")
        self.embedding_fallback = bool(snapshot.get("embedding_fallback",False))
        self.mini_fullscreen = self.player_mode == "mini" or self.embedding_fallback
        self.icon.update_menu()
        try:
            x, y, r, b = snapshot["rect"]
            win32gui.SetWindowPos(hwnd, win32con.HWND_NOTOPMOST, x, y, r-x, b-y, win32con.SWP_NOACTIVATE)
            if not snapshot["visible"]:
                win32gui.ShowWindow(hwnd, win32con.SW_HIDE)
            else:
                remove_taskbar_button(hwnd)
        except Exception:
            pass
        self.remember_player()
        self.root.withdraw()
        self.status.set("")
        print("Restored Brave mini player window reattached.", flush=True)
        return True

    def hide_launcher(self, event=None):
        # The empty window's X/Escape are explicit hide requests, unlike
        # internal withdrawals when attaching or replacing a video.
        self.root.withdraw()
        save_player_visibility(False)
        if getattr(self,"icon",None) is not None:
            self.refresh_tray_visibility()
        return "break"

    def show_launcher(self):
        was_hidden=self.root.state()=="withdrawn"
        self.root.deiconify()
        self.refresh_drop_appearance(force=True)
        self.root.update_idletasks()
        if was_hidden:
            self.place_launcher()
        else:
            keep_dialog_in_work_area(self.root)
        self.root.lift()
        self.root.focus_force()
        self.root.after_idle(self.finish_launcher_map)
        self.root.after(200, self.remove_launcher_taskbar)

    def remove_launcher_taskbar(self):
        if not self.exiting and self.root.state() != "withdrawn":
            remove_taskbar_button(tk_window_handle(self.root))

    def on_drop(self, event):
        self.play(event.data)
        return "copy"

    def on_paste(self, event=None):
        try:
            self.play(self.root.clipboard_get(), pasted=True)
        except tk.TclError:
            self.status.set("The clipboard does not contain a YouTube video link.")
        return "break"

    def play(self, raw, replace_in_place=False, pasted=False):
        self.placement_serial+=1
        self.switch_bounds=None
        if self.pending or self.capture_pending or self.exiting or self.exit_requested:
            return
        try:
            url = dropped_youtube_url(raw, self.root.tk.splitlist)
        except ValueError as exc:
            self.status.set(str(exc))
            return
        if self.manual_timestamp_target:
            hwnd, identity, playing = self.manual_timestamp_target
            if self.player_hwnd == hwnd and window_identity(hwnd) == identity:
                try:
                    url, seconds = timestamped_link(url)
                except ValueError:
                    seconds=None
                self.manual_timestamp_target = None
                self.launch_video(url, "mini", switching=True,
                                  capture={"seconds":seconds,"playing":playing,"captured":time.monotonic(),
                                           "probe_live":seconds is None,"manual":True})
                return
            self.manual_timestamp_target = None
        # A valid clipboard selection belongs in the XML immediately, even
        # if Brave startup or subsequent player identification is delayed.
        # This is separate from the manual current-time paste used to switch
        # the layout of an already playing video.
        saved = self.record_history(url) if pasted else False
        replacing=replace_in_place and self.valid_player()
        mode=("mini" if self.mini_fullscreen else "normal") if (not replacing or self.embedding_fallback) else self.player_mode
        if self.launch_video(url,mode,switching=replacing) and not saved:
            saved = self.record_history(url)
        if pasted:
            print("Pasted video history:", "saved" if saved else "not saved", flush=True)

    def dispose_drag_overlay(self, win):
        if win is not None:
            try:
                for widget in (win, *win.winfo_children()):
                    try:
                        widget.drop_target_unregister()
                    except tk.TclError:
                        pass
                win.destroy()
            except tk.TclError:
                pass

    def hide_drag_overlay(self):
        win = self.drag_overlay
        self.drag_overlay = None
        self.drag_overlay_rect = None
        self.drag_overlay_target = None
        self.drag_overlay_active = False
        self.drag_released_at = None
        self.dispose_drag_overlay(win)

    def reset_link_drag(self):
        self.hide_drag_overlay()
        self.drag_origin = None
        self.drag_target_retry_at = 0.0
        self.drag_button_down = bool(
            win32api.GetAsyncKeyState(win32con.VK_LBUTTON) & 0x8000)

    def set_drag_target_active(self, active, force=False):
        win = self.drag_overlay
        if win is None or (active == self.drag_overlay_active and not force):
            return
        native = tk_window_handle(win)
        style = win32gui.GetWindowLong(native, win32con.GWL_EXSTYLE)
        style = ((style | win32con.WS_EX_NOACTIVATE | win32con.WS_EX_TOOLWINDOW |
                  win32con.WS_EX_LAYERED) & ~win32con.WS_EX_APPWINDOW)
        if active:
            style &= ~win32con.WS_EX_TRANSPARENT
        else:
            style |= win32con.WS_EX_TRANSPARENT
        win32gui.SetWindowLong(native, win32con.GWL_EXSTYLE, style)
        # Fully transparent and click-through while idle. During a drag,
        # one alpha unit is necessary for Windows layered-window hit testing.
        win32gui.SetLayeredWindowAttributes(native, 0, 1 if active else 0,
                                            win32con.LWA_ALPHA)
        self.drag_overlay_active = active
        self.drag_released_at = None

    def receive_player_drop(self, event, win):
        if self.drag_overlay is not win or not self.drag_overlay_active:
            return "refuse_drop"
        target = self.drag_overlay_target
        self.drag_origin = None
        try:
            url = dropped_youtube_url(event.data, self.root.tk.splitlist)
        except ValueError:
            url = None

        # Leave the registered HWND intact while OLE completes its callback.
        # Disarm and launch only after returning to the event loop.
        def finish():
            if self.drag_overlay is not win:
                return
            self.set_drag_target_active(False)
            if (url and target and (self.player_hwnd,self.player_identity)==target
                    and self.valid_player()
                    and win32gui.IsWindowVisible(target[0])
                    and not win32gui.IsIconic(target[0])):
                self.manual_timestamp_target = None
                self.play(url,replace_in_place=True)
        self.root.after_idle(finish)
        if url:
            print("Player drop: YouTube link received.",flush=True)
        return "copy" if url else "refuse_drop"

    def position_drag_target(self, hwnd, rect, force=False):
        # Keep the target immediately above the player, not above the
        # browser or other foreground windows that may overlap the player.
        native = tk_window_handle(self.drag_overlay)
        prev = win32gui.GetWindow(hwnd, win32con.GW_HWNDPREV)
        flags = win32con.SWP_NOACTIVATE | win32con.SWP_NOOWNERZORDER
        if not force and rect == self.drag_overlay_rect and prev == native:
            return
        player_topmost = bool(win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
                              & win32con.WS_EX_TOPMOST)
        target_topmost = bool(win32gui.GetWindowLong(native, win32con.GWL_EXSTYLE)
                              & win32con.WS_EX_TOPMOST)
        if player_topmost != target_topmost:
            win32gui.SetWindowPos(native, win32con.HWND_TOPMOST if player_topmost
                                  else win32con.HWND_NOTOPMOST, 0,0,0,0,
                                  flags | win32con.SWP_NOMOVE | win32con.SWP_NOSIZE)
            prev = win32gui.GetWindow(hwnd, win32con.GW_HWNDPREV)
        x,y,r,b=rect
        if prev == native:
            insert_after = 0
            flags |= win32con.SWP_NOZORDER
        elif (prev and bool(win32gui.GetWindowLong(prev,win32con.GWL_EXSTYLE)
                            & win32con.WS_EX_TOPMOST)==player_topmost):
            insert_after = prev
        else:
            insert_after = win32con.HWND_TOPMOST if player_topmost else win32con.HWND_TOP
        win32gui.SetWindowPos(native,insert_after,x,y,r-x,b-y,flags)
        self.drag_overlay_rect=rect

    def prepare_drag_target(self, hwnd, rect):
        # Register once for this visible player session, before the browser
        # starts its OLE drag. On hide/show, create a new registered HWND.
        self.hide_drag_overlay()
        win = self.drag_overlay = tk.Toplevel(self.root)
        win.withdraw()
        win.overrideredirect(True)
        win.attributes("-alpha", 0.0)
        win.configure(bg="#000000", borderwidth=0, highlightthickness=0)
        frame = tk.Frame(win, bg="#000000", borderwidth=0, highlightthickness=0)
        frame.pack(fill="both", expand=True)
        x,y,r,b=rect
        win.geometry(f"{r-x}x{b-y}")
        win.update_idletasks()
        self.set_drag_target_active(False, force=True)
        win.deiconify()
        win.update_idletasks()
        self.set_drag_target_active(False, force=True)
        for widget in (win,frame):
            widget.drop_target_register(DND_TEXT,DND_FILES)
            widget.dnd_bind("<<Drop>>",lambda event, surface=win:
                            self.receive_player_drop(event,surface))
        self.position_drag_target(hwnd,rect,force=True)
        self.drag_overlay_target=(hwnd,self.player_identity)
        print("Player drop target ready.",flush=True)

    def poll_navigation_strip(self):
        if self.exiting:
            return
        try:
            self.navigation_strip.sync()
        finally:
            if not self.exiting:
                delay = 15 if self.navigation_strip.hwnd and self.player_hwnd else 70
                self.root.after(delay, self.poll_navigation_strip)

    def poll_link_drag(self):
        if self.exiting:
            return
        try:
            if self.pending and not self.pending["candidate"]:
                self.find_pending_candidate()
            down=bool(win32api.GetAsyncKeyState(win32con.VK_LBUTTON)&0x8000)
            point=win32gui.GetCursorPos()
            hwnd=self.player_hwnd
            eligible=(hwnd and not self.pending and not self.capture_pending
                      and not self.exit_requested and self.valid_player()
                      and win32gui.IsWindowVisible(hwnd) and not win32gui.IsIconic(hwnd))
            if not eligible:
                if self.drag_overlay is not None:
                    self.hide_drag_overlay()
                self.drag_origin=None
                self.drag_button_down=down
                return

            left,top,right,bottom=win32gui.GetClientRect(hwnd)
            x,y=win32gui.ClientToScreen(hwnd,(left,top))
            r,b=win32gui.ClientToScreen(hwnd,(right,bottom))
            rect=(x,y,r,b)
            if r<=x or b<=y:
                self.reset_link_drag()
                return
            if self.drag_overlay_target!=(hwnd,self.player_identity):
                if time.monotonic()<self.drag_target_retry_at:
                    self.drag_button_down=down
                    return
                self.prepare_drag_target(hwnd,rect)

            if (down and not self.drag_button_down and point_window(hwnd,point)
                    or win32api.GetAsyncKeyState(win32con.VK_LWIN)&0x8000
                    or win32api.GetAsyncKeyState(win32con.VK_RWIN)&0x8000
                    or win32api.GetAsyncKeyState(win32con.VK_MENU)&0x8000):
                self.placement_serial+=1
            if down and not self.drag_button_down:
                # A release grace period from a cancelled drag must not
                # swallow a subsequent ordinary click on the player.
                self.set_drag_target_active(False)
                self.drag_origin=None
                over_nav = (self.navigation_strip.hwnd and
                            win32gui.WindowFromPoint(point)==self.navigation_strip.hwnd)
                if not point_window(hwnd,point) and not over_nav:
                    self.drag_origin=point
                    # Arm immediately at the outside press, regardless of
                    # whichever window Chromium's drag image covers later.
                    self.position_drag_target(hwnd,rect,force=True)
                    self.set_drag_target_active(True)

            if self.drag_overlay_active:
                self.position_drag_target(hwnd,rect)
                if down:
                    self.drag_released_at=None
                elif self.drag_released_at is None:
                    self.drag_released_at=time.monotonic()
                elif time.monotonic()-self.drag_released_at>=0.20:
                    self.set_drag_target_active(False)
            elif rect!=self.drag_overlay_rect:
                self.position_drag_target(hwnd,rect)

            self.drag_button_down=down
            if not down:
                self.drag_origin=None
        except Exception as exc:
            self.hide_drag_overlay()
            self.drag_origin=None
            self.drag_button_down=bool(win32api.GetAsyncKeyState(win32con.VK_LBUTTON)&0x8000)
            self.drag_target_retry_at=time.monotonic()+1.0
            print("Drop target:",type(exc).__name__,str(exc),flush=True)
        finally:
            if not self.exiting:
                self.root.after(15,self.poll_link_drag)

    def launch_video(self, url, mode, switching=False, capture=None, embedding_fallback=False,
                     navigation_target=None):
        if self.pending or self.exiting or self.exit_requested:
            return False
        self.brave = self.brave or find_brave()
        if not self.brave:
            messagebox.showerror(APP_NAME, "Brave could not be found. Install Brave and try again.", parent=self.root)
            return False
        if navigation_target is None:
            self.navigation_strip.hide()
        self.reset_history_probe()
        self.stop_autoplay_helper()
        self.valid_player()
        self.try_recover_player()
        self.recovery = None
        old_hwnd = self.player_hwnd
        navigation = (self.navigation_strip.navigation_history
                      if switching and old_hwnd else PlayerNavigationHistory())
        if switching and old_hwnd:
            navigation.observe(history_key(self.player_url), time.monotonic(),
                               (old_hwnd, self.player_identity), self.player_url)
        if switching and old_hwnd and mode=="mini" and self.player_mode=="mini" and self.embed_token and self.embed_host:
            state=self.embed_host.state(self.embed_token)
            if state and (time.monotonic()-state["reported_at"]<5 or not state["reported_at"]):
                if self.embed_host.replace_video(self.embed_token,url):
                    self.player_url=url
                    navigation.attach(history_key(url), (old_hwnd, self.player_identity), url,
                                      navigation_target)
                    self.navigation_strip.navigation_history = navigation
                    self.navigation_strip.native_state_next = 0.0
                    self.original_title=None
                    self.embed_failure_handled=None
                    self.embed_autoplay_tried=None
                    self.embed_autoplay_attempts=0
                    self.embed_autoplay_last=0.0
                    self.embed_attached_at=time.monotonic()
                    self.status.set("")
                    print("Replacing video inside existing mini full screen window.",flush=True)
                    self.root.withdraw()
                    return True
        rect = None
        visible = True
        title = None
        if old_hwnd and switching:
            try:
                visible = win32gui.IsWindowVisible(old_hwnd) and not win32gui.IsIconic(old_hwnd)
                if not win32gui.IsIconic(old_hwnd):
                    rect = physical_window_rect(old_hwnd)
                else:
                    _,_,_,_,normal=win32gui.GetWindowPlacement(old_hwnd)
                    monitor=win32api.GetMonitorInfo(win32api.MonitorFromWindow(
                        old_hwnd,win32con.MONITOR_DEFAULTTONEAREST))
                    dx=monitor["Work"][0]-monitor["Monitor"][0]
                    dy=monitor["Work"][1]-monitor["Monitor"][1]
                    if win32gui.GetWindowLong(old_hwnd,win32con.GWL_EXSTYLE)&win32con.WS_EX_TOOLWINDOW:
                        dx=dy=0
                    rect=(normal[0]+dx,normal[1]+dy,normal[2]+dx,normal[3]+dy)
                if rect and (rect[2]<=rect[0] or rect[3]<=rect[1]):
                    rect=None
                title = win32gui.GetWindowText(old_hwnd)
            except Exception as exc:
                print("Source window bounds:",type(exc).__name__,str(exc),flush=True)
            if (mode!=self.player_mode and self.switch_bounds
                    and self.switch_bounds[:2]==(old_hwnd,self.player_identity)):
                rect=self.switch_bounds[2]
            print("Source player bounds:",rect,flush=True)
        before = brave_windows()
        token = marker = None
        launch_url = url
        try:
            if mode == "mini":
                if self.embed_host is None:
                    self.embed_host = EmbedHost()
                token, marker, launch_url = self.embed_host.create(
                    url,title,want_play=True,live=bool(capture and capture.get("live")),
                    without_time=bool(capture and capture.get("without_time"))
                )
            # The pre-v021 Brave launch was reliable: do not minimize, hide,
            # or pass startup geometry hints to the shared browser process.
            subprocess.Popen([self.brave, "--app=" + launch_url],shell=False)
        except OSError as exc:
            if self.embed_host:
                self.embed_host.discard(token)
            self.status.set(f"Could not launch Brave: {exc}")
            if switching and self.valid_player():
                self.reveal_player(self.player_hwnd,self.player_identity)
                print("Could not launch replacement Brave window:",str(exc),flush=True)
            else:
                self.show_launcher()
            return False
        self.pending = {
            "before": before, "deadline": time.monotonic() + 35,
            "mode": mode,"token":token,"marker":marker,"url":url,
            "rect":rect,"visible":visible,"candidate":None,
            "candidate_identity":None,"capture":capture,
            "embedding_fallback":bool(embedding_fallback),
            "navigation_history":navigation,"navigation_target":navigation_target
        }
        self.status.set("Opening the YouTube player..." if mode == "mini" else "Opening the Brave app window...")
        return True

    def pending_failed(self, message):
        self.remove_transition_cover()
        pending = self.pending
        if not pending:
            return
        candidate = pending.get("candidate")
        if candidate:
            if close_window(candidate, pending["candidate_identity"]):
                self.managed_windows.pop(candidate, None)
        if self.embed_host:
            self.embed_host.discard(pending.get("token"))
        self.pending = None
        if self.valid_player():
            self.mini_fullscreen = self.player_mode == "mini" or self.embedding_fallback
        else:
            self.mini_fullscreen = load_layout_preference()
        self.icon.update_menu()
        self.status.set(message)
        if self.valid_player():
            print(message,flush=True)
            if pending["visible"]:
                self.reveal_player(self.player_hwnd,self.player_identity)
        else:
            self.show_launcher()
        # If this was a direct video-only launch with no regular player,
        # leave the drop window open so the user can reopen normally.
        if self.exit_requested:
            self.exit_requested = False
            messagebox.showwarning(APP_NAME, "Player startup interrupted. Choose Exit again after checking any new Brave window.", parent=self.root)

    def reveal_player(self, hwnd, identity, rect=None):
        """Reveal only the identified app window; leave regular Brave alone."""
        if not hwnd or window_identity(hwnd)!=identity:
            return False
        # Withdraw the launcher/cover before asking Windows for foreground.
        # Otherwise removing an active Tk window can move focus elsewhere.
        self.root.withdraw()
        self.remove_transition_cover()
        try:
            if win32gui.IsIconic(hwnd) or (rect and is_window_maximized(hwnd)):
                win32gui.ShowWindow(hwnd,win32con.SW_RESTORE)
            elif not win32gui.IsWindowVisible(hwnd):
                win32gui.ShowWindow(hwnd,win32con.SW_SHOW)
            if rect:
                place_physical_window(hwnd,rect,win32con.HWND_NOTOPMOST,
                                      win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW)
            else:
                win32gui.SetWindowPos(hwnd,win32con.HWND_NOTOPMOST,0,0,0,0,
                                     win32con.SWP_NOMOVE | win32con.SWP_NOSIZE |
                                     win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW)
            # HWND_NOTOPMOST places it at the top of the normal band, not
            # permanently above other apps. Explicit foreground handoff
            # applies to BOTH normal and mini full screen transitions.
            win32gui.BringWindowToTop(hwnd)
            activate_player(hwnd,identity)
            remove_taskbar_button(hwnd)
            if rect:
                place_physical_window(hwnd,rect,0,win32con.SWP_NOZORDER |
                                      win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW)
            return bool(win32gui.IsWindowVisible(hwnd) and not win32gui.IsIconic(hwnd))
        except Exception as exc:
            print("Player reveal:",type(exc).__name__,str(exc),flush=True)
            return False

    def verify_replacement_geometry(self, hwnd, identity, rect):
        """Correct Chromium's delayed startup bounds without affecting focus."""
        self.placement_serial+=1
        serial=self.placement_serial
        def verify(last=False):
            if (serial!=self.placement_serial or self.exiting or self.pending
                    or (self.player_hwnd,self.player_identity)!=(hwnd,identity)
                    or window_identity(hwnd)!=identity or not win32gui.IsWindowVisible(hwnd)
                    or win32gui.IsIconic(hwnd)):
                return
            try:
                if physical_window_rect(hwnd)!=rect:
                    # The replacement is already visible. No hiding, focus
                    # changes, or z-order changes are needed to correct bounds.
                    place_physical_window(hwnd,rect,0,win32con.SWP_NOZORDER |
                                          win32con.SWP_NOACTIVATE)
                if last:
                    print("Replacement player bounds:",physical_window_rect(hwnd),flush=True)
            except Exception as exc:
                print("Replacement bounds check:",type(exc).__name__,str(exc),flush=True)
        for delay in (50,200,500,1000,1800):
            self.root.after(delay,lambda final=delay==1800: verify(final))

    def find_pending_candidate(self):
        pending=self.pending
        if not pending or pending["candidate"]:
            return
        candidates=[]
        for hwnd in brave_windows(visible_only=True) - pending["before"]:
            try:
                title=win32gui.GetWindowText(hwnd)
                if pending["mode"]=="mini":
                    matched=pending["marker"] in title
                else:
                    matched="youtube" in title.lower()
                if matched:
                    candidates.append(hwnd)
            except Exception:
                pass
        if len(candidates)!=1:
            return
        hwnd=candidates[0]
        identity=window_identity(hwnd)
        if not identity:
            return
        pending["candidate"]=hwnd
        pending["candidate_identity"]=identity
        self.track_player_window(hwnd,identity)
        try:
            if pending["rect"]:
                x,y,r,b=pending["rect"]
                old=self.player_hwnd if self.valid_player() else None
                if win32gui.IsIconic(hwnd) or is_window_maximized(hwnd):
                    win32gui.ShowWindow(hwnd,win32con.SW_RESTORE)
                # Keep the replacement visible but directly behind the old
                # player while loading; never hide it as part of staging.
                place_physical_window(hwnd,pending["rect"],old or win32con.HWND_NOTOPMOST,
                                      win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW)
                print("Initial replacement bounds:",physical_window_rect(hwnd),flush=True)
            else:
                position_player(hwnd)
            remove_taskbar_button(hwnd)
        except Exception as exc:
            print("Player placement:",type(exc).__name__,str(exc),flush=True)

    def fallback_blocked_candidate(self, pending, code):
        """Use the normal watch page when the uploader disallows iframe playback."""
        candidate=pending["candidate"]
        if candidate and not close_window(candidate,pending["candidate_identity"]):
            self.pending_failed("Could not close the blocked embedded player.")
            return
        if candidate:
            self.managed_windows.pop(candidate,None)
        self.embed_host.discard(pending["token"])
        self.pending=None
        self.remove_transition_cover()
        print(f"Embedding disallowed (YouTube error {code}); using normal YouTube playback.",flush=True)
        capture=pending.get("capture") or {}
        old=self.valid_player()
        if old and self.player_mode=="normal" and capture and not capture.get("manual"):
            # This was a switch of the currently playing normal-page video.
            # It is already playing via the permitted route; do not restart it.
            self.embedding_fallback=True
            self.mini_fullscreen=True
            save_layout_preference(True)
            self.icon.update_menu()
            self.status.set("")
            if pending["visible"]:
                self.reveal_player(self.player_hwnd,self.player_identity)
            return
        if self.launch_video(pending["url"],"normal",switching=old,embedding_fallback=True,
                             navigation_target=pending.get("navigation_target")):
            self.pending["visible"]=pending["visible"]
            self.pending["navigation_history"]=pending["navigation_history"]

    def check_pending(self):
        pending=self.pending
        if not pending:
            return
        if pending["candidate"]:
            if window_identity(pending["candidate"]) != pending["candidate_identity"]:
                self.pending_failed("The new player window closed before loading.")
                return
        else:
            self.find_pending_candidate()

        hwnd = pending["candidate"]
        if hwnd and self.exit_requested:
            self.exit()
            return
        if hwnd and pending["mode"] == "mini":
            state = self.embed_host.state(pending["token"])
            if state and state["error"]:
                code = state["error"]
                if code in (101,150):
                    self.fallback_blocked_candidate(pending,code)
                else:
                    self.pending_failed(f"YouTube embed error {code}. Select normal mode if needed.")
                return
            if not state or not state["ready"]:
                if time.monotonic() >= pending["deadline"]:
                    self.pending_failed("The embedded player did not become ready. Please use normal mode.")
                return
            capture=pending.get("capture") or {}
            if capture.get("probe_live"):
                if state.get("live"):
                    capture["live"]=True
                    capture["probe_live"]=False
                    print("Live stream confirmed by embedded player; no timestamp needed.",flush=True)
                else:
                    ready_at=pending.setdefault("probe_ready_at",time.monotonic())
                    if not state.get("live_known") and time.monotonic()-ready_at<3.5:
                        return
                    # The candidate has not confirmed a live stream. Do not
                    # attach it or start a recording from the beginning.
                    # Close it silently, then try the scoped current-time copy
                    # against the original window, which is still playing.
                    if close_window(hwnd,pending["candidate_identity"]):
                        self.managed_windows.pop(hwnd,None)
                    else:
                        self.pending_failed("Could not close the temporary player. The original video remains open.")
                        return
                    self.embed_host.discard(pending["token"])
                    self.pending=None
                    self.remove_transition_cover()
                    if capture.get("manual"):
                        if self.valid_player():
                            self.manual_timestamp_target=(self.player_hwnd,self.player_identity,capture.get("playing"))
                        self.status.set("For a recorded video, paste its video link at the current time.")
                        self.show_launcher()
                    elif self.valid_player():
                        self.capture_for_mini_mode(masked=True,verified_url=pending["url"],
                            verified_title=win32gui.GetWindowText(self.player_hwnd))
                    return
        if not hwnd:
            if time.monotonic() >= pending["deadline"]:
                self.pending_failed("Could not identify the new player window safely. Close any untracked test window and retry.")
            return

        # Keep the old video until the new window has been identified (and the
        # embed API has reported ready). Then close the old window before
        # requesting playback from the embedded player.
        old = self.player_hwnd if self.valid_player() else None
        old_token = self.embed_token
        if old and old != hwnd:
            old_identity = self.managed_windows.get(old)
            if close_window(old,old_identity):
                self.managed_windows.pop(old,None)
            else:
                self.pending_failed("The previous player could not be closed. The layout was not switched.")
                return
        if old_token and self.embed_host:
            self.embed_host.discard(old_token)
        self.player_hwnd = hwnd
        self.player_identity = pending["candidate_identity"]
        self.player_snapshot = None
        self.recovery = None
        self.recovery_allowed = True
        self.player_url = pending["url"]
        self.player_mode = pending["mode"]
        navigation = pending["navigation_history"]
        navigation.attach(history_key(self.player_url), (hwnd, self.player_identity),
                          self.player_url, pending.get("navigation_target"))
        self.navigation_strip.navigation_history = navigation
        self.embed_token = pending["token"]
        self.embed_failure_handled = None
        self.stop_autoplay_helper()
        self.embed_autoplay_tried = None
        self.embed_autoplay_attempts = 0
        self.embed_autoplay_last = 0.0
        self.original_title = None
        self.embedding_fallback=bool(pending.get("embedding_fallback",False))
        self.mini_fullscreen = self.player_mode == "mini" or self.embedding_fallback
        save_layout_preference(self.mini_fullscreen)
        self.pending = None
        if self.embed_token:
            capture = pending.get("capture")
            resume = None
            if capture and capture.get("seconds") is not None:
                resume = capture["seconds"]
                # Resume the timestamp actually observed rather than guessing
                # how far the old player advanced during the transition.
            self.embed_attached_at = time.monotonic()
            self.embed_host.attach(self.embed_token, resume)
        if pending["visible"]:
            # Close the old window and remove Tk surfaces FIRST. Then show,
            # position and raise the new one regardless of selected mode.
            self.reveal_player(hwnd,self.player_identity,pending["rect"])
            if pending.get("navigation_target") is not None:
                self.navigation_strip.sync()
            if pending["rect"]:
                self.verify_replacement_geometry(hwnd,self.player_identity,pending["rect"])
        else:
            self.remove_transition_cover()
            self.root.withdraw()
            win32gui.ShowWindow(hwnd,win32con.SW_HIDE)
        self.switch_bounds=None
        self.icon.update_menu()
        self.remember_player()
        print("Player window AppUserModelID:",window_app_id(hwnd) or "(not available)",flush=True)
        self.status.set("")

    def remove_transition_cover(self):
        win=self.transition_cover
        self.transition_cover=None
        self.transition_cover_image=None
        if win is not None:
            try: win.destroy()
            except tk.TclError: pass

    def show_transition_cover(self,hwnd,identity):
        self.remove_transition_cover()
        if window_identity(hwnd)!=identity or not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            return None
        try:
            # This follows an explicit tray action; do not bring any unrelated
            # browser window forward or move the physical pointer.
            if win32gui.GetForegroundWindow()!=hwnd:
                try: win32gui.SetForegroundWindow(hwnd)
                except Exception: pass
            # Capture the actual composited client, not an inactive/grey
            # PrintWindow result. Leave the live native title bar uncovered.
            l,t,r,b=win32gui.GetClientRect(hwnd)
            x1,y1=win32gui.ClientToScreen(hwnd,(l,t))
            x2,y2=win32gui.ClientToScreen(hwnd,(r,b))
            width,height=x2-x1,y2-y1
            if width<100 or height<100:
                return None
            # Capture only this app window, with no file or network output.
            # The fallback screen capture is permitted only when all sampled
            # points belong to the player (no other application's content).
            try:
                ctypes.windll.dwmapi.DwmFlush()
            except Exception:
                pass
            if all(point_window(hwnd,(x1+int(width*a),y1+int(height*b)))
                   for a in (.03,.25,.5,.75,.97) for b in (.03,.25,.5,.75,.97)):
                frame=ImageGrab.grab(bbox=(x1,y1,x2,y2),all_screens=True)
            else:
                frame=ImageGrab.grab(window=hwnd)
                ox,oy,orr,ob=win32gui.GetWindowRect(hwnd)
                if frame.size==(orr-ox,ob-oy):
                    frame=frame.crop((x1-ox,y1-oy,x2-ox,y2-oy))
                elif frame.size!=(width,height):
                    frame=frame.resize((width,height),Image.Resampling.LANCZOS)
            win=self.transition_cover=tk.Toplevel(self.root)
            win.withdraw()
            win.overrideredirect(True)
            win.attributes("-alpha",0.0)
            win.attributes("-topmost",True)
            win.geometry(f"{width}x{height}")
            self.transition_cover_image=ImageTk.PhotoImage(frame,master=win)
            tk.Label(win,image=self.transition_cover_image,bd=0,highlightthickness=0).pack(fill="both",expand=True)
            win.update_idletasks()
            cover=tk_window_handle(win)
            style=win32gui.GetWindowLong(cover,win32con.GWL_EXSTYLE)
            win32gui.SetWindowLong(cover,win32con.GWL_EXSTYLE,
                style|win32con.WS_EX_NOACTIVATE|win32con.WS_EX_TOOLWINDOW|
                win32con.WS_EX_TRANSPARENT|win32con.WS_EX_LAYERED)
            win.deiconify()
            win.update_idletasks()
            win32gui.SetWindowPos(cover,win32con.HWND_TOPMOST,x1,y1,width,height,
                win32con.SWP_NOACTIVATE|win32con.SWP_SHOWWINDOW)
            win.attributes("-alpha",1.0)
            win.update_idletasks()
            # Tk may adjust extended styles on mapping; reassert click-through.
            style=win32gui.GetWindowLong(cover,win32con.GWL_EXSTYLE)
            win32gui.SetWindowLong(cover,win32con.GWL_EXSTYLE,
                style|win32con.WS_EX_NOACTIVATE|win32con.WS_EX_TOOLWINDOW|
                win32con.WS_EX_TRANSPARENT|win32con.WS_EX_LAYERED)
            user32=ctypes.WinDLL("user32",use_last_error=True)
            user32.SetLayeredWindowAttributes.argtypes=(wintypes.HWND,wintypes.DWORD,wintypes.BYTE,wintypes.DWORD)
            user32.SetLayeredWindowAttributes.restype=wintypes.BOOL
            user32.SetLayeredWindowAttributes(cover,0,255,2)
            return cover
        except Exception as exc:
            self.remove_transition_cover()
            print("Could not create transition cover:",type(exc).__name__,flush=True)
            return None

    def stop_capture_helper(self):
        process=self.capture_process
        directory=self.capture_dir
        self.capture_process=None
        self.capture_dir=None
        self.capture_pending=False
        if process is not None:
            try:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=2)
            except Exception:
                pass
        if directory:
            shutil.rmtree(directory,ignore_errors=True)

    def capture_for_mini_mode(self,masked=False,verified_url=None,verified_title=None):
        if self.capture_pending:
            return
        hwnd,identity=self.player_hwnd,self.player_identity
        self.stop_history_probe()
        self.capture_pending=True
        self.manual_timestamp_target=None
        self.root.withdraw()
        deadline=time.monotonic()+(18.0 if masked else 22.0)
        cover=None
        if masked:
            # The metadata probe may have briefly taken foreground. Restore
            # the original app, then try (but do not require) concealment.
            self.reveal_player(hwnd,identity)
            cover=self.show_transition_cover(hwnd,identity)
            if not cover:
                print("Transition cover unavailable; using direct current-time capture.",flush=True)
        try:
            self.capture_dir=tempfile.mkdtemp(prefix="YouTubeMiniPlayer-")
            output=Path(self.capture_dir)/"capture.json"
            command=[sys.executable]
            if not getattr(sys,"frozen",False):
                command.append(str(Path(__file__).resolve()))
            if masked:
                command.extend(["--masked-copy-worker",str(hwnd),str(identity[0]),str(identity[1]),
                                str(os.getpid()),str(output),str(cover or 0)])
            else:
                command.extend(["--capture-worker",str(hwnd),str(identity[0]),str(identity[1]),
                                str(os.getpid()),str(output),self.player_url or "",
                                self.original_title or ""])
            self.capture_process=subprocess.Popen(command,shell=False,
                stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
            process=self.capture_process
        except Exception as exc:
            self.stop_capture_helper()
            self.remove_transition_cover()
            self.manual_timestamp_target=(hwnd,identity,None)
            self.status.set("Could not start the capture helper. Original video remains playing.")
            self.reveal_player(hwnd,identity)
            print("Could not start capture helper:",type(exc).__name__,flush=True)
            return

        def finish():
            if self.capture_process is not process:
                return
            if self.exiting or self.exit_requested or self.player_hwnd!=hwnd or window_identity(hwnd)!=identity:
                self.stop_capture_helper()
                self.remove_transition_cover()
                return
            code=process.poll()
            if code is None and time.monotonic()<deadline:
                self.root.after(100,finish)
                return
            capture={"url":None,"seconds":None,"playing":None,
                     "captured":time.monotonic(),"error":"capture helper timed out" if code is None else f"capture helper exited ({code})"}
            try:
                data=json.loads(output.read_text(encoding="utf-8"))
                if isinstance(data,dict):
                    capture.update(data)
            except (OSError,ValueError):
                pass
            if code not in (None,0):
                print("Capture helper exit code:",code,flush=True)
            self.stop_capture_helper()
            if self.player_hwnd!=hwnd or window_identity(hwnd)!=identity or self.pending:
                return
            url = capture.get("url")
            if not url and verified_url and win32gui.GetWindowText(hwnd)==verified_title:
                url=verified_url
            if not url and self.original_title:
                try:
                    # Initial title sometimes includes a trailing Brave suffix.
                    def title_key(title):
                        return title.strip().lower().removesuffix(" - brave").strip()
                    current = title_key(win32gui.GetWindowText(hwnd))
                    initial = title_key(self.original_title)
                    if current == initial and current.endswith(" - youtube"):
                        url = self.player_url
                except Exception:
                    pass
            if url:
                caption = win32gui.GetWindowText(hwnd).strip()
                self.observe_history_video(url, caption=caption)
            print("Current player:", "URL detected" if url else "URL unavailable",
                  "position:",capture.get("seconds"),"playing:",capture.get("playing"),
                  capture.get("time_source",""),capture.get("error",""),
                  capture.get("fallback_error",""),flush=True)
            if url and capture.get("live"):
                live_url=url_with_time(url,0)
                capture["seconds"]=None
                print("Live stream detected; switching at the live edge.",flush=True)
                if not self.launch_video(live_url,"mini",switching=True,capture=capture):
                    self.remove_transition_cover()
                return
            if not url or capture.get("seconds") is None:
                if not masked:
                    if url:
                        # A live video may have no accessible time or live
                        # badge. Ask the hidden embed for live metadata before
                        # ever opening YouTube's current-time context menu.
                        self.launch_video(url_with_time(url,0),"mini",switching=True,
                                          capture={"probe_live":True,"seconds":None,
                                                   "playing":capture.get("playing")})
                    else:
                        self.capture_for_mini_mode(masked=True,verified_url=url,
                                                   verified_title=win32gui.GetWindowText(hwnd))
                    return
                self.remove_transition_cover()
                # A recorded video must not restart from zero merely because
                # the browser withheld its timestamp. Leave playback intact,
                # without either a confirmation dialog or a launcher popup.
                self.manual_timestamp_target=(hwnd,identity,capture.get("playing"))
                self.status.set("Could not read the current video time. Original video remains playing.")
                self.reveal_player(hwnd,identity)
                print("Mode switch cancelled: no verified playback time or live status. "
                      "The current video remains playing.",flush=True)
                return
            url = url_with_time(url,capture["seconds"])
            if not self.launch_video(url,"mini",switching=True,capture=capture):
                self.remove_transition_cover()
            elif masked:
                # The copy/menu operation has completed. Restore the live
                # picture briefly after YouTube's copy confirmation fades.
                self.prefer_masked_capture=True
                expected_cover=self.transition_cover
                self.root.after(650,lambda: self.remove_transition_cover()
                                if self.transition_cover is expected_cover else None)

        self.root.after(100,finish)

    def toggle_fullscreen(self):
        if self.pending or self.capture_pending or self.exiting or self.exit_requested:
            return
        if not self.valid_player() and not self.try_recover_player():
            self.embedding_fallback=False
            self.mini_fullscreen = not self.mini_fullscreen
            save_layout_preference(self.mini_fullscreen)
            self.icon.update_menu()
            self.status.set("")
            self.show_launcher()
            return

        if self.embedding_fallback:
            # The checkbox is the preferred layout during a normal-page
            # fallback. Unchecking explicitly chooses normal playback.
            self.embedding_fallback=False
            self.mini_fullscreen=False
            save_layout_preference(False)
            self.icon.update_menu()
            return
        self.reset_link_drag()
        self.placement_serial+=1
        self.switch_bounds=None
        if not win32gui.IsIconic(self.player_hwnd):
            try:
                rect=physical_window_rect(self.player_hwnd)
                if rect[2]>rect[0] and rect[3]>rect[1]:
                    self.switch_bounds=(self.player_hwnd,self.player_identity,rect)
            except Exception as exc:
                print("Mode switch bounds:",type(exc).__name__,str(exc),flush=True)
        self.reveal_player(self.player_hwnd,self.player_identity)
        if self.player_mode == "normal":
            self.capture_for_mini_mode(masked=False)
            return
        url = self.player_url
        if self.embed_token and self.embed_host:
            state = self.embed_host.state(self.embed_token)
            if state:
                url = url_with_time(state.get("video_url") or url,0 if state.get("live") else state.get("seconds",0))
        if not url:
            self.show_launcher()
            self.status.set("Drop a YouTube video link to change the layout.")
            return
        self.launch_video(url,"normal",switching=True)

    def stop_autoplay_helper(self):
        process=self.autoplay_process
        self.autoplay_process=None
        if process is not None:
            try:
                if process.poll() is None:
                    process.terminate()
            except Exception:
                pass

    def try_embed_autoplay(self):
        now=time.monotonic()
        if self.autoplay_process is not None:
            if self.autoplay_process.poll() is not None:
                self.autoplay_process=None
            elif now>=self.autoplay_deadline:
                self.stop_autoplay_helper()
            else:
                return
        if self.pending or self.exiting or self.exit_requested or self.player_mode!="mini" or not self.embed_token or not self.embed_host:
            return
        if self.embed_autoplay_tried==self.embed_token or not self.valid_player():
            return
        if now-self.embed_attached_at<0.15:
            return
        state=self.embed_host.state(self.embed_token)
        if not state or not state["want_play"] or state["error"] or not state["ready"]:
            return
        if state["playback_state"]==1 or state["ever_played"]:
            # Once playback has ever begun, never automatically toggle it again.
            self.embed_autoplay_tried=self.embed_token
            return
        if state["playback_state"] not in (-1,2,5) or not state["start_sent"] or now-state["reported_at"]>1.0:
            return
        if not state["blocked"] and now-self.embed_attached_at<0.9:
            return
        if self.embed_autoplay_attempts>=2 or now-self.embed_attached_at>18:
            self.embed_autoplay_tried=self.embed_token
            return
        if now-self.embed_autoplay_last<1.5:
            return
        hwnd,identity=self.player_hwnd,self.player_identity
        if not win32gui.IsWindowVisible(hwnd):
            return
        self.embed_autoplay_attempts+=1
        self.embed_autoplay_last=now
        command=[sys.executable]
        if not getattr(sys,"frozen",False):
            command.append(str(Path(__file__).resolve()))
        command.extend(["--autoplay-worker",str(hwnd),str(identity[0]),str(identity[1]),
                        str(os.getpid()),str(self.embed_autoplay_attempts)])
        try:
            self.autoplay_process=subprocess.Popen(command,shell=False,stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
            self.autoplay_deadline=now+5.0
        except OSError as exc:
            print("Autoplay helper could not start:",type(exc).__name__,flush=True)

    def check_embed_error(self):
        if self.pending or self.player_mode != "mini" or not self.embed_token or not self.embed_host:
            return
        state = self.embed_host.state(self.embed_token)
        if not state or not state["error"] or not self.valid_player():
            return
        if self.embed_failure_handled == self.embed_token:
            return
        self.embed_failure_handled = self.embed_token
        error = state["error"]
        if error in (101,150):
            # Also covers a new link dropped into an already initialized
            # mini full screen window (the session is reused in that case).
            url=state.get("video_url") or state.get("url") or self.player_url
            if url:
                print(f"Embedding disallowed (YouTube error {error}); using normal YouTube playback.",flush=True)
                self.launch_video(url,"normal",switching=True,embedding_fallback=True)
                return
        print(f"YouTube embed error {error}; keeping mini full screen mode. "
              "Select normal mode manually if needed.",flush=True)

    def refresh_tray_visibility(self):
        # Run on the Tk thread; the native tray menu reads the cached bool
        # rather than calling Tk from pystray's worker thread.
        hwnd=self.player_hwnd
        try:
            if hwnd and win32gui.IsWindow(hwnd):
                shown=bool(win32gui.IsWindowVisible(hwnd) and not win32gui.IsIconic(hwnd))
            else:
                shown=self.root.state() not in ("withdrawn","iconic")
        except Exception:
            return
        if shown!=self.tray_player_shown:
            self.tray_player_shown=shown
            self.icon.update_menu()

    def toggle(self):
        # valid_player() may discover a just-closed player and show the
        # launcher itself. Remember the original state so this click cannot
        # accidentally hide the launcher it was meant to show.
        launcher_was_hidden=self.root.state() in ("withdrawn","iconic")
        self.placement_serial+=1
        self.switch_bounds=None
        self.reset_link_drag()
        if self.transition_cover is not None:
            self.remove_transition_cover()
        if self.valid_player() or self.try_recover_player():
            hwnd = self.player_hwnd
            visible=bool(win32gui.IsWindowVisible(hwnd) and not win32gui.IsIconic(hwnd))
            if visible:
                if self.capture_pending:
                    self.stop_capture_helper()
                win32gui.ShowWindow(hwnd,win32con.SW_HIDE)
            else:
                self.reveal_player(hwnd,self.player_identity)
            if self.pending:
                self.pending["visible"]=not visible
                candidate=self.pending.get("candidate")
                if candidate and window_identity(candidate)==self.pending.get("candidate_identity"):
                    win32gui.ShowWindow(candidate,win32con.SW_HIDE if visible else win32con.SW_SHOWNOACTIVATE)
            self.remember_player()
        elif launcher_was_hidden:
            if self.root.state() in ("withdrawn","iconic"):
                self.show_launcher()
        else:
            self.root.withdraw()
        self.refresh_tray_visibility()
        # Persist explicit tray actions only. Transition covers, player
        # replacement and shutdown can temporarily hide windows.
        save_player_visibility(self.tray_player_shown)

    def close_video(self, show_launcher_after=True):
        self.placement_serial+=1
        self.switch_bounds=None
        self.reset_link_drag()
        self.remove_transition_cover()
        self.manual_timestamp_target = None
        self.navigation_strip.destroy()
        self.stop_capture_helper()
        self.stop_autoplay_helper()
        self.reset_history_probe()
        self.valid_player()
        self.try_recover_player()
        hwnd=self.player_hwnd
        was_visible=bool(hwnd and win32gui.IsWindowVisible(hwnd) and not win32gui.IsIconic(hwnd))
        self.recovery_allowed = False
        self.recovery = None
        self.player_snapshot = None
        # Keep every known app window until it has actually closed.
        # A failed replacement must not leave an untracked player running.
        failed = []
        for hwnd, identity in list(self.managed_windows.items()):
            if close_window(hwnd, identity):
                self.managed_windows.pop(hwnd, None)
            else:
                failed.append(hwnd)
        self.valid_player()
        if failed:
            self.recovery_allowed = True
            self.status.set("Brave has not closed the player window.")
            self.show_launcher()
            messagebox.showwarning(
                APP_NAME,
                "Brave did not close the player window. Please close it using "
                "its title-bar X, or dismiss any confirmation dialog, then try again. "
                "Your regular Brave browser windows have not been terminated.",
                parent=self.root
            )
            return False
        self.player_hwnd = self.player_identity = None
        self.sync_cleanup_worker()
        if self.embed_host:
            self.embed_host.discard(self.embed_token)
        self.embed_token = None
        self.embed_failure_handled = None
        self.player_url = None
        self.original_title = None
        self.player_mode = "normal"
        self.embedding_fallback=False
        self.last_player_visible = False
        self.status.set("")
        if show_launcher_after and was_visible:
            self.show_launcher()
        return True

    def stop_tray(self):
        if self.tray_stopping:
            return
        self.tray_stopping = True

        def stop():
            try:
                self.icon.stop()
            except Exception:
                pass

        # A blocked pystray stop/join must not keep Python alive. Both this
        # worker and the tray message loop are daemon threads; the Brave
        # window has already been closed/verified before reaching here.
        stop_thread = threading.Thread(target=stop, name="StopMiniPlayerTray", daemon=True)
        stop_thread.start()
        stop_thread.join(timeout=2.0)
        self.tray_thread.join(timeout=2.0)

    def exit(self):
        if self.pending:
            if not self.pending.get("candidate"):
                # Wait to identify the new window rather than closing a
                # regular browser window by mistake.
                self.exit_requested = True
                self.status.set("Waiting for Brave to open before closing the player...")
                return
            if self.embed_host:
                self.embed_host.discard(self.pending.get("token"))
            self.pending = None
        self.exit_requested = False
        if not self.close_video(show_launcher_after=False):
            return
        self.exiting = True
        self.stop_embed_host()
        self.stop_tray()
        self.root.quit()
        self.root.destroy()

    def stop_embed_host(self):
        if self.embed_host:
            try:
                self.embed_host.stop()
            except Exception:
                pass
            self.embed_host = None

    def request_console_exit(self, signum, frame):
        # A Python signal can arrive while Tk or the Win32 tray is busy.
        # Do not call Tk, close windows, or join threads from the handler.
        self.console_exit_requested = True

    def tick(self):
        if self.exiting:
            return
        if self.console_exit_requested:
            self.console_exit_requested = False
            # Exactly the same verified shutdown path as the tray Exit item.
            self.exit()
            if self.exiting:
                return
        while True:
            try:
                action = self.actions.get_nowait()
            except queue.Empty:
                break
            if isinstance(action, tuple):
                kind, url = action
                if kind == "history_play":
                    self.replay_history(url)
                elif kind == "history_remove":
                    self.remove_history(url)
                elif kind == "history_pin":
                    self.pin_history(*url)
                elif kind == "history_move":
                    self.move_history(*url)
                elif kind == "navigation_play":
                    self.replay_navigation(*url)
                continue
            if action == "history_clear":
                self.clear_history()
                continue
            if action == "exit":
                self.exit()
                if self.exiting:
                    return
            if action == "toggle":
                self.toggle()
            elif action == "close":
                # Defensive against a menu click queued just before the
                # player was closed via its native X button.
                if self.valid_player() or self.try_recover_player():
                    self.close_video()
            elif action == "fullscreen":
                try:
                    self.toggle_fullscreen()
                except Exception as exc:
                    self.stop_capture_helper()
                    self.remove_transition_cover()
                    self.status.set("Could not switch mode. The current video remains open.")
                    if self.valid_player():
                        self.reveal_player(self.player_hwnd,self.player_identity)
                    else:
                        self.show_launcher()
                    print("Mode switch failed:",type(exc).__name__,str(exc),flush=True)
            elif action == "about":
                self.open_about()
        self.check_pending()
        self.check_embed_error()
        self.try_embed_autoplay()
        now = time.monotonic()
        if now - self.last_appearance_check >= 0.75:
            self.last_appearance_check = now
            self.refresh_drop_appearance()
            self.refresh_about_appearance()
            self.clamp_launcher()
            self.remove_launcher_taskbar()
            if self.valid_player():
                self.remember_player()
                if win32gui.IsWindowVisible(self.player_hwnd):
                    remove_taskbar_button(self.player_hwnd)
            else:
                self.try_recover_player()
        if self.exit_requested and not self.pending:
            self.exit()
            if self.exiting:
                return
        # Remove only entries verified to be no longer our windows.
        for hwnd, identity in list(self.managed_windows.items()):
            if window_identity(hwnd) != identity:
                self.managed_windows.pop(hwnd, None)
        self.sync_cleanup_worker()
        self.refresh_tray_visibility()
        self.root.after(150, self.tick)

    def console_close_event(self,event):
        if event not in (2,5,6):
            return False  # Ctrl+C and Ctrl+Break use the existing signal path.
        self.console_exit_requested=True
        records=list(self.managed_windows.items())
        def send_close():
            for hwnd,identity in records:
                if window_identity(hwnd)==identity:
                    try:
                        win32gui.PostMessage(hwnd,win32con.WM_CLOSE,0,0)
                    except Exception:
                        pass
        try:
            send_close()
            until=time.monotonic()+1.4
            while time.monotonic()<until:
                if all(window_identity(h)!=ident for h,ident in records):
                    return True
                time.sleep(.05)
            send_close()
        except Exception:
            pass
        # Detached helper independently verifies and closes surviving windows.
        return True

    def run(self):
        # Keep SIGINT (Ctrl+C) from throwing KeyboardInterrupt out of Tk.
        # SIGBREAK handles Ctrl+Break too, where Python exposes it on Windows.
        previous_handlers = {}
        console_handler_registered=False
        console_handler=self.console_close_event
        try:
            win32api.SetConsoleCtrlHandler(console_handler,True)
            console_handler_registered=True
        except Exception:
            pass
        for sig in (signal.SIGINT, getattr(signal, "SIGBREAK", None)):
            if sig is not None:
                previous_handlers[sig] = signal.signal(sig, self.request_console_exit)
        try:
            self.root.mainloop()
        finally:
            # Defensive cleanup if mainloop ends unexpectedly rather than
            # via exit(). Do not terminate any shared Brave process.
            if not self.exiting:
                self.exiting = True
                self.navigation_strip.destroy()
                self.stop_capture_helper()
                self.stop_autoplay_helper()
                self.reset_history_probe()
                self.remove_transition_cover()
                for hwnd, identity in list(self.managed_windows.items()):
                    try:
                        if close_window(hwnd, identity):
                            self.managed_windows.pop(hwnd, None)
                    except Exception:
                        pass
                self.sync_cleanup_worker()
                self.stop_embed_host()
                try:
                    self.stop_tray()
                except Exception:
                    pass
                try:
                    self.root.quit()
                    self.root.destroy()
                except Exception:
                    pass
                if self.managed_windows:
                    print("Warning: Brave still has a player window open. Close it manually.", file=sys.stderr)
            if console_handler_registered:
                try: win32api.SetConsoleCtrlHandler(console_handler,False)
                except Exception: pass
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)


if __name__ == "__main__":
    enable_dpi_awareness()
    if len(sys.argv)==7 and sys.argv[1]=="--history-probe-worker":
        history_probe_worker_main(sys.argv[2:])
        raise SystemExit(0)
    if len(sys.argv)==9 and sys.argv[1]=="--capture-worker":
        capture_worker_main(sys.argv[2:])
        raise SystemExit(0)
    if len(sys.argv)==8 and sys.argv[1]=="--masked-copy-worker":
        masked_copy_worker_main(sys.argv[2:])
        raise SystemExit(0)
    if len(sys.argv)==7 and sys.argv[1]=="--autoplay-worker":
        autoplay_worker_main(sys.argv[2:])
        raise SystemExit(0)
    if len(sys.argv)==5 and sys.argv[1]=="--cleanup-worker":
        cleanup_worker_main(sys.argv[2:])
        raise SystemExit(0)
    instance = acquire_single_instance()
    if instance is None:
        ctypes.windll.user32.MessageBoxW(
            None, "YouTube Mini Player is already running. Use its tray icon.",
            APP_NAME, 0x00000040 | 0x00040000
        )
    else:
        kernel, mutex_handle = instance
        try:
            MiniPlayer().run()
        finally:
            kernel.CloseHandle(mutex_handle)
