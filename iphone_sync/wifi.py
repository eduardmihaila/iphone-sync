"""Import over Wi-Fi through Apple's newer secure tunnel (iOS 17.4+), without administrator rights.

How it works:
  1. Once, over the cable: a "RemotePairing" record is created (no prompt on the phone - the cable is already
     trusted). It is stored by pymobiledevice3 in the user's profile.
  2. Over Wi-Fi: the phone advertises itself with Bonjour (_remotepairing._tcp). We open an encrypted tunnel to it.
     The tunnel's network stack runs inside this process (pure Python), so no virtual network adapter and no
     admin rights are needed. Through the tunnel, the same photo service (AFC) is available.

The classic Wi-Fi connection (the one iTunes used) still connects on recent iOS, but the photo service drops it,
which is why the tunnel is needed. Measured on an iPhone 12 / iOS 27: ~7.5 MB/s over Wi-Fi with 3 channels
(the cable gives ~31 MB/s).

Only one tunnel can exist per process (the userspace TCP/IP stack is process-wide), and it lives on the event
loop that opened it - so everything that talks to the phone over Wi-Fi must run on that same loop.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack, suppress
from typing import Optional

from .device import DeviceInfo

log = logging.getLogger(__name__)
_IRK_KEY = "peer_alt_irk"  # pymobiledevice3.remote.tunnel_service.PEER_ALT_IRK_KEY; records without it can't be found


_warned: set = set()


def _warn_once(msg: str) -> None:
    if msg not in _warned and len(_warned) < 100:
        _warned.add(msg)
        log.warning(msg, exc_info=True)


def paired_udids() -> set[str]:
    """Phones that can be reached over Wi-Fi from this PC (a RemotePairing record exists)."""
    try:
        from pymobiledevice3.pair_records import iter_remote_pair_records_by_identifier  # light: no tunnel code

        return {identifier for identifier, _p, record in iter_remote_pair_records_by_identifier()
                if record.get(_IRK_KEY)}
    except Exception as e:
        _warn_once(f"reading the Wi-Fi pairings failed: {type(e).__name__}: {e}")
        return set()


async def ensure_wifi_pairing(lockdown) -> bool:
    """Create the Wi-Fi pairing over an already-trusted cable connection. Silent; no prompt on the phone."""
    udid = lockdown.identifier
    if udid in paired_udids():
        return True
    from pymobiledevice3.exceptions import RemotePairingCompletedError
    from pymobiledevice3.remote.tunnel_service import RemotePairingLockdownService

    with suppress(Exception):
        await lockdown.set_enable_wifi_connections(True)
    svc = await RemotePairingLockdownService.create(lockdown)
    try:
        await svc.connect(autopair=True)
    except RemotePairingCompletedError:
        pass  # = pairing done; the phone closes this channel afterwards
    finally:
        with suppress(Exception):
            await svc.close()
    return udid in paired_udids()


async def find_on_wifi(timeout: float = 4.0) -> list[str]:
    """UDIDs of paired phones currently advertising on the local network (Bonjour only, no connection)."""
    try:
        from pymobiledevice3.bonjour import browse_remotepairing
        from pymobiledevice3.remote.tunnel_service import (_match_remote_pair_record,
                                                           iter_remote_pair_records_by_identifier)

        irks = {}
        for identifier, _p, record in iter_remote_pair_records_by_identifier():
            irk = record.get(_IRK_KEY)
            if irk:
                irks[identifier] = irk
        if not irks:
            return []
        found = []
        for answer in await browse_remotepairing(timeout=timeout):
            ident = _match_remote_pair_record(answer, irks)
            if ident and ident not in found:
                found.append(ident)
        return found
    except Exception as e:
        _warn_once(f"Wi-Fi search failed: {type(e).__name__}: {e}")
        return []


class WifiLink:
    """The (single) tunnel to the phone and its service directory (RSD)."""

    def __init__(self):
        self.rsd = None
        self.udid: Optional[str] = None
        self._stack: Optional[AsyncExitStack] = None
        self._watcher: Optional[asyncio.Task] = None
        self._lock: Optional[asyncio.Lock] = None
        self.name: Optional[str] = None

    @property
    def is_open(self) -> bool:
        return self.rsd is not None

    async def open(self, udid: Optional[str] = None, bonjour_timeout: float = 6.0):
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self.rsd is not None and (udid is None or udid == self.udid):
                return self.rsd
            await self._close_locked()
            import pymobiledevice3.remote.tunnel_service as ts
            from pymobiledevice3.remote.remote_service_discovery import RemoteServiceDiscoveryService
            from pymobiledevice3.remote.userspace_tunnel import UserspaceDialPlane

            services = await ts.get_remote_pairing_tunnel_services(bonjour_timeout=bonjour_timeout, udid=udid)
            if not services:
                return None
            stack = AsyncExitStack()
            try:
                for s in services:
                    stack.push_async_callback(s.close)
                provider = services[0]
                ts.USE_USERSPACE_TUNNEL = True
                result = await stack.enter_async_context(provider.start_tcp_tunnel())
                tun = result.client.tun
                tun.set_peer(result.address)
                dial = await stack.enter_async_context(UserspaceDialPlane(tun, result.address))
                rsd = RemoteServiceDiscoveryService((result.address, result.port), open_connection=dial.dial,
                                                    auxiliary_metadata=result.auxiliary_metadata)
                stack.push_async_callback(rsd.close)
                await rsd.connect()
            except BaseException:
                await stack.aclose()
                ts.USE_USERSPACE_TUNNEL = False
                raise
            self._stack, self.rsd, self.udid = stack, rsd, provider.remote_identifier
            self.name = None
            with suppress(Exception):
                self.name = await asyncio.wait_for(rsd.get_value(key="DeviceName"), 5)
            # If Wi-Fi drops, the tunnel's reads would wait forever: tear it down as soon as the transport closes,
            # which turns every pending read into a connection error (and the engine reconnects).
            self._watcher = asyncio.create_task(self._watch(result.client))
            return rsd

    async def _watch(self, client):
        with suppress(Exception, asyncio.CancelledError):
            await client.wait_closed()
            log.warning("Wi-Fi tunnel closed")
            await self.close()

    async def close(self):
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            await self._close_locked()

    async def _close_locked(self):
        watcher, self._watcher = self._watcher, None
        if watcher is not None and watcher is not asyncio.current_task():
            watcher.cancel()
        stack, self._stack = self._stack, None
        self.rsd = None
        if stack is not None:
            with suppress(Exception):
                await stack.aclose()
            import pymobiledevice3.remote.tunnel_service as ts

            ts.USE_USERSPACE_TUNNEL = False

    def device_info(self, known: dict) -> DeviceInfo:
        props = {}
        with suppress(Exception):
            props = (self.rsd.peer_info or {}).get("Properties", {})
        k = known.get(self.udid or "", {})
        return DeviceInfo(name=self.name or k.get("name") or "iPhone", model=k.get("model") or str(props.get("ProductType", "")),
                          ios=str(props.get("OSVersion") or k.get("ios") or ""), udid=self.udid or "", via="wifi")


class WifiSession:
    """Engine session over the tunnel. Each copy channel gets its own photo-service connection."""

    parallel_afc = True
    via = "wifi"

    def __init__(self, link: WifiLink, info: DeviceInfo):
        self.link = link
        self.info = info

    def afc(self):
        from pymobiledevice3.services.afc import AfcService

        if self.link.rsd is None:
            raise ConnectionError("Wi-Fi tunnel is closed")
        return AfcService(self.link.rsd)

    async def close(self) -> None:
        pass  # the tunnel stays open between runs; it is closed when Wi-Fi drops or the app exits
