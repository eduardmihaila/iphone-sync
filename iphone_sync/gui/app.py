"""Desktop window (pywebview). The HTML UI lives in gui/web/index.html; this file is the bridge.

    python -m iphone_sync.gui [--demo]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import threading
import time
from collections import deque
from pathlib import Path

import webview

from .. import APP_NAME, __version__, config
from ..engine import Options, SyncEngine
from ..utils import open_path

WEB = Path(__file__).parent / "web" / "index.html"  # also valid inside a PyInstaller bundle


_logged: set = set()


def _log_once(msg: str) -> None:
    import logging

    if msg not in _logged and len(_logged) < 200:
        _logged.add(msg)
        logging.getLogger("iphone_sync.gui").warning(msg)


class Bridge:
    """Methods here are callable from JavaScript as window.pywebview.api.<name>(...)."""

    def __init__(self, demo: bool):
        self.demo = demo
        self.cfg = config.load()
        if demo:
            import tempfile

            self.cfg["dest"] = str(Path(tempfile.gettempdir()) / "iphone-sync-demo")
        self._window = None
        self._engine: SyncEngine | None = None
        self._thread: threading.Thread | None = None
        self._queue: deque = deque()
        self._lock = threading.Lock()
        self._asks: dict[int, list] = {}
        self._ask_id = 0
        self._last_report = ""
        self._connector = None
        self._thumbs = None
        self._udid = ""
        # One event loop for everything that talks to the phone: the Wi-Fi tunnel lives on the loop that opened it
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop.run_forever, daemon=True, name="device-loop").start()
        threading.Thread(target=self._pump, daemon=True).start()
        threading.Thread(target=self._watch_device, daemon=True).start()

    def attach(self, window) -> None:
        self._window = window

    # ---------------------------------------------------------------- called from JS
    def get_state(self) -> dict:
        return {"config": self.cfg, "version": __version__, "demo": self.demo, "running": self._running()}

    def choose_folder(self):
        if not self._window:
            return None
        result = self._window.create_file_dialog(webview.FOLDER_DIALOG, directory=self.cfg["dest"])
        if result:
            self.cfg["dest"] = result[0]
            self._save()
            return result[0]
        return None

    def save_settings(self, values: dict) -> dict:
        for k in ("parallel", "include_aae", "wifi"):
            if k in values:
                self.cfg[k] = values[k]
        if "wifi" in values and self._connector is not None and hasattr(self._connector, "allow_wifi"):
            self._connector.allow_wifi = bool(values["wifi"])
        self._save()
        return self.cfg

    def scan(self) -> bool:
        """Read the phone and send the gallery catalog; nothing is copied."""
        return self._start(Options(dest=self.cfg["dest"], parallel=self.cfg["parallel"], scan_only=True, catalog=True,
                                   include_aae=bool(self.cfg["include_aae"])))

    def start(self, selection=None, include_deleted: bool = False) -> bool:
        """Import. selection = list of gallery item ids, or None for everything new."""
        return self._start(Options(dest=self.cfg["dest"], parallel=self.cfg["parallel"],
                                   include_aae=bool(self.cfg["include_aae"]), include_deleted=bool(include_deleted),
                                   selection=set(selection) if selection is not None else None))

    def thumbs(self, ids: list) -> dict:
        """file:// URLs of gallery thumbnails (from the Photos app's own cache on the phone, cached on this PC)."""
        if self._thumbs is None:
            from ..thumbs import ThumbService

            self._thumbs = ThumbService(self._get_connector(), self._udid, loop=self._loop, log=self._thumb_log)
        return self._thumbs.get_many(list(ids))

    def _thumb_log(self, msg: str) -> None:
        """Why a thumbnail didn't load: _Reports/thumbnails.log in the destination folder."""
        from datetime import datetime

        try:
            folder = Path(self.cfg["dest"]) / "_Reports"
            folder.mkdir(parents=True, exist_ok=True)
            with open(folder / "thumbnails.log", "a", encoding="utf-8") as f:
                f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}\n")
        except OSError:
            pass

    def _get_connector(self):
        if self._connector is None:
            if self.demo:
                from ..demo import DemoConnector

                self._connector = DemoConnector(connect_delay=2.0)
            else:
                from ..connection import AutoConnector

                self._connector = AutoConnector(allow_wifi=bool(self.cfg.get("wifi", True)))
        return self._connector

    def _start(self, options: Options) -> bool:
        if self._running():
            return False
        self._engine = SyncEngine(options, connector=self._get_connector(), on_event=self._on_event,
                                  on_ask=self._on_ask)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return True

    def cancel(self) -> None:
        if self._engine:
            self._engine.request_cancel()
        with self._lock:
            for slot in self._asks.values():  # unblock any open question
                slot[1] = slot[2]
                slot[0].set()

    def answer(self, ask_id: int, value: bool) -> None:
        with self._lock:
            slot = self._asks.get(int(ask_id))
        if slot:
            slot[1] = bool(value)
            slot[0].set()

    # ---------------------------------------------------------------- first-run setup checklist
    def setup_status(self) -> dict:
        """Step 1 of the checklist: is Apple Devices installed and its service running?"""
        if self.demo:
            return {"windows": True, "apple_devices": True, "service": True, "winget": True}
        from ..device import setup_status

        try:
            return setup_status()
        except Exception as e:
            _log_once(f"setup check failed: {type(e).__name__}: {e}")
            return {"windows": True, "apple_devices": True, "service": True, "winget": True}

    def install_apple_devices(self) -> dict:
        """'Install for me': winget install from the Microsoft Store (takes a few minutes)."""
        from ..device import install_apple_devices

        ok, message, detail = install_apple_devices()
        if detail:
            _log_once(f"winget failed: {detail}")
        return {"ok": ok, "message": message}

    def open_apple_devices_store(self) -> None:
        from ..device import open_apple_devices_store

        open_apple_devices_store()

    def open_apple_devices_app(self) -> None:
        from ..device import open_apple_devices_app

        open_apple_devices_app()

    def open_folder(self) -> None:
        open_path(Path(self.cfg["dest"]))

    def open_report(self) -> None:
        if self._last_report:
            open_path(Path(self._last_report))

    # ---------------------------------------------------------------- engine side
    def _save(self) -> None:
        if not self.demo:
            config.save({k: self.cfg[k] for k in ("dest", "parallel", "include_aae", "wifi") if k in self.cfg})

    def _running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _run(self) -> None:
        summary = asyncio.run_coroutine_threadsafe(self._engine.run(), self._loop).result()
        self._last_report = summary.report
        self._on_event("finished", {})

    def _on_event(self, kind: str, data: dict) -> None:
        if kind == "device" and data.get("udid"):
            self._udid = data["udid"]
        if kind == "private_hidden":  # Hidden album: drop any cached thumbnail; never sent to the page
            from ..thumbs import purge

            purge(self._udid, data.get("ids", []))
            return
        with self._lock:
            self._queue.append((kind, data))

    async def _on_ask(self, key: str, question: str, default: bool) -> bool:
        ev = threading.Event()
        with self._lock:
            self._ask_id += 1
            ask_id = self._ask_id
            self._asks[ask_id] = slot = [ev, default, default]
        self._on_event("ask", {"id": ask_id, "key": key, "question": question, "default": default})
        await asyncio.to_thread(ev.wait)
        with self._lock:
            self._asks.pop(ask_id, None)
        return slot[1]

    def _watch_device(self) -> None:
        """Keep the list of reachable iPhones (cable + Wi-Fi) up to date - also during an import, so a phone
        that is plugged in or unlocked meanwhile shows up (it can be chosen once the import ends)."""
        last = "unset"
        while True:
            running = self._running()
            try:
                devices = asyncio.run_coroutine_threadsafe(self._list_devices(), self._loop).result(20)
            except Exception as e:
                _log_once(f"listing iPhones failed: {type(e).__name__}: {e}")
                devices = []
            c = self._get_connector()
            if not running and hasattr(c, "setup_wifi_in_background"):
                try:
                    for name in asyncio.run_coroutine_threadsafe(c.setup_wifi_in_background(),
                                                                 self._loop).result(60):
                        self._on_event("wifi_ready", {"name": name})
                except Exception:
                    pass
            if running and self._udid:
                selected = self._udid  # the phone being imported from
                if not any(d.udid == selected for d in devices):
                    selected = None
            else:
                chosen = self._chosen(devices)
                selected = chosen.udid if chosen else None
            payload = {"devices": [self._dev_dict(d) for d in devices], "selected": selected}
            key = json.dumps(payload, sort_keys=True)
            if key != last:
                last = key
                self._on_event("devices", payload)
            time.sleep(2.5)

    async def _list_devices(self):
        c = self._get_connector()
        if hasattr(c, "list_devices"):
            try:
                return await c.list_devices(include_unavailable=True)
            except TypeError:  # demo connector
                return await c.list_devices()
        info = await c.probe()
        return [info] if info else []

    def _chosen(self, devices):
        c = self._get_connector()
        if hasattr(c, "_resolve"):
            return c._resolve(devices)
        return devices[0] if devices else None

    @staticmethod
    def _dev_dict(d) -> dict:
        return {"udid": d.udid, "name": d.name, "model": d.model, "ios": d.ios, "via": getattr(d, "via", "usb"),
                "state": getattr(d, "state", "ready")}

    def save_diagnostics(self) -> dict:
        """Settings > 'Save a diagnostic report': what this PC sees of the iPhones, into _Reports/diagnose.txt."""
        from ..diagnose import report

        try:
            text = asyncio.run_coroutine_threadsafe(report(), self._loop).result(90)
        except Exception as e:
            text = f"The report could not be completed: {type(e).__name__}: {e}"
        try:
            folder = Path(self.cfg["dest"]) / "_Reports"
            folder.mkdir(parents=True, exist_ok=True)
            out = folder / "diagnose.txt"
            out.write_text(text, encoding="utf-8")
            open_path(out)
            return {"ok": True, "path": str(out)}
        except OSError as e:
            return {"ok": False, "path": "", "error": str(e)}

    def create_shortcuts(self) -> dict:
        """Settings > 'Add to Desktop and Start menu' (the .exe only)."""
        if sys.platform != "win32" or not getattr(sys, "frozen", False):
            return {"ok": False, "error": "Only available in iPhone Sync.exe."}
        import subprocess

        exe = sys.executable.replace("'", "''")
        script = (
            f"$exe = '{exe}'; $sh = New-Object -ComObject WScript.Shell; "
            "foreach ($dir in @([Environment]::GetFolderPath('Desktop'), "
            "(Join-Path $env:APPDATA 'Microsoft\\Windows\\Start Menu\\Programs'))) { "
            "$l = $sh.CreateShortcut((Join-Path $dir 'iPhone Sync.lnk')); $l.TargetPath = $exe; "
            "$l.WorkingDirectory = (Split-Path $exe); $l.IconLocation = $exe + ',0'; "
            "$l.Description = 'Copy photos and videos from an iPhone'; $l.Save() }"
        )
        r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
                           capture_output=True, text=True, timeout=30,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return {"ok": r.returncode == 0, "error": (r.stderr or "").strip()[-300:]}

    def forget_device(self, udid: str) -> dict:
        """'Forget this iPhone': remove its pairing, name and cached library/thumbnails from this PC."""
        if self._running() or not udid:
            return {"ok": False, "removed": []}
        c = self._get_connector()
        if not hasattr(c, "forget"):
            return {"ok": False, "removed": []}
        if self._thumbs is not None:
            self._thumbs.close()
            self._thumbs = None
        removed = asyncio.run_coroutine_threadsafe(c.forget(udid), self._loop).result(20)
        if self._udid == udid:
            self._udid = ""
        return {"ok": True, "removed": removed}

    def select_device(self, udid: str) -> bool:
        """The user picked a phone in the app. Gallery thumbnails follow it."""
        if self._running() and self._thread is not None:
            self._thread.join(5)  # the page asks right after "finished": give the import thread a moment to end
        if self._running():
            return False
        c = self._get_connector()
        if hasattr(c, "prefer"):
            c.prefer = udid or None
        if self._thumbs is not None:
            self._thumbs.close()
            self._thumbs = None
        self._udid = udid or ""
        return True

    def _pump(self) -> None:
        """Send events to the page ~12x per second; byte counters are merged so the UI never floods."""
        while True:
            time.sleep(0.08)
            with self._lock:
                if not self._queue:
                    continue
                batch = list(self._queue)
                self._queue.clear()
            out: list = []
            for kind, data in batch:
                if kind == "chunk":
                    if out and out[-1][0] == "chunks":
                        bucket = out[-1][1]
                    else:
                        bucket = {}
                        out.append(("chunks", bucket))
                    ch = str(data["channel"])
                    bucket[ch] = bucket.get(ch, 0) + data["bytes"]
                else:
                    out.append((kind, data))
            if self._window:
                try:
                    payload = json.dumps([{"type": k, "data": d} for k, d in out], default=str)
                    self._window.evaluate_js(f"window.app && window.app.onEvents({payload})")
                except Exception:
                    pass


def _log_to_file() -> None:
    """Problems that the app handles quietly (a phone that can't be listed, a failed Wi-Fi search) are written
    to _Reports/app.log in the destination folder, so they can be looked at later."""
    import logging

    try:
        folder = Path(config.load().get("dest") or ".") / "_Reports"
        folder.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(folder / "app.log", encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root = logging.getLogger("iphone_sync")
        root.addHandler(handler)
        root.setLevel(logging.INFO)
        root.info("=== iPhone Sync %s started (frozen=%s) ===", __version__, getattr(sys, "frozen", False))
    except Exception:
        pass


def _per_monitor_dpi() -> None:
    """Sharp and correctly sized on every monitor, also when the window moves to a second screen with another
    scale (125 %, 150 %...). pywebview only asks Windows for one DPI for the whole session; set the better mode
    first - Windows keeps the first setting, so pywebview's later call changes nothing."""
    if sys.platform != "win32":
        return
    import ctypes

    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # per monitor, v2
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per monitor (Windows 8.1)
        except Exception:
            pass


def _initial_size() -> tuple[int, int]:
    """A comfortable window for the main screen (in logical pixels), instead of one fixed size."""
    if sys.platform != "win32":
        return 1180, 780
    try:
        import ctypes

        u = ctypes.windll.user32
        scale = (u.GetDpiForSystem() or 96) / 96  # physical pixels per logical pixel on the main screen
        sw, sh = u.GetSystemMetrics(0) / scale, u.GetSystemMetrics(1) / scale
        return max(640, min(1360, int(sw * 0.8))), max(520, min(900, int(sh * 0.82)))
    except Exception:
        return 1180, 780


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="iphone-sync-gui")
    ap.add_argument("--demo", action="store_true", help="simulate an iPhone (no phone needed)")
    ap.add_argument("--debug", action="store_true", help="enable the web inspector")
    ap.add_argument("--diagnose", action="store_true", help="write diagnose.txt (what this PC sees) and exit")
    args = ap.parse_args(argv)
    if args.diagnose:
        from ..diagnose import main as diagnose

        diagnose()
        return 0
    _log_to_file()

    _per_monitor_dpi()
    bridge = Bridge(demo=args.demo)
    width, height = _initial_size()
    window = webview.create_window(APP_NAME + (" (demo)" if args.demo else ""), url=WEB.as_uri(), js_api=bridge,
                                   width=width, height=height, min_size=(640, 520), background_color="#F1F2F4")
    bridge.attach(window)

    def on_closing():
        bridge.cancel()
        if bridge._thumbs:
            bridge._thumbs.close()
        if bridge._connector is not None and hasattr(bridge._connector, "aclose"):
            try:
                asyncio.run_coroutine_threadsafe(bridge._connector.aclose(), bridge._loop).result(5)
            except Exception:
                pass

    window.events.closing += on_closing
    webview.start(debug=args.debug)
    return 0


if __name__ == "__main__":
    sys.exit(main())
