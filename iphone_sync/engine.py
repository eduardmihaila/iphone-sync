"""The import engine. No UI code here: it reports everything through events, so the CLI and the GUI
render exactly the same run.

Events (type, data):
  start            dest, parallel, scan_only, version
  archive          files, hashes, free_bytes
  system           ok, message[, waiting]
  device_wait      reason, message
  device_wait_tick seconds
  device           name, model, ios
  scan_progress    folder, done, total
  files            items[{id, name, size, kind, state, date}]  state: pending|already|icloud|imported|duplicate|failed
  scan_done        phone_files, photos, videos, others, phone_bytes, already, to_copy, to_copy_bytes,
                   icloud_only, aae_skipped, first_date, last_date
  copy_start       files, bytes
  channel          channel, name, size            (a channel starts a file)
  chunk            channel, bytes                 (bytes received; also drives the total bar)
  chunk_rollback   channel, bytes                 (a failed attempt's bytes are taken back)
  channel_idle     channel
  file_done        index, total, name, kind, size, secs, status, saved, date
  retry            name, attempt, max, error
  file_failed      name, error
  disconnected     error, count
  low_space        free, needed
  cancelled
  summary          (see Summary)
  log              message
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from . import __version__
from .archive import (ALREADY_IMPORTED, DELETED, DUPLICATE, EXCLUDED, FAILED, ICLOUD_ONLY, IMPORTED, NOT_COPIED,
                      Archive, PhoneFile)
from .library import Group, Library, group_files, load_library
from .media import capture_date
from .utils import config_dir, file_kind, fmt_duration, fmt_size, keep_awake

CHUNK = 4 * 1024 * 1024
RETRIES = 3
READ_TIMEOUT = 60  # no data for this long = the phone is gone (e.g. Wi-Fi dropped) -> reconnect and resume

EventHandler = Callable[[str, dict], None]
AskHandler = Callable[[str, str, bool], Awaitable[bool]]


class Cancelled(Exception):
    pass


@dataclass
class Filter:
    """What to import (CLI flags). The GUI sends an explicit selection instead."""
    since: Optional[date] = None
    until: Optional[date] = None
    kinds: Optional[set] = None  # {"photo", "video"}
    album: Optional[str] = None
    favorites: bool = False
    no_screenshots: bool = False

    def accepts(self, g: Group, meta) -> bool:
        d = (meta.date if meta and meta.date else g.primary.date)
        if self.since and (not d or d.date() < self.since):
            return False
        if self.until and (not d or d.date() > self.until):
            return False
        if self.kinds and g.primary.kind not in self.kinds:
            return False
        if self.album and not (meta and any(a.lower() == self.album.lower() for a in meta.albums)):
            return False
        if self.favorites and not (meta and meta.favorite):
            return False
        if self.no_screenshots and meta and meta.screenshot:
            return False
        return True


@dataclass
class Options:
    dest: Path
    parallel: int = 3
    scan_only: bool = False
    include_aae: bool = False
    include_deleted: bool = False  # also import what is in "Recently Deleted"
    selection: Optional[set] = None  # gallery item ids (primary file paths); None = everything the filter accepts
    filter: Optional[Filter] = None
    catalog: bool = False  # emit the full catalog for the gallery
    check_phone_hashes: bool = True  # ask the iPhone for SHA-1s to recognise files already here under another name

    def __post_init__(self):
        self.dest = Path(self.dest)
        self.parallel = max(1, min(6, int(self.parallel)))


@dataclass
class Summary:
    device: str = ""
    duration: float = 0.0
    bytes_copied: int = 0
    imported: int = 0
    photos: int = 0
    videos: int = 0
    others: int = 0
    duplicates: int = 0
    already: int = 0
    icloud_only: int = 0
    not_copied: int = 0
    excluded: int = 0  # files not selected
    deleted_skipped: int = 0  # files in Recently Deleted, skipped
    already_by_hash: int = 0  # recognised by the iPhone's SHA-1 (already here under another name)
    hidden_skipped: int = 0  # Hidden album: never imported
    unreadable: list = field(default_factory=list)  # DCIM folders the phone refused to list
    failed: dict = field(default_factory=dict)  # path -> error
    disconnects: int = 0
    phone_files: int = 0
    cancelled: bool = False
    scan_only: bool = False
    error: str = ""
    dest: str = ""
    report: str = ""
    log: str = ""
    free_bytes: int = 0
    verdict: str = ""  # safe | partial | icloud_only | failed | incomplete | scan_only | error
    verdict_text: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        d["failed"] = [{"path": k, "error": v} for k, v in self.failed.items()]
        return d


class SyncEngine:
    def __init__(self, options: Options, connector=None, on_event: Optional[EventHandler] = None,
                 on_ask: Optional[AskHandler] = None):
        if connector is None:
            from .connection import default_connector

            connector = default_connector()
        self.opts = options
        self.connector = connector
        self._on_event = on_event or (lambda t, d: None)
        self._on_ask = on_ask
        self.archive: Optional[Archive] = None
        self._log_buffer: list[str] = []
        self._cancel_flag = False
        self._cancel_evt: Optional[asyncio.Event] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock = threading.Lock()
        self._excluded: set = set()
        self._deleted: set = set()
        self._hidden_count = 0
        self._asked_no_library = False
        self._no_library_ok = False

    # ------------------------------------------------------------------ plumbing
    def emit(self, _type: str, /, **data: Any) -> None:
        try:
            self._on_event(_type, data)
        except Exception:
            pass  # a UI problem must never break an import

    def log(self, text: str) -> None:
        if self.archive:
            self.archive.log(text)
        else:
            self._log_buffer.append(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {text}")

    async def ask(self, key: str, question: str, default: bool = False) -> bool:
        if self._on_ask is None:
            return default
        return bool(await self._on_ask(key, question, default))

    def request_cancel(self) -> None:
        """Thread-safe: stop after the files currently being copied are cleaned up."""
        self._cancel_flag = True
        if self._loop and self._cancel_evt:
            self._loop.call_soon_threadsafe(self._cancel_evt.set)

    @property
    def cancelled(self) -> bool:
        return self._cancel_flag

    def check_cancelled(self) -> None:
        if self._cancel_flag:
            raise Cancelled()

    async def sleep(self, seconds: float) -> None:
        self.check_cancelled()
        try:
            await asyncio.wait_for(self._cancel_evt.wait(), seconds)
        except asyncio.TimeoutError:
            pass
        self.check_cancelled()

    def _is_locked_error(self, e: BaseException) -> bool:
        f = getattr(self.connector, "is_locked_error", None)
        if f:
            return f(e)
        try:
            from .device import is_phone_locked_error

            return is_phone_locked_error(e)
        except Exception:
            return False

    def _is_connection_error(self, e: BaseException) -> bool:
        f = getattr(self.connector, "is_connection_error", None)
        if f:
            return f(e)
        from .device import is_connection_error

        return is_connection_error(e)

    # ------------------------------------------------------------------ main
    async def run(self) -> Summary:
        self._loop = asyncio.get_running_loop()
        self._cancel_evt = asyncio.Event()
        if self._cancel_flag:
            self._cancel_evt.set()

        o = self.opts
        s = Summary(scan_only=o.scan_only, dest=str(o.dest))
        t0 = time.time()
        keep_awake(True)
        phone_files: list[PhoneFile] = []
        icloud_only: list[PhoneFile] = []
        skipped_already: set[str] = set()
        results: dict[str, dict] = {}  # key -> report row, for files handled in this run

        try:
            self.emit("start", dest=str(o.dest), parallel=o.parallel, scan_only=o.scan_only, version=__version__)
            self.archive = a = Archive(o.dest)
            for line in self._log_buffer:
                a.log(line)
            a.log(f"=== iPhone Sync {__version__} | {o.dest} | parallel {o.parallel} | scan_only {o.scan_only} ===")
            self.emit("archive", files=a.file_count, hashes=len(a.hashes), free_bytes=shutil.disk_usage(o.dest).free)

            await self.connector.prepare(self)

            locked_waits = 0
            drops: list[float] = []
            cable_warned = False
            while True:
                self.check_cancelled()
                session = await self.connector.connect(self)
                s.device = session.info.name
                self.emit("device", name=session.info.name, model=session.info.model, ios=session.info.ios,
                          udid=getattr(session.info, "udid", ""), via=getattr(session.info, "via", "usb"))
                a.log(f"Connected: {session.info.name} ({session.info.model}, iOS {session.info.ios})")
                try:
                    async with session.afc() as afc:
                        self._stat_parallel = 64 if getattr(session.info, "via", "usb") == "wifi" else 16
                        t_scan = time.time()
                        phone_files, icloud_only, aae = await self._scan(afc)
                        t_lib = time.time()
                        library = await self._library(afc, session)
                        phone_files, icloud_only = await self._without_hidden(phone_files, icloud_only, library)
                        t_hash = time.time()
                        if o.check_phone_hashes:
                            await self._match_by_phone_hash(afc, phone_files, results)
                        t_end = time.time()
                        timing = dict(scan=round(t_lib - t_scan, 1), library=round(t_hash - t_lib, 1),
                                      hashes=round(t_end - t_hash, 1), files=len(phone_files))
                        a.log(f"Timing: {timing}")
                        self.emit("scan_timing", **timing)
                        to_copy = self._plan(phone_files, icloud_only, library, results, s)
                        skipped_already = {f.key for f in phone_files if a.already_imported(f) and f.key not in results}
                        self._emit_scan_done(phone_files, to_copy, skipped_already, icloud_only, aae)
                        self._emit_file_list(phone_files, icloud_only, to_copy, results, s)

                        if not to_copy or o.scan_only:
                            break

                        need = sum(f.size for f in to_copy)
                        free = shutil.disk_usage(o.dest).free
                        if free < need * 1.05:
                            self.emit("low_space", free=free, needed=int(need * 1.05))
                            if not await self.ask("low_space",
                                                  f"Not enough free space: {fmt_size(free)} free, about "
                                                  f"{fmt_size(need * 1.05)} needed. Continue anyway?", default=False):
                                break

                        to_copy.sort(key=lambda f: (f.date or datetime.max, f.name))
                        await self._copy(afc, to_copy, s, results, session)
                        break
                except Cancelled:
                    raise
                except Exception as e:
                    if self._is_locked_error(e):
                        locked_waits += 1
                        a.log(f"Phone refused access (locked?) {type(e).__name__}: {e}")
                        wifi = getattr(session.info, "via", "usb") == "wifi"
                        what = getattr(e, "filename", "") or ""
                        msg = ("Unlock the iPhone and keep the screen on: over Wi-Fi it can't share photos while "
                               "it's locked." if wifi else
                               "The iPhone refused access to its photos. Unlock it and unplug and reconnect the "
                               "cable. If it keeps happening, try another cable (worn or charge-only cables cause "
                               "this) or restart the iPhone.")
                        if locked_waits >= 3 and what:
                            msg += f" (refused: {what})"
                        self.emit("device_wait", reason="locked", message=msg)
                        if locked_waits % 10 == 0:  # still refused after ~30 s: rebuild the connection
                            on_disconnect = getattr(self.connector, "on_disconnect", None)
                            if on_disconnect:
                                await on_disconnect()
                        await self.sleep(3)
                        continue
                    if not self._is_connection_error(e):
                        raise
                    s.disconnects += 1
                    a.log(f"DISCONNECTED: {type(e).__name__}: {e}")
                    self.emit("disconnected", error=type(e).__name__, count=s.disconnects)
                    usb = getattr(session.info, "via", "usb") != "wifi"
                    drops.append(time.time())
                    recent = [t for t in drops if time.time() - t < 120]
                    if usb and len(recent) >= 3 and not cable_warned:
                        cable_warned = True
                        msg = CABLE_HINT
                        a.log(f"WARNING: {len(recent)} disconnects in 2 minutes - probably the cable or the USB port")
                        self.emit("cable_warning", message=msg, count=len(recent))
                    on_disconnect = getattr(self.connector, "on_disconnect", None)
                    if on_disconnect:
                        await on_disconnect()
                    await self.sleep(2)
                finally:
                    await session.close()
        except Cancelled:
            s.cancelled = True
            self.emit("cancelled")
            self.log("Cancelled by user")
        except Exception as e:  # unexpected: report it, never crash silently
            s.error = f"{type(e).__name__}: {e}"
            self.log(f"ERROR: {s.error}")
        finally:
            keep_awake(False)
            self._finish(s, t0, phone_files, icloud_only, skipped_already, results)
        return s

    # ------------------------------------------------------------------ scan
    async def _scan(self, afc) -> tuple[list[PhoneFile], list[PhoneFile], int]:
        folders = sorted(await afc.listdir("/DCIM"))
        ok_folders = []
        for d in folders:
            try:
                if await afc.isdir(f"/DCIM/{d}"):
                    ok_folders.append(d)
            except Exception as e:
                if self._is_connection_error(e):
                    raise
        files: list[PhoneFile] = []
        icloud: list[PhoneFile] = []
        aae_skipped = 0
        sem = asyncio.Semaphore(getattr(self, "_stat_parallel", 16))

        async def stat(path):
            async with sem:
                return await afc.stat(path)

        self._unreadable = []
        for i, d in enumerate(ok_folders):
            self.check_cancelled()
            self.emit("scan_progress", folder=d, done=i, total=len(ok_folders))
            try:
                names = list(await afc.listdir(f"/DCIM/{d}"))
            except Exception as e:
                if self._is_connection_error(e):
                    raise
                # one folder the phone refuses must not stop the whole import
                self._unreadable.append(d)
                self.log(f"Folder /DCIM/{d} could not be read: {type(e).__name__}: {e}")
                self.emit("log", message=f"The folder {d} on the iPhone could not be read and was skipped.")
                continue
            if not self.opts.include_aae:
                before = len(names)
                names = [n for n in names if not n.upper().endswith(".AAE")]
                aae_skipped += before - len(names)
            stats = await asyncio.gather(*(stat(f"/DCIM/{d}/{n}") for n in names), return_exceptions=True)
            for n, st in zip(names, stats):
                if isinstance(st, BaseException):
                    if self._is_connection_error(st):
                        raise st
                    continue
                if st.get("st_ifmt") == "S_IFDIR":
                    continue
                dt = st.get("st_birthtime") or st.get("st_mtime")
                birth = int(dt.timestamp()) if isinstance(dt, datetime) else int(dt or 0)
                if isinstance(dt, datetime) and dt.year < 1990:
                    dt = None
                elif not isinstance(dt, datetime):
                    dt = None
                f = PhoneFile(path=f"/DCIM/{d}/{n}", folder=d, name=n, size=int(st.get("st_size", 0)),
                              date=dt, kind=file_kind(n), birth=birth)
                if f.size == 0:
                    icloud.append(f)  # original lives only in iCloud ("Optimize iPhone Storage")
                else:
                    files.append(f)
        self.emit("scan_progress", folder="", done=len(ok_folders), total=len(ok_folders))
        return files, icloud, aae_skipped

    async def _without_hidden(self, files, icloud, library):
        """The Hidden album is private: its photos are dropped right here, before anything else looks at them -
        no gallery item, thumbnail, hash request, copy or report line. Live Photo videos and edits go with them."""
        if library is None:
            if not self._asked_no_library:
                self._asked_no_library = True
                ok = await self.ask(
                    "no_library",
                    "The Photos library on the iPhone can't be read right now, so photos in the Hidden album can't be "
                    "recognised and would be treated like all the others. Continue anyway?", default=False)
                self._no_library_ok = ok
            if not self._no_library_ok:
                self.log("Stopped: Photos library not readable, hidden photos can't be excluded")
                raise Cancelled()
            return files, icloud
        hidden_keys = set()
        for g in group_files(files):
            meta = library.meta(g.primary.path)
            if meta and meta.hidden:
                hidden_keys |= {f.key for f in g.members}
        for f in icloud:
            meta = library.meta(f.path)
            if meta and meta.hidden:
                hidden_keys.add(f.key)
        if hidden_keys:
            ids = [f.path for f in files + icloud if f.key in hidden_keys]
            self.emit("private_hidden", ids=ids)  # for the app: forget any cached thumbnail; never shown
            self.log(f"Hidden album: {len(hidden_keys)} file(s) left out")
        self._hidden_count = len(hidden_keys)
        return ([f for f in files if f.key not in hidden_keys], [f for f in icloud if f.key not in hidden_keys])

    async def _library(self, afc, session) -> Optional[Library]:
        udid = getattr(session.info, "udid", "") or session.info.name
        cache = config_dir() / "library" / "".join(c for c in udid if c.isalnum() or c in "-_")
        self.emit("library", state="loading")
        last = [0.0]

        def progress(done, total):
            if time.time() - last[0] > 0.3 or done >= total:
                last[0] = time.time()
                self.emit("library", state="copying", done=done, total=total)

        lib = await load_library(afc, cache, log=self.log, progress=progress, check=self.check_cancelled)
        self.emit("library", state="ready" if lib else "unavailable", albums=len(lib.albums) if lib else 0)
        return lib

    async def _match_by_phone_hash(self, afc, files: list[PhoneFile], results: dict) -> None:
        """Files not in the manifest may still be here (renamed, imported with another tool). The iPhone can
        compute each file's SHA-1 itself, so they are recognised without downloading anything."""
        a = self.archive
        # Only a file with exactly the same size as one in the folder can be the same file. Asking the iPhone to
        # hash everything else is pointless - and thousands of hash requests can wear out its file service
        # (it then answers NO_RESOURCES until it is restarted).
        sizes = {size for _, size in a.existing}
        unknown = [f for f in files if not a.already_imported(f) and f.key not in results and f.size in sizes]
        if not unknown or not hasattr(afc, "get_file_hash"):
            return
        todo = a.unindexed()
        if todo:
            total = sum(p.stat().st_size for p in todo if p.exists())
            self.emit("indexing", done=0, total=total, files=len(todo))
            last = [0.0]

            def progress(done, total_, _n):
                if time.time() - last[0] > 0.25 or done >= total_:
                    last[0] = time.time()
                    self.emit("indexing", done=done, total=total_, files=len(todo))

            await asyncio.to_thread(a.index_sha1, todo, progress, lambda: self._cancel_flag)
            self.check_cancelled()
            self.log(f"Indexed {len(todo)} existing files (SHA-1)")
        if not a.sha1:
            return
        sem = asyncio.Semaphore(4)
        matched = 0
        checked = [0]
        refused = [False]

        async def check(f: PhoneFile):
            nonlocal matched
            async with sem:
                self.check_cancelled()
                if refused[0]:
                    return
                try:
                    h = await afc.get_file_hash(f.path)
                except Exception as e:
                    if self._is_connection_error(e):
                        raise
                    if self._is_locked_error(e):  # the phone is out of resources: stop asking at once
                        refused[0] = True
                        self.log("The iPhone stopped answering hash requests; skipping the rest of that check")
                    return
                checked[0] += 1
                if checked[0] % 50 == 0:
                    self.emit("hash_check", done=checked[0], total=len(unknown))
                h = h.hex() if isinstance(h, (bytes, bytearray)) else str(h)
                if h.upper() in a.sha1:
                    a.mark_imported(f)
                    matched += 1

        self.emit("hash_check", done=0, total=len(unknown))
        await asyncio.gather(*(check(f) for f in unknown))
        self.emit("hash_check", done=len(unknown), total=len(unknown), matched=matched)
        if matched:
            self.log(f"{matched} file(s) recognised by SHA-1 as already in the folder")
        self._already_by_hash = getattr(self, "_already_by_hash", 0) + matched

    def _plan(self, files, icloud, library, results, s) -> list[PhoneFile]:
        """Decide, per gallery item, what gets copied. Emits the catalog for the gallery when asked."""
        a, o = self.archive, self.opts
        groups = group_files(files)
        to_copy: list[PhoneFile] = []
        self._excluded, self._deleted = set(), set()
        catalog = []
        for g in groups:
            meta = library.meta(g.primary.path) if library else None
            done = all(a.already_imported(f) or f.key in results for f in g.members)
            deleted = bool(meta and meta.trashed)
            wanted = ((not deleted or o.include_deleted)
                      and (o.selection is None or g.id in o.selection)
                      and (o.filter is None or o.filter.accepts(g, meta)))
            for f in g.members:
                if a.already_imported(f) or f.key in results:
                    continue
                if wanted:
                    if f.key not in s.failed:
                        to_copy.append(f)
                elif deleted and not o.include_deleted:
                    self._deleted.add(f.key)
                else:
                    self._excluded.add(f.key)
            if o.catalog:
                d = meta.date if meta and meta.date else g.primary.date
                catalog.append({
                    "id": g.id, "name": g.primary.name, "folder": g.primary.folder, "kind": g.primary.kind,
                    "size": g.size, "files": [f.name for f in g.members], "date": d.isoformat() if d else None,
                    "live": g.live, "edited": g.edited,
                    "favorite": bool(meta and meta.favorite), "screenshot": bool(meta and meta.screenshot),
                    "hidden": bool(meta and meta.hidden), "deleted": deleted,
                    "albums": meta.albums if meta else [], "duration": meta.duration if meta else 0,
                    "state": "already" if done else ("deleted" if deleted else "new"),
                })
        if o.catalog:
            for f in icloud:
                meta = library.meta(f.path) if library else None
                d = meta.date if meta and meta.date else f.date
                catalog.append({"id": f.path, "name": f.name, "folder": f.folder, "kind": f.kind, "size": 0,
                                "files": [f.name], "date": d.isoformat() if d else None, "live": False,
                                "edited": False, "favorite": bool(meta and meta.favorite),
                                "screenshot": bool(meta and meta.screenshot), "hidden": bool(meta and meta.hidden),
                                "deleted": bool(meta and meta.trashed), "albums": meta.albums if meta else [],
                                "duration": 0, "state": "icloud"})
            catalog.sort(key=lambda x: (x["date"] or "9999", x["name"]))
            self.emit("catalog", items=catalog, albums=library.albums if library else [],
                      library=library is not None)
        return to_copy

    def _emit_scan_done(self, files, to_copy, already, icloud, aae) -> None:
        dates = [f.date for f in to_copy if f.date]
        data = dict(
            phone_files=len(files) + len(icloud),
            photos=sum(f.kind == "photo" for f in files),
            videos=sum(f.kind == "video" for f in files),
            others=sum(f.kind == "other" for f in files),
            phone_bytes=sum(f.size for f in files),
            already=len(already),
            to_copy=len(to_copy),
            to_copy_bytes=sum(f.size for f in to_copy),
            icloud_only=len(icloud),
            aae_skipped=aae,
            excluded=len(self._excluded),
            deleted=len(self._deleted),
            first_date=min(dates).isoformat() if dates else None,
            last_date=max(dates).isoformat() if dates else None,
        )
        self.log(f"Scan: {data}")
        self.emit("scan_done", **data)

    def _emit_file_list(self, files, icloud, to_copy, results, s) -> None:
        pending = {f.key for f in to_copy}
        items = []
        for f in sorted(files + icloud, key=lambda x: (x.date or datetime.max, x.name)):
            if f.size == 0:
                state = "icloud"
            elif f.key in results:
                state = results[f.key]["status"].lower()
            elif f.key in s.failed:
                state = "failed"
            elif f.key in pending:
                state = "pending"
            elif f.key in self._deleted:
                state = "deleted"
            elif f.key in self._excluded:
                state = "excluded"
            else:
                state = "already"
            items.append({"id": f.path, "name": f.name, "size": f.size, "kind": f.kind, "state": state,
                          "date": f.date.isoformat() if f.date else None})
        self.emit("files", items=items)

    # ------------------------------------------------------------------ copy
    async def _download(self, afc, f: PhoneFile, target: Path, channel: int, got: list) -> str:
        h = hashlib.sha256()
        h1 = hashlib.sha1()
        handle = await afc.fopen(f.path, "r")
        left = f.size
        try:
            with open(target, "wb") as out:
                while left > 0:
                    self.check_cancelled()
                    try:
                        piece = await asyncio.wait_for(afc.fread(handle, min(CHUNK, left)), READ_TIMEOUT)
                    except asyncio.TimeoutError:
                        raise ConnectionError(f"no data from the phone for {READ_TIMEOUT}s") from None
                    if not piece:
                        break
                    out.write(piece)
                    h.update(piece)
                    h1.update(piece)
                    left -= len(piece)
                    got[0] += len(piece)
                    self.emit("chunk", channel=channel, bytes=len(piece))
        finally:
            try:
                await afc.fclose(handle)
            except Exception:
                pass
        if left > 0:
            raise IncompleteFile(f"incomplete file ({fmt_size(f.size - left)} of {fmt_size(f.size)})")
        return h.hexdigest().upper(), h1.hexdigest().upper()

    async def _copy(self, afc, files: list[PhoneFile], s: Summary, results: dict, session=None) -> None:
        a = self.archive
        # Over Wi-Fi every channel gets its own photo-service connection (measured ~2x faster than sharing one)
        channels = [afc] * self.opts.parallel
        extra = []
        if session is not None and getattr(session, "parallel_afc", False):
            for k in range(1, self.opts.parallel):
                try:
                    cm = session.afc()
                    channels[k] = await cm.__aenter__()
                    extra.append(cm)
                except Exception as e:
                    if self._is_connection_error(e):
                        raise
        try:
            await self._copy_channels(channels, files, s, results)
        finally:
            for cm in extra:
                try:
                    await cm.__aexit__(None, None, None)
                except Exception:
                    pass

    async def _copy_channels(self, channels: list, files: list[PhoneFile], s: Summary, results: dict) -> None:
        a = self.archive
        queue: asyncio.Queue = asyncio.Queue()
        for f in files:
            queue.put_nowait(f)
        total = len(files)
        done = [0]
        conn_error: list[BaseException] = []
        self.emit("copy_start", files=total, bytes=sum(f.size for f in files))

        async def worker(k: int):
            while not queue.empty() and not conn_error and not self._cancel_flag:
                f = queue.get_nowait()
                part = a.partial / f"ch{k}_{f.name}"
                last_error = ""
                for attempt in range(1, RETRIES + 1):
                    if conn_error or self._cancel_flag:
                        _unlink(part)
                        return
                    self.emit("channel", channel=k, name=f.name, size=f.size, id=f.path)
                    got = [0]
                    t0 = time.time()
                    try:
                        h, h1 = await self._download(channels[k], f, part, k, got)
                    except Cancelled:
                        self.emit("chunk_rollback", channel=k, bytes=got[0])
                        _unlink(part)
                        return
                    except Exception as e:
                        self.emit("chunk_rollback", channel=k, bytes=got[0])
                        _unlink(part)
                        if self._is_connection_error(e):
                            conn_error.append(e)
                            return
                        last_error = str(e) or type(e).__name__
                        self.emit("retry", name=f.name, attempt=attempt, max=RETRIES, error=last_error)
                        a.log(f"Retry {attempt}/{RETRIES} | {f.path} | {last_error}")
                        await asyncio.sleep(1)
                        continue

                    secs = max(0.05, time.time() - t0)
                    f.date = capture_date(part, f.date)
                    if h in a.hashes or h1 in a.sha1:
                        _unlink(part)
                        s.duplicates += 1
                        status, saved = DUPLICATE, ""
                    else:
                        final = a.final_path(f.date, f.name, h)
                        os.replace(part, final)
                        if f.date:
                            ts = f.date.timestamp()
                            try:
                                os.utime(final, (ts, ts))
                            except OSError:
                                pass
                        a.add_hash(h)
                        a.add_sha1(h1, final.name)
                        s.imported += 1
                        if f.kind == "photo":
                            s.photos += 1
                        elif f.kind == "video":
                            s.videos += 1
                        else:
                            s.others += 1
                        status, saved = IMPORTED, final.name
                    s.bytes_copied += f.size
                    a.mark_imported(f)
                    results[f.key] = dict(file=f, status=status, saved=saved, hash=h, secs=secs,
                                          time=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
                    a.log(f"{status} | {f.path} | {fmt_size(f.size)} | {secs:.1f}s | {saved}")
                    done[0] += 1
                    self.emit("file_done", id=f.path, index=done[0], total=total, name=f.name, kind=f.kind, size=f.size,
                              secs=round(secs, 2), status=status, saved=saved,
                              date=f.date.isoformat() if f.date else None)
                    break
                else:
                    s.failed[f.key] = last_error
                    results[f.key] = dict(file=f, status=FAILED, details=last_error,
                                          time=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
                    a.log(f"FAILED | {f.path} | {last_error}")
                    self.emit("file_failed", id=f.path, name=f.name, error=last_error)
                self.emit("channel_idle", channel=k)

        await asyncio.gather(*(worker(k) for k in range(self.opts.parallel)))
        for p in a.partial.glob("ch*"):
            _unlink(p)
        if conn_error:
            raise conn_error[0]
        self.check_cancelled()

    # ------------------------------------------------------------------ end
    def _finish(self, s: Summary, t0: float, phone_files, icloud_only, already: set, results: dict) -> None:
        s.duration = time.time() - t0
        s.icloud_only = len(icloud_only)
        s.phone_files = len(phone_files) + len(icloud_only)
        a = self.archive
        rows = []
        for f in phone_files:
            if f.key in results:
                rows.append(results[f.key])
            elif f.key in already:
                rows.append(dict(file=f, status=ALREADY_IMPORTED))
            elif f.key in self._deleted:
                rows.append(dict(file=f, status=DELETED, details="In 'Recently Deleted' on the iPhone - skipped"))
            elif f.key in self._excluded and not s.scan_only:
                rows.append(dict(file=f, status=EXCLUDED, details="Not selected for this import"))
            else:
                rows.append(dict(file=f, status=NOT_COPIED,
                                 details="scan only" if s.scan_only else "not copied in this run"))
        rows += [dict(file=f, status=ICLOUD_ONLY,
                      details="Original is only in iCloud (Optimize iPhone Storage). Not on the phone, not copied.")
                 for f in icloud_only]
        s.already = len(already)
        s.not_copied = sum(r["status"] == NOT_COPIED for r in rows)
        s.excluded = sum(r["status"] == EXCLUDED for r in rows)
        s.deleted_skipped = sum(r["status"] == DELETED for r in rows)
        s.already_by_hash = getattr(self, "_already_by_hash", 0)
        s.hidden_skipped = self._hidden_count
        s.unreadable = list(getattr(self, "_unreadable", []))
        if a:
            report = a.write_report(rows)
            s.report = str(report) if report else ""
            s.log = str(a.f_log)
            try:
                s.free_bytes = shutil.disk_usage(a.dest).free
            except OSError:
                pass
        s.verdict, s.verdict_text = _verdict(s)
        if a:
            a.log(f"=== Done | {fmt_duration(s.duration)} | imported {s.imported}, duplicates {s.duplicates}, "
                  f"failed {len(s.failed)}, icloud-only {s.icloud_only}, disconnects {s.disconnects}, "
                  f"{fmt_size(s.bytes_copied)} | verdict {s.verdict} ===")
        self.emit("summary", **s.to_dict())


def _verdict(s: Summary) -> tuple[str, str]:
    """Only say 'you can delete' when every file the user cares about is verifiably on the PC."""
    if s.error:
        return "error", f"The import stopped because of an error: {s.error}. Don't delete anything from the iPhone."
    if s.scan_only:
        return "scan_only", "Scan only - nothing was copied."
    if s.cancelled:
        return "incomplete", "Stopped before the end. Run it again to continue - don't delete anything yet."
    if s.failed:
        return "failed", (f"{len(s.failed)} file(s) could not be copied. Run it again to retry them - "
                          "don't delete anything from the iPhone yet.")
    if s.not_copied:
        return "incomplete", f"{s.not_copied} file(s) were not copied. Don't delete anything from the iPhone yet."
    if s.unreadable:
        return "incomplete", (f"The iPhone refused to show {len(s.unreadable)} folder(s) ({', '.join(s.unreadable)}), "
                              "so their photos were not checked. Don't delete anything from the iPhone yet - "
                              "unplug and reconnect it, then run the import again.")
    deleted_note = (f" {s.deleted_skipped} file(s) in 'Recently Deleted' were skipped." if s.deleted_skipped else "")
    deleted_note += " The Hidden album is never imported." if s.hidden_skipped else ""
    icloud_note = (f" {s.icloud_only} file(s) are only in iCloud and were not copied." if s.icloud_only else "")
    if s.excluded:
        return "partial", (f"Everything you selected is safely on this PC. {s.excluded} other file(s) on the iPhone "
                           "were not imported - delete only what you imported (the report lists each file)."
                           + icloud_note + deleted_note)
    if s.icloud_only:
        return "icloud_only", (
            f"Everything stored on the iPhone is now on this PC - except {s.icloud_only} file(s) whose originals are "
            "only in iCloud ('Optimize iPhone Storage'). Deleting photos on the iPhone also deletes them from iCloud, "
            "so download those first (Settings > Photos > Download and Keep Originals) and run the import again."
            + deleted_note)
    if s.phone_files == 0:
        return "safe", "No photos or videos found on the iPhone."
    if s.hidden_skipped:
        return "safe", ("Everything on the iPhone is safely on this PC, except the Hidden album, which is never "
                        "imported. You can delete the imported photos from the phone." + deleted_note.replace(
                            " The Hidden album is never imported.", ""))
    return "safe", "Everything on the iPhone is safely on this PC. You can delete it from the phone." + deleted_note


CABLE_HINT = ("The connection keeps dropping. This is almost always the cable or the USB port: use a data cable "
              "(ideally the one that came with the iPhone; many cheap cables only charge or are worn) and plug it "
              "straight into the PC, not into a hub.")


class IncompleteFile(Exception):
    pass


def _unlink(p: Path) -> None:
    try:
        p.unlink()
    except OSError:
        pass
