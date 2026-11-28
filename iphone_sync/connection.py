"""Which iPhone, and how: every phone on the cable or (paired) on Wi-Fi is listed; the user picks one.

Without a choice: the first phone on the cable, else the first one on Wi-Fi. The same phone on both shows once,
as "cable" (much faster).
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Optional

from . import config
from .device import DeviceInfo, UsbConnector, is_connection_error, usbmux_available
from .wifi import WifiLink, WifiSession, ensure_wifi_pairing, find_on_wifi, paired_udids


class AutoConnector:
    def __init__(self, allow_wifi: bool = True, prefer: Optional[str] = None):
        self.usb = UsbConnector()
        self.link = WifiLink()
        self.allow_wifi = allow_wifi
        self.prefer = prefer  # UDID (or, from the CLI, part of a phone's name) chosen by the user
        self.last_via: Optional[str] = None
        self._wifi_seen: tuple[float, list] = (0.0, [])
        self._wifi_tried: set[str] = set()

    # ------------------------------------------------------------------ known phones (names for Wi-Fi)
    @staticmethod
    def _known() -> dict:
        return config.load().get("devices") or {}

    @staticmethod
    def _remember(info: DeviceInfo) -> None:
        if not info.udid or not info.name:
            return
        cfg = config.load()
        devices = dict(cfg.get("devices") or {})
        devices[info.udid] = {"name": info.name, "model": info.model, "ios": info.ios}
        cfg["devices"] = devices
        config.save(cfg)

    def _wifi_possible(self) -> bool:
        return self.allow_wifi and bool(paired_udids())

    async def _usb_serials(self) -> list[str]:
        return await self.usb.serials()

    async def _usb_present(self) -> bool:
        return bool(await self._usb_serials())

    async def _wifi_udids(self, fresh: bool = False) -> list[str]:
        """Paired phones advertising on the network (Bonjour, no connection; cached ~8 s)."""
        if not self._wifi_possible():
            return []
        t, found = self._wifi_seen
        if fresh or time.time() - t > 8:
            found = await find_on_wifi(timeout=3)
            if self.link.is_open and self.link.udid and self.link.udid not in found:
                found = found + [self.link.udid]  # an open tunnel may not re-advertise
            self._wifi_seen = (time.time(), found)
        return list(found)

    def _wifi_info(self, udid: str) -> DeviceInfo:
        if self.link.is_open and self.link.udid == udid:
            return self.link.device_info(self._known())
        k = self._known().get(udid, {})
        return DeviceInfo(name=k.get("name") or "iPhone", model=k.get("model", ""), ios=k.get("ios", ""),
                          udid=udid, via="wifi")

    def _resolve(self, available: list[DeviceInfo]) -> Optional[DeviceInfo]:
        """The phone to use: the user's choice if it is there, else the first one."""
        if self.prefer:
            want = self.prefer.lower()
            for d in available:
                if d.udid.lower() == want:
                    return d
            for d in available:  # CLI: --device "Ana"
                if want in (d.name or "").lower():
                    return d
            return None
        ready = [d for d in available if getattr(d, "state", "ready") == "ready"]
        return ready[0] if ready else (available[0] if available else None)

    # ------------------------------------------------------------------ listing (app status line / picker)
    async def list_devices(self, include_unavailable: bool = False) -> list[DeviceInfo]:
        """Phones ready to use: on the cable, then on Wi-Fi. With include_unavailable (the app's picker), also
        every phone paired for Wi-Fi that can't be used right now - locked, asleep or away - so the user sees
        it before pressing Import and knows what to do."""
        result: list[DeviceInfo] = []
        serials = await self._usb_serials()
        for s in serials:
            info = await self.usb.describe(s)
            info.via = "usb"
            result.append(info)
        for u in await self._wifi_udids():
            if u not in serials:
                result.append(self._wifi_info(u))
        if include_unavailable and self.allow_wifi:
            listed = {d.udid for d in result}
            on_network = set(await self._network_serials())
            for u in sorted(paired_udids()):
                if u in listed:
                    continue
                info = self._wifi_info(u)
                info.state = "locked" if u in on_network else "away"
                result.append(info)
        return result

    async def _network_serials(self) -> list[str]:
        return await self.usb.network_serials()

    async def probe(self) -> Optional[DeviceInfo]:
        return self._resolve(await self.list_devices())

    # ------------------------------------------------------------------ engine API
    async def prepare(self, eng) -> None:
        if usbmux_available():
            await self.usb.prepare(eng)
        elif self._wifi_possible():
            eng.emit("system", ok=True, message="The Apple service isn't running, so the cable can't be used now. "
                                                "Wi-Fi works without it.")
        else:
            await self.usb.prepare(eng)

    async def connect(self, eng):
        announced = False
        started = time.time()
        while True:
            eng.check_cancelled()
            serials = await self._usb_serials()
            usb = [DeviceInfo(name=self._known().get(s, {}).get("name", ""), model="", ios="", udid=s) for s in serials]
            target = self._resolve(usb) if (self.prefer or serials) else None
            if self.prefer is None and len(serials) > 1:
                names = ", ".join(d.name or d.udid[-6:] for d in usb)
                eng.emit("system", ok=False, message=f"{len(serials)} iPhones are connected ({names}). Using the "
                                                      "first one - choose another in the app, or with --device.")
            if target is not None:
                session = await self.usb.connect(eng, serial=target.udid)
                self.last_via = "usb"
                self._remember(session.info)
                if self.allow_wifi:
                    await self._setup_wifi(eng, session)
                return session

            if self._wifi_possible():  # no cable phone (or the chosen phone isn't on the cable): try Wi-Fi
                try:
                    wifi_target = None
                    if self.prefer:
                        cand = [self._wifi_info(u) for u in await self._wifi_udids(fresh=not announced)]
                        found = self._resolve(cand)
                        wifi_target = found.udid if found else None
                    if self.prefer is None or wifi_target:
                        rsd = await self.link.open(udid=wifi_target, bonjour_timeout=4)
                        if rsd is not None:
                            self.last_via = "wifi"
                            return WifiSession(self.link, self.link.device_info(self._known()))
                except Exception as e:
                    eng.log(f"Wi-Fi connection failed: {type(e).__name__}: {e}")
                    await self.link.close()

            if not announced:
                if self.prefer:
                    name = self._known().get(self.prefer, {}).get("name") or self.prefer
                    msg = f"Waiting for {name}: connect it with a cable, or keep it unlocked on the same Wi-Fi."
                elif self._wifi_possible():
                    msg = "Connect the iPhone with a cable, or keep it unlocked on the same Wi-Fi as this PC."
                else:
                    msg = "No iPhone found. Connect the cable and unlock the phone."
                eng.emit("device_wait", reason="no-device", message=msg)
                announced = True
            eng.emit("device_wait_tick", seconds=int(time.time() - started))
            await eng.sleep(2)

    async def _setup_wifi(self, eng, session) -> None:
        """Over a trusted cable, silently prepare Wi-Fi imports for next time (no prompt on the phone)."""
        udid = session.info.udid
        if udid in paired_udids():
            return
        try:
            major, minor = (int(x) for x in (session.info.ios.split(".") + ["0"])[:2])
        except ValueError:
            major, minor = 0, 0
        if (major, minor) < (17, 4):  # Apple's Wi-Fi tunnel exists from iOS 17.4
            eng.log(f"Wi-Fi import not available on iOS {session.info.ios} (needs 17.4+)")
            return
        try:
            if await ensure_wifi_pairing(session._lockdown):
                eng.emit("wifi_ready", name=session.info.name)
                eng.log("Wi-Fi pairing created")
        except Exception as e:
            eng.log(f"Wi-Fi pairing not created: {type(e).__name__}: {e}")

    async def setup_wifi_in_background(self) -> list[str]:
        """Called by the app every few seconds: any trusted phone on the cable that can't be reached over Wi-Fi
        yet gets its Wi-Fi pairing now (silent, no prompt) - no need to start an import first.
        Returns the names of phones that just became ready."""
        if not self.allow_wifi:
            return []
        ready = []
        try:
            paired = paired_udids()
            serials = await self._usb_serials()
            self._wifi_tried &= set(serials)  # unplugged and plugged in again = try again (also after Forget)
            for serial in serials:
                if serial in paired or serial in self._wifi_tried:
                    continue
                info = await self.usb.describe(serial)
                if serial not in self.usb._probe_cache:  # not trusted yet: try again on the next round
                    continue
                self._wifi_tried.add(serial)
                try:
                    major, minor = (int(x) for x in (info.ios.split(".") + ["0"])[:2])
                except ValueError:
                    major, minor = 0, 0
                if (major, minor) < (17, 4):
                    continue
                from pymobiledevice3.lockdown import create_using_usbmux

                ld = await asyncio.wait_for(create_using_usbmux(serial=serial, autopair=False), 10)
                try:
                    if await asyncio.wait_for(ensure_wifi_pairing(ld), 30):
                        self._remember(info)
                        ready.append(info.name)
                finally:
                    await ld.close()
        except Exception:
            pass
        return ready

    async def on_disconnect(self) -> None:
        if self.last_via == "wifi":
            await self.link.close()

    @staticmethod
    def is_connection_error(e: BaseException) -> bool:
        if isinstance(e, (asyncio.TimeoutError, ConnectionError, EOFError)):
            return True
        return is_connection_error(e)

    # ------------------------------------------------------------------ thumbnails
    async def thumb_session(self):
        chosen = await self.probe()
        if chosen is None:
            raise ConnectionError("iPhone not connected")
        if chosen.via == "usb":
            return await self.usb.thumb_session(serial=chosen.udid)
        rsd = await self.link.open(udid=chosen.udid, bonjour_timeout=4)
        if rsd is None:
            raise ConnectionError("iPhone not reachable over Wi-Fi")
        return WifiSession(self.link, self.link.device_info(self._known()))

    async def forget(self, udid: str) -> list[str]:
        """Remove everything this PC keeps about a phone: the Wi-Fi pairing, the cached pairing used over the
        cable, its name, and the copies of its Photos library and thumbnails. Returns what was removed.

        The phone itself still trusts this PC until "Reset Location & Privacy" on the iPhone; plugging it in
        again sets Wi-Fi up again (that is the user asking for it)."""
        import shutil

        from .utils import config_dir

        removed = []
        if self.link.is_open and self.link.udid == udid:
            await self.link.close()
        try:
            from pymobiledevice3.common import get_home_folder
            from pymobiledevice3.pair_records import iter_remote_pair_records_by_identifier

            for ident, path, _rec in list(iter_remote_pair_records_by_identifier()):
                if ident == udid:
                    Path(path).unlink(missing_ok=True)
                    removed.append("Wi-Fi pairing")
            local = get_home_folder() / f"{udid}.plist"
            if local.exists():
                local.unlink()
                removed.append("cable pairing copy")
        except Exception:
            pass
        cfg = config.load()
        devices = dict(cfg.get("devices") or {})
        if devices.pop(udid, None) is not None:
            cfg["devices"] = devices
            config.save(cfg)
            removed.append("name")
        safe = "".join(c for c in udid if c.isalnum() or c in "-_")
        for sub in ("library", "thumbs"):
            folder = config_dir() / sub / safe
            if safe and folder.exists():
                shutil.rmtree(folder, ignore_errors=True)
                removed.append("library copy" if sub == "library" else "thumbnails")
        self._wifi_tried.add(udid)  # don't silently pair it again while it's still on the cable
        self._wifi_seen = (0.0, [])
        if self.prefer == udid:
            self.prefer = None
        self.usb._probe_cache.pop(udid, None)
        return removed

    async def aclose(self) -> None:
        await self.link.close()


def default_connector(allow_wifi: bool = True) -> AutoConnector:
    return AutoConnector(allow_wifi=allow_wifi)
