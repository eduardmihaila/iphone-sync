"""A simulated iPhone. Used by the test-suite and by `--demo` (try the app / record a GIF without a phone).

It has a camera roll, a Photos library database (favourites, screenshots, albums, Recently Deleted),
thumbnails, Live Photos, an edited copy, a duplicate and a few iCloud-only originals.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import random
import sqlite3
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

from .device import DeviceInfo


@dataclass
class FakeFile:
    folder: str
    name: str
    size: int
    date: datetime
    seed: int  # content identity: same seed -> same bytes (a duplicate)

    def content(self, offset: int, n: int) -> bytes:
        block = hashlib.sha256(f"{self.seed}".encode()).digest() * 2048  # 64 KB pattern
        out = bytearray()
        pos = offset
        while len(out) < n:
            i = pos % len(block)
            take = min(n - len(out), len(block) - i)
            out += block[i:i + take]
            pos += take
        if offset == 0 and n >= 8:
            out[:8] = self.seed.to_bytes(8, "big")  # make every seed's content unique
        return bytes(out)

    def sha1(self) -> str:
        return hashlib.sha1(self.content(0, self.size)).hexdigest()


@dataclass
class FakePhone:
    files: list[FakeFile] = field(default_factory=list)
    icloud_only: list[FakeFile] = field(default_factory=list)
    speed: float = 0.0  # bytes/second per channel, 0 = instant
    disconnect_after: Optional[int] = None  # drop the connection once after this many bytes
    flaky: int = 0  # a worn cable: drop again this many more times, every ~100 KB
    broken: set[str] = field(default_factory=set)  # file names that always fail to read
    # Photos library (by file name)
    favorites: set[str] = field(default_factory=set)
    screenshots: set[str] = field(default_factory=set)
    trashed: set[str] = field(default_factory=set)
    hidden: set[str] = field(default_factory=set)
    albums: dict[str, set] = field(default_factory=dict)
    with_library: bool = True
    name: str = "Demo iPhone"
    model: str = "iPhone 15 Pro"
    ios: str = "18.1"
    udid: str = "DEMO-0001"
    sent: int = 0
    _db: Optional[bytes] = None

    def photos_db(self) -> bytes:
        if self._db is None:
            self._db = _build_db(self)
        return self._db


def demo_phone(count: int = 140, seed: int = 7, speed: float = 14e6) -> FakePhone:
    rnd = random.Random(seed)
    start = datetime(2025, 3, 1, 9, 0)
    files = []
    p = FakePhone(speed=speed)
    for i in range(count):
        n = 4100 + i
        folder = "100APPLE" if i < count // 2 else "101APPLE"
        when = start + timedelta(hours=i * 37 + rnd.randint(0, 30))
        r = rnd.random()
        if r < 0.12:
            name, size = f"IMG_{n}.MOV", rnd.randint(12, 45) * 1024**2
        elif r < 0.2:
            name, size = f"IMG_{n}.PNG", rnd.randint(300, 1500) * 1024
            p.screenshots.add(name)
        else:
            name, size = f"IMG_{n}.HEIC", rnd.randint(1500, 3800) * 1024
            if rnd.random() < 0.3:  # Live Photo: the short video next to the photo
                files.append(FakeFile(folder, f"IMG_{n}.MOV", rnd.randint(2, 4) * 1024**2, when, seed=50000 + i))
        files.append(FakeFile(folder, name, size, when, seed=1000 + i))
        if name.endswith(".HEIC") and rnd.random() < 0.22:
            p.favorites.add(name)
    heic = [f for f in files if f.name.endswith(".HEIC")]
    dup_a, dup_b = heic[3], heic[9]
    dup_b.seed, dup_b.size = dup_a.seed, dup_a.size  # the same photo saved twice -> one duplicate
    edit_of = heic[5]
    files.append(FakeFile(edit_of.folder, edit_of.name.replace("IMG_", "IMG_E"), edit_of.size // 2, edit_of.date,
                          seed=80000))
    p.trashed = {f.name for f in heic[-6:-2]}
    p.hidden = {f.name for f in heic[30:32]}
    p.albums = {"Trip to Lisbon": {f.name for f in heic[20:44]}, "Family": {f.name for f in heic[50:62]},
                "Receipts": set(list(p.screenshots)[:4])}
    p.files = files
    p.icloud_only = [FakeFile("101APPLE", f"IMG_{3900 + i}.HEIC", 0, start - timedelta(days=200 - i), seed=9000 + i)
                     for i in range(3)]
    return p


def _build_db(p: FakePhone) -> bytes:
    fd, path = tempfile.mkstemp(suffix=".sqlite")
    os.close(fd)
    try:
        db = sqlite3.connect(path)
        db.executescript("""
            CREATE TABLE ZASSET(Z_PK INTEGER PRIMARY KEY, ZDIRECTORY, ZFILENAME, ZFAVORITE, ZHIDDEN, ZTRASHEDSTATE,
                                ZKINDSUBTYPE, ZDATECREATED, ZDURATION, ZKIND);
            CREATE TABLE ZGENERICALBUM(Z_PK INTEGER PRIMARY KEY, ZKIND, ZTITLE, ZTRASHEDSTATE);
            CREATE TABLE Z_30ASSETS(Z_30ALBUMS, Z_3ASSETS);""")
        epoch = datetime(2001, 1, 1, tzinfo=timezone.utc)
        pk_by_name = {}
        live_videos = {f.name for f in p.files if f.name.endswith(".MOV")
                       and any(g.name == f.name.replace(".MOV", ".HEIC") and g.folder == f.folder for g in p.files)}
        for i, f in enumerate(p.files + p.icloud_only, 1):
            if f.name in live_videos or f.name.startswith("IMG_E"):
                continue  # not separate assets in the Photos library
            created = (f.date.astimezone(timezone.utc) - epoch).total_seconds()
            db.execute("INSERT INTO ZASSET VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (i, f"DCIM/{f.folder}", f.name, int(f.name in p.favorites), int(f.name in p.hidden),
                        int(f.name in p.trashed),
                        10 if f.name in p.screenshots else 0, created, 12.5 if f.name.endswith(".MOV") else 0,
                        1 if f.name.endswith(".MOV") else 0))
            pk_by_name[f.name] = i
        for k, (title, names) in enumerate(p.albums.items(), 1):
            db.execute("INSERT INTO ZGENERICALBUM VALUES(?,?,?,0)", (k, 2, title))
            for n in names:
                if n in pk_by_name:
                    db.execute("INSERT INTO Z_30ASSETS VALUES(?,?)", (k, pk_by_name[n]))
        db.commit()
        db.close()
        with open(path, "rb") as fh:
            return fh.read()
    finally:
        os.unlink(path)


_PALETTES = [((32, 78, 140), (240, 190, 120)), ((18, 90, 100), (210, 230, 220)), ((120, 40, 60), (250, 170, 90)),
             ((40, 70, 40), (190, 210, 140)), ((60, 60, 90), (220, 200, 230)), ((150, 110, 70), (245, 235, 210)),
             ((20, 30, 60), (90, 140, 200)), ((90, 30, 30), (240, 120, 70))]


def _thumb(seed: int, video: bool) -> bytes:
    """A soft photo-like gradient with a horizon - enough to make the gallery look real in a demo."""
    from PIL import Image, ImageDraw, ImageFilter

    rnd = random.Random(seed)
    top, bottom = _PALETTES[seed % len(_PALETTES)]
    w, h = 240, 240
    im = Image.new("RGB", (w, h))
    d = ImageDraw.Draw(im)
    for y in range(h):
        t = y / h
        d.line([(0, y), (w, y)], fill=tuple(int(top[c] + (bottom[c] - top[c]) * t) for c in range(3)))
    horizon = rnd.randint(110, 190)
    shade = tuple(max(0, int(c * 0.45)) for c in top)
    pts = [(0, horizon)] + [(x, horizon - rnd.randint(0, 50)) for x in range(0, w + 40, 40)] + [(w, h), (0, h)]
    d.polygon(pts, fill=shade)
    if rnd.random() < 0.6:
        r = rnd.randint(10, 22)
        cx, cy = rnd.randint(30, 210), rnd.randint(30, horizon - 30)
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(255, 236, 200))
    im = im.filter(ImageFilter.GaussianBlur(1.2))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=80)
    return buf.getvalue()


class FakeAfc:
    def __init__(self, phone: FakePhone):
        self.p = phone
        self._handles: dict[int, tuple[FakeFile, int]] = {}
        self._next = 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _all(self):
        return self.p.files + self.p.icloud_only

    async def listdir(self, path: str):
        if path == "/DCIM":
            return sorted({f.folder for f in self._all()}) + [".MISC", "ispRegDump.bin"]
        if path.startswith("/PhotoData/Thumbnails/V2/"):
            return ["5005.JPG"]
        folder = path.rsplit("/", 1)[-1]
        return [f.name for f in self._all() if f.folder == folder] + (["IMG_E4100.AAE"] if folder == "100APPLE" else [])

    async def isdir(self, path: str):
        return not path.endswith((".MISC", ".bin"))

    async def exists(self, path: str):
        if path == "/PhotoData/Photos.sqlite":
            return self.p.with_library
        return False

    def _find(self, path: str) -> FakeFile:
        parts = path.split("/")
        folder, name = parts[-2], parts[-1]
        for f in self._all():
            if f.folder == folder and f.name == name:
                return f
        raise FileNotFoundError(path)

    async def stat(self, path: str):
        if path.upper().endswith(".AAE"):
            return {"st_size": 900, "st_ifmt": "S_IFREG", "st_birthtime": datetime(2025, 3, 1)}
        if path == "/PhotoData/Photos.sqlite":
            db = self.p.photos_db()  # mtime follows the content, like a real database that changed
            return {"st_size": len(db), "st_ifmt": "S_IFREG",
                    "st_mtime": datetime(2025, 9, 1) + timedelta(seconds=int(hashlib.sha1(db).hexdigest()[:6], 16))}
        f = self._find(path)
        return {"st_size": f.size, "st_ifmt": "S_IFREG", "st_birthtime": f.date, "st_mtime": f.date}

    async def get_file_contents(self, path: str) -> bytes:
        if path == "/PhotoData/Photos.sqlite":
            return self.p.photos_db()
        if path.startswith("/PhotoData/Thumbnails/V2/"):
            item = path[len("/PhotoData/Thumbnails/V2"):].rsplit("/", 1)[0]
            f = self._find(item)
            return _thumb(f.seed, f.name.endswith(".MOV"))
        f = self._find(path)
        return f.content(0, f.size)

    async def get_file_hash(self, path: str) -> bytes:
        return bytes.fromhex(self._find(path).sha1())

    async def fopen(self, path: str, mode: str):
        f = self._find(path)
        h = self._next
        self._next += 1
        self._handles[h] = (f, 0)
        return h

    async def fread(self, handle: int, n: int) -> bytes:
        f, off = self._handles[handle]
        if f.name in self.p.broken:
            raise IOError_("read error")
        n = min(n, f.size - off)
        if self.p.speed:
            await asyncio.sleep(n / self.p.speed)
        if self.p.disconnect_after is not None and self.p.sent + n > self.p.disconnect_after:
            self.p.disconnect_after = None
            if self.p.flaky > 0:
                self.p.flaky -= 1
                self.p.disconnect_after = self.p.sent + 100_000
            raise ConnectionResetError("cable unplugged (simulated)")
        self.p.sent += n
        self._handles[handle] = (f, off + n)
        return f.content(off, n)

    async def fclose(self, handle: int):
        self._handles.pop(handle, None)


class IOError_(Exception):
    """A per-file failure (like AfcException) - not a disconnect."""


class _Session:
    def __init__(self, phone: FakePhone):
        self.phone = phone
        self.info = DeviceInfo(phone.name, phone.model, phone.ios, phone.udid)

    def afc(self):
        return FakeAfc(self.phone)

    async def close(self):
        pass


class DemoConnector:
    def __init__(self, phone: Optional[FakePhone] = None, connect_delay: float = 0.0):
        self.phone = phone or demo_phone()
        self.connect_delay = connect_delay
        self._first = True

    async def prepare(self, eng) -> None:
        eng.emit("system", ok=True, message="Apple device service is running. (demo)")

    async def connect(self, eng):
        if self.connect_delay and self._first:  # only the first connection is slow, like a real "Trust" prompt
            if self._first:
                eng.emit("device_wait", reason="trust", message="Tap 'Trust This Computer' on the iPhone and enter your passcode.")
            else:
                eng.emit("device_wait", reason="no-device", message="No iPhone found. Connect the cable and unlock the phone.")
            await eng.sleep(self.connect_delay)
        self._first = False
        return _Session(self.phone)

    async def probe(self):
        return DeviceInfo(self.phone.name, self.phone.model, self.phone.ios, self.phone.udid)

    async def list_devices(self):
        return [await self.probe()]

    async def thumb_session(self):
        return _Session(self.phone)

    @staticmethod
    def is_connection_error(e: BaseException) -> bool:
        return isinstance(e, (ConnectionError, EOFError))
