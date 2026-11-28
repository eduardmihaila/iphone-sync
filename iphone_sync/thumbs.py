"""Gallery thumbnails, read from the Photos app's own thumbnail cache on the iPhone.

/PhotoData/Thumbnails/V2/DCIM/108APPLE/IMG_1234.HEIC/5005.JPG is ~90 KB, so a gallery page loads in a moment
without downloading originals. Thumbnails are cached on the PC (per phone) and reused.
"""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import Future
from pathlib import Path
from typing import Optional

from .utils import config_dir


def thumb_paths(item_id: str) -> str:
    """'/DCIM/108APPLE/IMG_1.HEIC' -> '/PhotoData/Thumbnails/V2/DCIM/108APPLE/IMG_1.HEIC'"""
    return "/PhotoData/Thumbnails/V2" + item_id


def purge(udid: str, ids: list[str]) -> int:
    """Delete cached thumbnails (used for the Hidden album: they must not stay on the PC)."""
    folder = config_dir() / "thumbs" / ("".join(c for c in udid if c.isalnum() or c in "-_") or "phone")
    n = 0
    for i in ids:
        p = folder / (i.strip("/").replace("/", "_") + ".jpg")
        try:
            p.unlink()
            n += 1
        except OSError:
            pass
    return n


class ThumbService:
    """Owns its own connection to the phone on a background event loop; safe to call from any thread."""

    def __init__(self, connector, udid: str = "", loop: Optional[asyncio.AbstractEventLoop] = None,
                 log=lambda m: None):
        self.connector = connector
        self.log = log
        self._errors = 0
        self.cache = config_dir() / "thumbs" / ("".join(c for c in udid if c.isalnum() or c in "-_") or "phone")
        self.cache.mkdir(parents=True, exist_ok=True)
        if loop is None:  # own loop; the app passes its shared one (needed for the Wi-Fi tunnel)
            loop = asyncio.new_event_loop()
            threading.Thread(target=loop.run_forever, daemon=True).start()
        self._loop = loop
        self._session = None
        self._afc = None
        self._afc_cm = None
        self._lock: Optional[asyncio.Lock] = None
        self._sem: Optional[asyncio.Semaphore] = None

    def _file(self, item_id: str) -> Path:
        safe = item_id.strip("/").replace("/", "_")
        return self.cache / f"{safe}.jpg"

    def cached(self, item_id: str) -> Optional[Path]:
        p = self._file(item_id)
        return p if p.exists() and p.stat().st_size > 0 else None

    # ------------------------------------------------------------------ public, thread-safe
    def get_many(self, ids: list[str], timeout: float = 25) -> dict[str, Optional[str]]:
        out: dict[str, Optional[str]] = {}
        missing = []
        for i in ids:
            p = self.cached(i)
            if p:
                out[i] = p.as_uri()
            else:
                missing.append(i)
        if missing:
            fut: Future = asyncio.run_coroutine_threadsafe(self._fetch_many(missing), self._loop)
            try:
                got = fut.result(timeout)
            except Exception as e:
                got = {}
                self._note(f"batch of {len(missing)} gave up: {type(e).__name__}: {e}")
                asyncio.run_coroutine_threadsafe(self._disconnect(), self._loop)
            for i in missing:
                p = got.get(i)
                out[i] = p.as_uri() if p else None
        return out

    def close(self) -> None:
        asyncio.run_coroutine_threadsafe(self._disconnect(), self._loop)

    # ------------------------------------------------------------------ loop side
    async def _ensure(self):
        if self._lock is None:
            self._lock = asyncio.Lock()
            self._sem = asyncio.Semaphore(6)
        async with self._lock:
            if self._afc is None:
                self._session = await self.connector.thumb_session()
                self._afc_cm = self._session.afc()
                self._afc = await self._afc_cm.__aenter__()
            return self._afc

    async def _disconnect(self):
        try:
            if self._afc_cm is not None:
                await self._afc_cm.__aexit__(None, None, None)
            if self._session is not None:
                await self._session.close()
        except Exception:
            pass
        self._afc = self._afc_cm = self._session = None

    def _note(self, msg: str) -> None:
        self._errors += 1
        if self._errors <= 200:  # enough to diagnose, never a huge file
            self.log(msg)

    async def _fetch_many(self, ids: list[str]) -> dict[str, Optional[Path]]:
        try:
            afc = await self._ensure()
        except Exception as e:
            self._note(f"no connection for thumbnails: {type(e).__name__}: {e}")
            await self._disconnect()
            return {}
        result: dict[str, Optional[Path]] = {}

        async def one(i: str):
            async with self._sem:
                result[i] = await self._fetch(afc, i)

        try:
            await asyncio.gather(*(one(i) for i in ids))
        except Exception as e:
            self._note(f"connection lost while loading thumbnails: {type(e).__name__}: {e}")
            await self._disconnect()  # phone went away / cable changed; next request reconnects
            return result
        if ids and not any(result.get(i) for i in ids):
            # nothing at all came back: the connection is probably stale (e.g. the cable was swapped)
            await self._disconnect()
        return result

    async def _fetch(self, afc, item_id: str) -> Optional[Path]:
        folder = thumb_paths(item_id)

        async def timed(coro):
            try:
                return await asyncio.wait_for(coro, 10)
            except asyncio.TimeoutError:
                raise ConnectionError("no answer from the phone for 10 s") from None

        try:
            data = None
            try:
                data = await timed(afc.get_file_contents(f"{folder}/5005.JPG"))
            except Exception as e:
                if _is_disconnect(e):
                    raise
                first = e
            if data is None:  # other sizes / naming on some iOS versions
                try:
                    names = [n for n in await timed(afc.listdir(folder)) if n.upper().endswith(".JPG")]
                except Exception as e:
                    if _is_disconnect(e):
                        raise
                    self._note(f"{item_id}: no thumbnail ({type(first).__name__}: {first}; "
                               f"folder: {type(e).__name__}: {e})")
                    return None
                if not names:
                    self._note(f"{item_id}: thumbnail folder has no JPG")
                    return None
                data = await timed(afc.get_file_contents(f"{folder}/{sorted(names)[0]}"))
            if not data:
                return None
            p = self._file(item_id)
            p.write_bytes(data)
            return p
        except Exception as e:
            if _is_disconnect(e):
                raise
            self._note(f"{item_id}: {type(e).__name__}: {e}")
            return None


def _is_disconnect(e: BaseException) -> bool:
    return isinstance(e, (ConnectionError, EOFError)) or type(e).__name__ in ("ConnectionTerminatedError",
                                                                              "IncompleteReadError")
