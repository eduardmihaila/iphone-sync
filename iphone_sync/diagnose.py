"""What this PC sees of the iPhones, for troubleshooting. Read-only.

    iPhone Sync.exe --diagnose          (writes diagnose.txt next to the .exe)
    python -m iphone_sync.diagnose
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
import traceback
from pathlib import Path


async def report() -> str:
    lines: list[str] = []
    say = lines.append

    async def section(title, coro_fn):
        say(f"\n## {title}")
        try:
            await coro_fn()
        except Exception as e:
            say(f"FAILED: {type(e).__name__}: {e}")
            say(traceback.format_exc())

    from . import __version__, config
    from .device import _run, apply_pymobiledevice3_patches, service_state, usbmux_available
    from .utils import config_dir

    say(f"iPhone Sync {__version__}  {time.strftime('%Y-%m-%d %H:%M:%S')}  frozen={getattr(sys, 'frozen', False)}")
    say(f"python {sys.version.split()[0]}  exe={sys.executable}")
    say(f"settings folder: {config_dir()}  exists={config_dir().exists()}")
    say(f"Apple service: {service_state()}   port 27015 open: {usbmux_available()}")
    if os.name == "nt":
        _, out = _run(["powershell", "-NoProfile", "-Command",
                       "Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like '*VID_05AC*' } | "
                       "Format-Table -AutoSize Status,FriendlyName | Out-String -Width 200"])
        say("Apple USB devices Windows sees:\n" + (out.strip() or "(none)"))

    async def network():
        if os.name == "nt":
            _, out = _run(["powershell", "-NoProfile", "-Command",
                           "Get-NetAdapter | Where-Object Status -eq 'Up' | "
                           "Format-Table -AutoSize Name,InterfaceDescription,LinkSpeed | Out-String -Width 200"])
            say("network adapters that are up:\n" + out.strip())
            _, out = _run(["powershell", "-NoProfile", "-Command",
                           "Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -notlike '127.*' } | "
                           "Format-Table -AutoSize InterfaceAlias,IPAddress,PrefixLength | Out-String -Width 200"])
            say("IPv4 addresses:\n" + out.strip())
            code, out = _run(["tailscale", "status"], timeout=10)
            say("tailscale: " + ("not installed / not in PATH" if code == -1 else out.strip()[:600]))
        import ifaddr

        for a in ifaddr.get_adapters():
            ips = [ip.ip if isinstance(ip.ip, str) else ip.ip[0] for ip in a.ips]
            say(f"  {a.nice_name}: {', '.join(map(str, ips))}")

    async def pairing():

        from pymobiledevice3.common import get_home_folder

        home = get_home_folder()
        say(f"pairing folder: {home}")
        for p in sorted(home.glob("*.plist")):
            say(f"  {p.name}  {p.stat().st_size} bytes")
        from .wifi import paired_udids

        say(f"paired for Wi-Fi: {sorted(paired_udids())}")
        from pymobiledevice3.remote.tunnel_service import iter_remote_pair_records_by_identifier  # noqa: F401

    async def usbmux():
        from pymobiledevice3.usbmux import list_devices

        devs = await asyncio.wait_for(list_devices(), 15)
        say(f"{len(devs)} device(s)")
        for d in devs:
            say(f"  {d.serial}  {d.connection_type}")

    async def lockdown():
        from pymobiledevice3.lockdown import create_using_usbmux
        from pymobiledevice3.usbmux import list_devices

        apply_pymobiledevice3_patches()
        for d in await list_devices():
            if d.connection_type != "USB":
                continue
            try:
                ld = await asyncio.wait_for(create_using_usbmux(serial=d.serial, autopair=False), 10)
                say(f"  {d.serial}: {ld.all_values.get('DeviceName')} iOS {ld.product_version} paired={ld.paired}")
                await ld.close()
            except Exception as e:
                say(f"  {d.serial}: FAILED {type(e).__name__}: {e}")

    async def wifi():
        from .wifi import find_on_wifi

        say(f"seen on the network: {await find_on_wifi(timeout=5)}")
        from pymobiledevice3.bonjour import browse_remotepairing

        answers = await browse_remotepairing(timeout=4)
        say(f"raw Bonjour answers (_remotepairing): {len(answers)}")
        for a in answers:
            say(f"  {a}")
        try:
            from pymobiledevice3.bonjour import browse_mobdev2

            m = await browse_mobdev2(timeout=4)
            say(f"raw Bonjour answers (_apple-mobdev2, what the Apple service uses): {len(m)}")
        except Exception as e:
            say(f"_apple-mobdev2 browse: {type(e).__name__}: {e}")

    async def app_list():
        from .connection import AutoConnector

        c = AutoConnector(allow_wifi=True)
        for d in await c.list_devices(include_unavailable=True):
            say(f"  {d.name} | {d.via} | {d.state} | {d.udid}")
        say(f"known names: { {u: v.get('name') for u, v in c._known().items()} }")

    await section("network", network)
    await section("pairing on this PC", pairing)
    await section("usbmux (Apple service) devices", usbmux)
    await section("cable phones", lockdown)
    await section("Wi-Fi", wifi)
    await section("what the app's iPhone list shows", app_list)
    say(f"\nsettings: { {k: v for k, v in config.load().items() if k != 'devices'} }")
    return "\n".join(lines)


def main(out: Path | None = None) -> Path:
    if out is None:
        base = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path.cwd()
        out = base / "diagnose.txt"
    try:
        text = asyncio.run(report())
    except Exception:
        text = traceback.format_exc()
    out.write_text(text, encoding="utf-8")
    print(text)
    return out


if __name__ == "__main__":
    main()
