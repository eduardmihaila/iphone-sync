"""What the Photos app knows about each file: favourites, screenshots, albums, Recently Deleted.

The iPhone keeps its library database at /PhotoData/Photos.sqlite (readable over AFC). A copy is cached on the
PC and refreshed only when it changes. If anything about it fails, the app still works - just without albums.

Also groups files that belong together: a Live Photo (IMG_1234.HEIC + IMG_1234.MOV) and an edited copy
(IMG_E1234.HEIC) are one item for the user.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from .archive import PhoneFile

DB_FILES = ("Photos.sqlite", "Photos.sqlite-wal", "Photos.sqlite-shm")
CORE_DATA_EPOCH = datetime(2001, 1, 1, tzinfo=timezone.utc)


@dataclass
class AssetMeta:
    favorite: bool = False
    hidden: bool = False
    trashed: bool = False
    screenshot: bool = False
    date: Optional[datetime] = None
    duration: float = 0.0
    albums: list = field(default_factory=list)


@dataclass
class Library:
    assets: dict  # "/DCIM/108APPLE/IMG_1.HEIC" (upper-case) -> AssetMeta
    albums: list  # [(title, count)] largest first

    def meta(self, path: str) -> Optional[AssetMeta]:
        return self.assets.get(path.upper())


# ----------------------------------------------------------------------
async def load_library(afc, cache_dir: Path, log=lambda m: None,
                       progress=lambda done, total: None, check=lambda: None) -> Optional[Library]:
    """Copy (or reuse) Photos.sqlite and read it. Returns None when the database isn't available.

    Each of the three files is cached on its own: the small write-ahead log changes whenever the phone is used,
    the 100+ MB main file much more rarely - so usually only a few MB are copied."""
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        stamp = {}
        for name in DB_FILES:
            p = f"/PhotoData/{name}"
            if await afc.exists(p):
                st = await afc.stat(p)
                stamp[name] = [int(st.get("st_size", 0)), str(st.get("st_mtime", ""))]
        if "Photos.sqlite" not in stamp:
            log("Photos library database not found")
            return None
        stamp_file = cache_dir / "stamp.json"
        try:
            old = json.loads(stamp_file.read_text())
        except Exception:
            old = {}
        for name in DB_FILES:  # files that no longer exist on the phone
            if name not in stamp and (cache_dir / name).exists():
                (cache_dir / name).unlink()
        todo = [n for n in DB_FILES if n in stamp and (old.get(n) != stamp[n] or not (cache_dir / n).exists())]
        total = sum(stamp[n][0] for n in todo)
        done = 0
        copied_mb = 0.0
        for name in todo:
            target = cache_dir / name
            tmp = cache_dir / (name + ".part")
            size = stamp[name][0]
            if size > 8 * 1024 * 1024 and hasattr(afc, "fopen"):
                delta = None
                if target.exists() and not tmp.exists():
                    delta = await _update_in_place(afc, name, size, target, log, check)
                if delta is not None:  # only the changed parts were fetched; target is up to date
                    done += size
                    progress(done, total)
                    old[name] = stamp[name]
                    stamp_file.write_text(json.dumps(old))
                    copied_mb += delta
                    continue
                done = await _copy_resumable(afc, name, stamp[name], tmp, done, total, progress, log, check)
            else:
                tmp.write_bytes(await afc.get_file_contents(f"/PhotoData/{name}"))
                done += size
                progress(done, total)
            os.replace(tmp, target)
            copied_mb += size / 1024**2
            old[name] = stamp[name]
            stamp_file.write_text(json.dumps(old))
        if todo:
            log(f"Photos library: updated {', '.join(todo)} ({copied_mb:.1f} MB transferred)")
        lib = read_library(cache_dir / "Photos.sqlite", log)
        for name in DB_FILES[1:]:  # read_library may drop an inconsistent WAL: copy it again next time
            if not (cache_dir / name).exists() and name in old:
                old.pop(name)
                stamp_file.write_text(json.dumps(old))
        return lib
    except Exception as e:
        if type(e).__name__ == "Cancelled":  # the user pressed Stop
            raise
        log(f"Photos library not readable: {type(e).__name__}: {e}")
        if _is_disconnect(e):
            raise
        return None


READ_TIMEOUT = 60
BLOCK = 8 * 1024 * 1024


async def _update_in_place(afc, name, size, target: Path, log, check=lambda: None) -> Optional[float]:
    """The main database changed, but usually only a few MB of its 1-2 GB did. The iPhone hashes each 8 MB block
    itself; only the blocks that differ from the copy on the PC are downloaded. Returns MB transferred, or None
    when this isn't possible (then the whole file is copied)."""
    import asyncio
    import hashlib

    if not hasattr(afc, "get_file_hash_range") or not hasattr(afc, "fseek"):
        return None
    phone = f"/PhotoData/{name}"
    changed = []
    try:
        with open(target, "rb") as local:
            local_size = os.fstat(local.fileno()).st_size
            for off in range(0, size, BLOCK):
                check()
                n = min(BLOCK, size - off)
                if off + n > local_size:
                    changed.append((off, n))
                    continue
                local.seek(off)
                mine = hashlib.sha1(local.read(n)).digest()
                theirs = await asyncio.wait_for(afc.get_file_hash_range(phone, off, n), READ_TIMEOUT)
                if bytes(theirs) != mine:
                    changed.append((off, n))
    except Exception as e:
        if type(e).__name__ == "Cancelled":
            raise
        if _is_disconnect(e) or isinstance(e, asyncio.TimeoutError):
            raise ConnectionError(str(e) or "no answer from the phone") from None
        log(f"Photos library: block compare not available ({type(e).__name__}: {e}); copying the whole file")
        return None
    if len(changed) * BLOCK > size // 2:  # most of it changed: a plain copy is simpler
        return None
    handle = await afc.fopen(phone, "r")
    try:
        with open(target, "r+b") as out:
            for off, n in changed:
                check()
                await afc.fseek(handle, off)
                buf = bytearray()
                while len(buf) < n:
                    try:
                        piece = await asyncio.wait_for(afc.fread(handle, n - len(buf)), READ_TIMEOUT)
                    except asyncio.TimeoutError:
                        raise ConnectionError(f"no data from the phone for {READ_TIMEOUT}s") from None
                    if not piece:
                        break
                    buf += piece
                out.seek(off)
                out.write(buf)
            out.truncate(size)
    finally:
        try:
            await afc.fclose(handle)
        except Exception:
            pass
    return sum(n for _, n in changed) / 1024**2



async def _copy_resumable(afc, name, stamp, tmp: Path, done, total, progress, log, check=lambda: None) -> int:
    """Copy a big database file in pieces. If the connection drops, the next attempt continues where this one
    stopped (as long as the file on the phone hasn't changed) instead of starting the 1-2 GB again."""
    import asyncio
    side = tmp.with_name(tmp.name + ".json")
    offset = 0
    try:
        if tmp.exists() and json.loads(side.read_text()) == stamp and hasattr(afc, "fseek"):
            offset = min(tmp.stat().st_size, stamp[0])
    except Exception:
        offset = 0
    if offset == 0:
        side.write_text(json.dumps(stamp))
        tmp.write_bytes(b"")
    else:
        log(f"Photos library: resuming {name} at {offset / 1024**2:.0f} MB")
    done += offset
    progress(done, total)
    handle = await afc.fopen(f"/PhotoData/{name}", "r")
    try:
        if offset:
            await afc.fseek(handle, offset)
        with open(tmp, "r+b") as out:
            out.seek(offset)
            out.truncate()
            while True:
                check()
                try:
                    piece = await asyncio.wait_for(afc.fread(handle, 4 * 1024 * 1024), READ_TIMEOUT)
                except asyncio.TimeoutError:
                    raise ConnectionError(f"no data from the phone for {READ_TIMEOUT}s") from None
                if not piece:
                    break
                out.write(piece)
                out.flush()
                done += len(piece)
                progress(done, total)
    finally:
        try:
            await afc.fclose(handle)
        except Exception:
            pass
    try:
        side.unlink()
    except OSError:
        pass
    return done


def _is_disconnect(e: BaseException) -> bool:
    return isinstance(e, (ConnectionError, EOFError)) or type(e).__name__ in ("ConnectionTerminatedError",
                                                                              "IncompleteReadError")


def read_library(db_path: Path, log=lambda m: None) -> Optional[Library]:
    try:
        return _read(db_path)
    except sqlite3.DatabaseError as e:
        # a WAL copied a moment apart from the main file can be inconsistent -> read the main file alone
        log(f"Photos database with WAL failed ({e}); retrying without it")
        for suffix in ("-wal", "-shm"):
            p = Path(str(db_path) + suffix)
            if p.exists():
                p.unlink()
        return _read(db_path)


def _read(db_path: Path) -> Library:
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        cols = lambda t: {r[1] for r in db.execute(f"PRAGMA table_info({t})")}  # noqa: E731
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        asset_table = "ZASSET" if "ZASSET" in tables else "ZGENERICASSET"  # iOS 13 and older: ZGENERICASSET
        a = cols(asset_table)
        pick = lambda c, default="0": c if c in a else default  # noqa: E731
        rows = db.execute(f"""SELECT Z_PK, ZDIRECTORY, ZFILENAME, {pick('ZFAVORITE')}, {pick('ZHIDDEN')},
                                     {pick('ZTRASHEDSTATE')}, {pick('ZKINDSUBTYPE')}, {pick('ZDATECREATED', 'NULL')},
                                     {pick('ZDURATION')}
                              FROM {asset_table} WHERE ZDIRECTORY LIKE 'DCIM/%'""").fetchall()
        by_pk: dict[int, AssetMeta] = {}
        assets: dict[str, AssetMeta] = {}
        for pk, directory, filename, fav, hidden, trashed, subtype, created, duration in rows:
            date = None
            if created is not None:
                try:
                    date = (CORE_DATA_EPOCH + timedelta(seconds=float(created))).astimezone().replace(tzinfo=None)
                except (OverflowError, ValueError):
                    pass
            m = AssetMeta(favorite=bool(fav), hidden=bool(hidden), trashed=bool(trashed),
                          screenshot=(subtype == 10), date=date, duration=float(duration or 0))
            by_pk[pk] = m
            assets[f"/{directory}/{filename}".upper()] = m

        albums: list[tuple[str, int]] = []
        join = None
        for (t,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Z_%ASSETS'"):
            c = cols(t)
            alb = next((x for x in c if x.endswith("ALBUMS")), None)
            ast = next((x for x in c if x.endswith("ASSETS") and x != alb), None)
            if alb and ast:
                join = (t, alb, ast)
        if join and "ZTITLE" in cols("ZGENERICALBUM"):
            t, alb, ast = join
            g = cols("ZGENERICALBUM")
            not_trashed = "AND IFNULL(g.ZTRASHEDSTATE,0)=0" if "ZTRASHEDSTATE" in g else ""
            counts: dict[str, int] = {}
            for title, asset_pk in db.execute(f"""SELECT g.ZTITLE, j.{ast} FROM ZGENERICALBUM g
                                                   JOIN {t} j ON j.{alb} = g.Z_PK
                                                   WHERE g.ZKIND = 2 AND g.ZTITLE IS NOT NULL {not_trashed}"""):
                m = by_pk.get(asset_pk)
                if m is not None:
                    m.albums.append(title)
                    counts[title] = counts.get(title, 0) + 1
            albums = sorted(counts.items(), key=lambda x: -x[1])
        return Library(assets=assets, albums=albums)
    finally:
        db.close()


# ----------------------------------------------------------------------
_EDIT = re.compile(r"^IMG_E(\d+)$", re.I)


@dataclass
class Group:
    """One item in the gallery: the main file plus files that belong to it (Live Photo video, edited copy)."""
    primary: PhoneFile
    members: list  # all PhoneFiles, primary included

    @property
    def id(self) -> str:
        return self.primary.path

    @property
    def size(self) -> int:
        return sum(f.size for f in self.members)

    @property
    def live(self) -> bool:
        return self.primary.kind == "photo" and any(f.kind == "video" for f in self.members)

    @property
    def edited(self) -> bool:
        return any(_EDIT.match(os.path.splitext(f.name)[0]) for f in self.members)


def _stem_key(f: PhoneFile) -> str:
    stem = os.path.splitext(f.name)[0].upper()
    m = _EDIT.match(stem)
    if m:
        stem = "IMG_" + m.group(1)
    return f"{f.folder}/{stem}"


def group_files(files: list[PhoneFile]) -> list[Group]:
    buckets: dict[str, list[PhoneFile]] = {}
    for f in files:
        buckets.setdefault(_stem_key(f), []).append(f)
    groups = []
    for members in buckets.values():
        def rank(f: PhoneFile):
            edit = bool(_EDIT.match(os.path.splitext(f.name)[0]))
            return (edit, {"photo": 0, "video": 1}.get(f.kind, 2), f.name)

        members.sort(key=rank)
        groups.append(Group(primary=members[0], members=members))
    groups.sort(key=lambda g: (g.primary.date or datetime.max, g.primary.name))
    return groups
