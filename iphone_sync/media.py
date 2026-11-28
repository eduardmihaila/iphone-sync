"""Reading the real capture date from photos (EXIF) and videos (QuickTime mvhd atom)."""

from __future__ import annotations

import os
import struct
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from .utils import file_kind

try:
    from PIL import Image

    try:
        import pillow_heif

        pillow_heif.register_heif_opener()
        HEIF_OK = True
    except Exception:
        HEIF_OK = False
except ImportError:  # pragma: no cover
    Image = None
    HEIF_OK = False


def date_from_exif(path: Path) -> Optional[datetime]:
    if Image is None:
        return None
    try:
        with Image.open(path) as im:
            exif = im.getexif()
            values = []
            try:
                sub = exif.get_ifd(0x8769)  # Exif IFD
                values += [sub.get(36867), sub.get(36868)]  # DateTimeOriginal, DateTimeDigitized
            except Exception:
                pass
            values.append(exif.get(306))  # DateTime
            for v in values:
                if not v:
                    continue
                v = str(v).strip().replace("\x00", "")
                for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
                    try:
                        d = datetime.strptime(v[:19], fmt)
                        if d.year > 1990:
                            return d
                    except ValueError:
                        pass
    except Exception:
        pass
    return None


def date_from_video(path: Path) -> Optional[datetime]:
    """creation_time from moov/mvhd (QuickTime/MP4). Stored in UTC -> converted to local time."""
    try:
        with open(path, "rb") as f:
            file_size = os.fstat(f.fileno()).st_size

            def atoms(start, end):
                pos = start
                while pos + 8 <= end:
                    f.seek(pos)
                    hdr = f.read(8)
                    if len(hdr) < 8:
                        return
                    size, kind = struct.unpack(">I4s", hdr)
                    header_len = 8
                    if size == 1:
                        size = struct.unpack(">Q", f.read(8))[0]
                        header_len = 16
                    elif size == 0:
                        size = end - pos
                    if size < header_len:
                        return
                    yield kind, pos + header_len, pos + size
                    pos += size

            for kind, s, e in atoms(0, file_size):
                if kind != b"moov":
                    continue
                for k2, s2, _e2 in atoms(s, e):
                    if k2 != b"mvhd":
                        continue
                    f.seek(s2)
                    version = f.read(1)[0]
                    f.read(3)
                    ct = struct.unpack(">Q", f.read(8))[0] if version == 1 else struct.unpack(">I", f.read(4))[0]
                    if ct == 0:
                        return None
                    utc = datetime(1904, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=ct)
                    if utc.year < 1990:
                        return None
                    return utc.astimezone().replace(tzinfo=None)
    except Exception:
        pass
    return None


def capture_date(path: Path, fallback: Optional[datetime]) -> Optional[datetime]:
    kind = file_kind(path.name)
    d = None
    if kind == "video":
        d = date_from_video(path)
    elif kind == "photo":
        d = date_from_exif(path)
    return d or fallback
