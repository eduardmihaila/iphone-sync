"""Small helpers shared by the engine, the CLI and the GUI."""

from __future__ import annotations

import os
import sys
from pathlib import Path

PHOTO_EXT = {".jpg", ".jpeg", ".heic", ".heif", ".png", ".gif", ".dng", ".tif", ".tiff", ".webp", ".bmp"}
VIDEO_EXT = {".mov", ".mp4", ".m4v", ".hevc", ".avi", ".3gp"}


def fmt_size(b: float) -> str:
    for unit, div in (("TB", 1024**4), ("GB", 1024**3), ("MB", 1024**2), ("KB", 1024)):
        if b >= div:
            return f"{b / div:.2f} {unit}" if unit in ("TB", "GB") else f"{b / div:.1f} {unit}"
    return f"{int(b)} B"


def fmt_duration(sec: float) -> str:
    sec = int(max(0, sec))
    return f"{sec // 3600:02d}:{(sec % 3600) // 60:02d}:{sec % 60:02d}"


def file_kind(name: str) -> str:
    ext = os.path.splitext(name)[1].lower()
    if ext in PHOTO_EXT:
        return "photo"
    if ext in VIDEO_EXT:
        return "video"
    return "other"


def default_destination() -> Path:
    """<user Pictures folder>/iPhone Import - works for every user, not just the author."""
    pictures = Path.home() / "Pictures"
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            # FOLDERID_Pictures - respects a Pictures folder moved to another drive
            guid = ctypes.c_char_p(b"\x30\x81\xe2\x33\x1e\x4e\x76\x46\x83\x5a\x98\x39\x5c\x3b\xc3\xbb")
            buf = ctypes.c_wchar_p()
            if ctypes.windll.shell32.SHGetKnownFolderPath(guid, 0, None, ctypes.byref(buf)) == 0:
                pictures = Path(buf.value)
                ctypes.windll.ole32.CoTaskMemFree(buf)
        except Exception:
            pass
    return pictures / "iPhone Import"


def config_dir() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "iphone-sync"


def keep_awake(active: bool) -> None:
    """Prevent Windows from sleeping while a long import runs."""
    if os.name != "nt":
        return
    try:
        import ctypes

        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if active else 0))
    except Exception:
        pass


def set_console_title(text: str) -> None:
    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.kernel32.SetConsoleTitleW(text)
        except Exception:
            pass


def open_path(path: Path) -> None:
    """Open a file or folder with the OS default handler."""
    import subprocess

    if os.name == "nt":
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])
