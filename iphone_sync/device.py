"""Talking to the iPhone: Windows Apple-service checks, pairing ("Trust") and the AFC session.

Everything here reports through the engine's event emitter, so the CLI and the GUI show the same steps.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from .engine import SyncEngine

APPLE_SERVICE = "Apple Mobile Device Service"
APPLE_DEVICES_STORE_ID = "9NP83LWLPZ9K"
APPLE_DEVICES_URL = "https://apps.microsoft.com/detail/9np83lwlpz9k"
APPLE_DEVICES_STORE_URI = f"ms-windows-store://pdp/?ProductId={APPLE_DEVICES_STORE_ID}"


@dataclass
class DeviceInfo:
    name: str
    model: str
    ios: str
    udid: str = ""
    via: str = "usb"  # usb | wifi
    state: str = "ready"  # ready | locked (on Wi-Fi, but locked/asleep) | away (paired, not seen right now)


class Session:
    """An open connection to one phone. `afc()` gives an async context manager exposing the AFC API."""

    def __init__(self, info: DeviceInfo, lockdown: Any):
        self.info = info
        self._lockdown = lockdown

    def afc(self):
        from pymobiledevice3.services.afc import AfcService

        # No escrow bag: on an iPhone 15 / iOS 18.1 it made the phone drop the connection.
        return AfcService(self._lockdown)

    async def close(self) -> None:
        try:
            await self._lockdown.close()
        except Exception:
            pass


# ----------------------------------------------------------------------
#  pymobiledevice3 + Windows "Apple Devices" compatibility
# ----------------------------------------------------------------------
_patched = False


_warned: set = set()


def _warn_once(msg: str) -> None:
    import logging

    if msg not in _warned and len(_warned) < 100:
        _warned.add(msg)
        logging.getLogger("iphone_sync.device").warning(msg, exc_info=True)


def apply_pymobiledevice3_patches() -> None:
    """Make pairing work with the Microsoft Store 'Apple Devices' service.

    1) That service refuses to store the pairing record created by pymobiledevice3 (SavePairRecord -> error 183).
       The record is already cached locally, so the refusal is ignored.
    2) The locally cached record is tried first, then the Apple service's one.
    """
    global _patched
    if _patched:
        return
    import pymobiledevice3.lockdown as lockdown
    from pymobiledevice3.exceptions import MuxException
    from pymobiledevice3.pair_records import get_local_pairing_record

    original_pref = lockdown.get_preferred_pair_record

    async def local_record_first(identifier, pairing_records_cache_folder, usbmux_address=None):
        try:
            r = get_local_pairing_record(identifier, pairing_records_cache_folder)
            if r is not None:
                return r
        except Exception:
            pass
        return await original_pref(identifier, pairing_records_cache_folder, usbmux_address=usbmux_address)

    lockdown.get_preferred_pair_record = local_record_first

    # The Windows service needs the plist-protocol client, which overrides save_pair_record - patch every class
    # that defines it. The record is already written to disk before the Apple service refuses it.
    for cls in (lockdown.UsbmuxLockdownClient, getattr(lockdown, "PlistUsbmuxLockdownClient", None)):
        if cls is None or "save_pair_record" not in cls.__dict__ or getattr(cls.save_pair_record, "_tolerant", False):
            continue

        def make(original):
            async def tolerant_save(self):
                try:
                    await original(self)
                except MuxException:
                    pass

            tolerant_save._tolerant = True
            return tolerant_save

        cls.save_pair_record = make(cls.__dict__["save_pair_record"])
    _patched = True


def is_connection_error(e: BaseException) -> bool:
    """True = the phone went away (reconnect and resume). False = a problem with this one file only."""
    from pymobiledevice3.exceptions import (AfcException, AfcFileNotFoundError, ConnectionTerminatedError,
                                            PyMobileDevice3Exception)

    if isinstance(e, AfcFileNotFoundError):
        return False
    if isinstance(e, (ConnectionTerminatedError, ConnectionError, asyncio.IncompleteReadError, EOFError, BrokenPipeError)):
        return True
    if isinstance(e, AfcException):
        return False
    return isinstance(e, (PyMobileDevice3Exception, OSError))


def is_phone_locked_error(e: BaseException) -> bool:
    """Over the Wi-Fi tunnel a locked iPhone refuses the photo folders (AFC status NO_RESOURCES)."""
    from pymobiledevice3.exceptions import AfcException

    return isinstance(e, AfcException) and int(getattr(e, "status", -1) or -1) == 3


# ----------------------------------------------------------------------
#  Windows: Apple Mobile Device Service (usbmuxd)
# ----------------------------------------------------------------------
def usbmux_available() -> bool:
    """On Windows the Apple service (usbmuxd) listens on 127.0.0.1:27015."""
    if os.name != "nt":
        return True
    try:
        with socket.create_connection(("127.0.0.1", 27015), timeout=1.5):
            return True
    except OSError:
        return False


def _run(cmd: list, timeout: int = 30) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except Exception as e:
        return -1, str(e)


def service_state() -> str:
    """'running' / 'stopped' / 'missing'"""
    code, out = _run(["sc", "query", APPLE_SERVICE])
    if code != 0 or "1060" in out:
        return "missing"
    return "running" if "RUNNING" in out.upper() else "stopped"


def _apple_devices_installed() -> bool:
    for pattern in ("*AppleDevices*", "*iTunes*"):
        _, out = _run(["powershell", "-NoProfile", "-Command",
                       f"Get-AppxPackage -Name '{pattern}' | Select-Object -ExpandProperty Name"])
        if out.strip():
            return True
    return False


# ----------------------------------------------------------------------
#  First-run setup: shown as a checklist in the app before any iPhone is connected
# ----------------------------------------------------------------------
def setup_status() -> dict:
    """What this PC still needs before an iPhone can be seen over the cable.

    apple_devices: the Apple Devices app (or iTunes) is installed - it brings Apple's USB driver and service.
    service: the Apple service is answering, so a plugged-in iPhone can be reached.
    """
    if os.name != "nt" or usbmux_available():
        return {"windows": os.name == "nt", "apple_devices": True, "service": True, "winget": True}
    installed = service_state() != "missing" or _apple_devices_installed()
    return {"windows": True, "apple_devices": installed, "service": False, "winget": shutil.which("winget") is not None}


def install_apple_devices() -> tuple[bool, str, str]:
    """Install Apple Devices from the Microsoft Store with winget. Returns (ok, message for the user, log detail)."""
    if shutil.which("winget") is None:
        return False, f"winget is not available. Install 'Apple Devices' from the Microsoft Store: {APPLE_DEVICES_URL}", ""
    code, out = _run(["winget", "install", "--id", APPLE_DEVICES_STORE_ID, "--source", "msstore",
                      "--accept-package-agreements", "--accept-source-agreements", "--silent"], 900)
    if code == 0 or _apple_devices_installed():
        return True, "Apple Devices installed.", ""
    return False, f"Automatic install failed. Install it from the Microsoft Store: {APPLE_DEVICES_URL}", out[-500:]


def open_apple_devices_store() -> None:
    """Open the Apple Devices page in the Microsoft Store app (the website if the Store can't be opened)."""
    try:
        os.startfile(APPLE_DEVICES_STORE_URI)  # type: ignore[attr-defined]  # Windows only
    except Exception:
        import webbrowser

        webbrowser.open(APPLE_DEVICES_URL)


def open_apple_devices_app() -> None:
    """Start the Apple Devices app; opening it once starts the Apple service."""
    _run(["powershell", "-NoProfile", "-Command",
          "$p = Get-AppxPackage -Name '*AppleDevices*' | Select-Object -First 1; "
          "if ($p) { $id = (Get-AppxPackageManifest $p).Package.Applications.Application.Id | Select-Object -First 1; "
          "Start-Process (\"shell:AppsFolder\\\" + $p.PackageFamilyName + \"!\" + $id) }"])


class UsbConnector:
    """Real connector: prepares Windows, then waits for a trusted iPhone on USB."""

    def __init__(self):
        self._probe_cache: dict[str, DeviceInfo] = {}

    async def prepare(self, eng: "SyncEngine") -> None:
        apply_pymobiledevice3_patches()
        if usbmux_available():
            eng.emit("system", ok=True, message="Apple device service is running.")
            return

        eng.emit("system", ok=False, message="The Apple device service is not running - it is needed to talk to the iPhone.")
        state = service_state()
        if state == "stopped" and await self._start_service(eng):
            eng.emit("system", ok=True, message="Apple device service started.")
            return

        if state == "missing" and not _apple_devices_installed():
            if await eng.ask("install_apple_devices",
                             "The 'Apple Devices' app is missing. It contains the Apple USB drivers and service. "
                             "Install it now from the Microsoft Store?", default=True):
                await self._install_apple_devices(eng)

        if not usbmux_available():
            eng.emit("system", ok=False, message="Opening the Apple Devices app (it starts the Apple service)...")
            open_apple_devices_app()
            if service_state() == "stopped":
                await self._start_service(eng)

        announced = False
        while not usbmux_available():
            eng.check_cancelled()
            if not announced:
                eng.emit("system", ok=False, waiting=True,
                         message="Waiting for the Apple service... If nothing happens, open 'Apple Devices' from the "
                                 "Start menu, connect the phone and leave the app open.")
                announced = True
            await eng.sleep(3)
        eng.emit("system", ok=True, message="Apple device service is running.")

    async def _start_service(self, eng: "SyncEngine") -> bool:
        eng.emit("system", ok=False, message=f"Starting '{APPLE_SERVICE}'...")
        await asyncio.to_thread(_run, ["sc", "config", APPLE_SERVICE, "start=", "auto"])
        code, _ = await asyncio.to_thread(_run, ["sc", "start", APPLE_SERVICE])
        if code != 0 and service_state() != "running":
            eng.emit("system", ok=False, message="Administrator rights needed: confirm the Windows (UAC) prompt.")
            ps = (f"Start-Process -FilePath sc.exe -ArgumentList 'config \"{APPLE_SERVICE}\" start= auto' -Verb RunAs -Wait; "
                  f"Start-Process -FilePath sc.exe -ArgumentList 'start \"{APPLE_SERVICE}\"' -Verb RunAs -Wait")
            await asyncio.to_thread(_run, ["powershell", "-NoProfile", "-Command", ps], 120)
        for _ in range(10):
            if usbmux_available():
                return True
            await eng.sleep(1)
        return False

    async def _install_apple_devices(self, eng: "SyncEngine") -> bool:
        eng.emit("system", ok=False, message="Installing 'Apple Devices' from the Microsoft Store (a few minutes)...")
        ok, message, detail = await asyncio.to_thread(install_apple_devices)
        if detail:
            eng.log(f"winget failed: {detail}")
        eng.emit("system", ok=ok, message=message)
        return ok

    async def describe(self, serial: str) -> DeviceInfo:
        """Name/model/iOS of a plugged-in phone, without pairing or prompts (cached once trusted)."""
        cached = self._probe_cache.get(serial)
        if cached:
            return cached
        from pymobiledevice3.lockdown import create_using_usbmux

        apply_pymobiledevice3_patches()
        info = DeviceInfo(name="iPhone", model="", ios="", udid=serial)
        try:
            ld = await asyncio.wait_for(create_using_usbmux(serial=serial, autopair=False), 5)
            v = ld.all_values
            info = DeviceInfo(name=v.get("DeviceName") or "iPhone", model=str(ld.display_name or v.get("ProductType", "")),
                              ios=str(ld.product_version or ""), udid=serial)
            await ld.close()
            if v.get("DeviceName"):
                self._probe_cache[serial] = info  # full details only once trusted; retry until then
        except Exception:
            pass
        return info

    async def serials(self) -> list[str]:
        if not usbmux_available():
            return []
        try:
            from pymobiledevice3.usbmux import list_devices

            return sorted({d.serial for d in await list_devices() if d.connection_type == "USB"})
        except Exception as e:
            _warn_once(f"listing cable iPhones failed: {type(e).__name__}: {e}")
            return []

    async def network_serials(self) -> list[str]:
        """Phones the Apple service sees over Wi-Fi ("Show this iPhone when on Wi-Fi"). It sees them even while
        they are locked - but importing over Wi-Fi still needs them unlocked."""
        if not usbmux_available():
            return []
        try:
            from pymobiledevice3.usbmux import list_devices

            return sorted({d.serial for d in await list_devices() if d.connection_type != "USB"})
        except Exception:
            return []

    async def probe(self) -> "DeviceInfo | None":
        """Is an iPhone plugged in right now? (the first one)"""
        serials = await self.serials()
        return await self.describe(serials[0]) if serials else None

    async def thumb_session(self, serial: str = None) -> Session:
        """A quiet extra connection for gallery thumbnails (the phone is already paired by then)."""
        from pymobiledevice3.lockdown import create_using_usbmux

        apply_pymobiledevice3_patches()
        ld = await create_using_usbmux(serial=serial, autopair=False)
        return Session(DeviceInfo(name="", model="", ios=str(ld.product_version), udid=str(ld.identifier or "")), ld)

    async def connect(self, eng: "SyncEngine", serial: str = None) -> Session:
        from pymobiledevice3.exceptions import (NotTrustedError, PairingDialogResponsePendingError, PairingError,
                                                PasswordRequiredError, UserDeniedPairingError)
        from pymobiledevice3.lockdown import create_using_usbmux

        apply_pymobiledevice3_patches()
        last = None
        started = time.time()

        def wait(reason: str, message: str):
            nonlocal last
            if reason != last:
                eng.emit("device_wait", reason=reason, message=message)
                last = reason

        while True:
            eng.check_cancelled()
            if not usbmux_available():
                wait("service", "The Apple service stopped - trying to restart it...")
                if os.name == "nt" and service_state() == "stopped":
                    await self._start_service(eng)
                await eng.sleep(3)
                continue
            try:
                ld = await create_using_usbmux(serial=serial, autopair=True, pair_timeout=60)
                name = ld.all_values.get("DeviceName") or "iPhone"
                model = ld.display_name or ld.all_values.get("ProductType", "")
                return Session(DeviceInfo(name=name, model=str(model), ios=str(ld.product_version),
                                          udid=str(ld.identifier or "")), ld)
            except PasswordRequiredError:
                wait("locked", "The iPhone is locked. Unlock it and keep the screen on - the 'Trust' prompt appears next.")
            except PairingDialogResponsePendingError:
                wait("trust", "Tap 'Trust This Computer' on the iPhone and enter your passcode.")
            except UserDeniedPairingError:
                wait("denied", "'Don't Trust' was tapped. Unplug the cable, plug it back in and tap 'Trust'.")
            except (NotTrustedError, PairingError) as e:
                wait("pair-" + type(e).__name__,
                     "The iPhone doesn't trust this PC yet. Unlock it - the 'Trust' prompt is repeated automatically.")
            except Exception as e:
                detail = f"{type(e).__name__}: {e}"
                wait("no-device", "No iPhone found. Connect the cable and unlock the phone.")
                eng.log(f"Connect failed: {detail}")
            eng.emit("device_wait_tick", seconds=int(time.time() - started))
            await eng.sleep(3)
