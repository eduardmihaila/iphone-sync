"""Choosing between several iPhones (cable + Wi-Fi)."""
import asyncio

import iphone_sync.connection as C
from iphone_sync.device import DeviceInfo


class FakeEng:
    def __init__(self):
        self.events = []

    def emit(self, t, **d):
        self.events.append((t, d))

    def log(self, m):
        pass

    def check_cancelled(self):
        pass

    async def sleep(self, s):
        raise TimeoutError("would wait")


def make(usb=(), wifi=(), prefer=None, names=None):
    names = names or {}
    c = C.AutoConnector(allow_wifi=True, prefer=prefer)
    opened, connected = [], []

    async def serials():
        return sorted(usb)

    async def describe(s):
        return DeviceInfo(name=names.get(s, "iPhone"), model="iPhone 12", ios="27.2", udid=s)

    async def usb_connect(eng, serial=None):
        connected.append(serial)

        class S:
            info = DeviceInfo(name=names.get(serial, ""), model="", ios="27.2", udid=serial)
            _lockdown = None
        return S()

    async def wifi_udids(fresh=False):
        return list(wifi)

    async def link_open(udid=None, bonjour_timeout=4):
        opened.append(udid)
        c.link.rsd = object()
        c.link.udid = udid or wifi[0]
        return c.link.rsd

    c.usb.serials = serials
    c.usb.describe = describe
    c.usb.connect = usb_connect
    c._wifi_udids = wifi_udids
    c.link.open = link_open
    c._wifi_possible = lambda: bool(wifi)
    c._known = lambda: {u: {"name": n} for u, n in names.items()}
    c._remember = lambda info: None

    async def no_setup(eng, session):
        pass

    c._setup_wifi = no_setup
    return c, opened, connected


def test_lists_cable_and_wifi_once_each():
    c, *_ = make(usb=["A"], wifi=["A", "B"], names={"A": "Eduard's iPhone", "B": "Ana's iPhone"})
    devices = asyncio.run(c.list_devices())
    assert [(d.udid, d.via) for d in devices] == [("A", "usb"), ("B", "wifi")]


def test_default_is_first_cable_phone():
    c, opened, connected = make(usb=["B", "A"])
    asyncio.run(c.connect(FakeEng()))
    assert connected == ["A"] and not opened


def test_choose_second_cable_phone():
    c, opened, connected = make(usb=["A", "B"], prefer="B")
    asyncio.run(c.connect(FakeEng()))
    assert connected == ["B"]


def test_choose_wifi_phone_while_another_is_on_the_cable():
    c, opened, connected = make(usb=["A"], wifi=["B"], prefer="B")
    s = asyncio.run(c.connect(FakeEng()))
    assert opened == ["B"] and not connected and c.last_via == "wifi"


def test_choose_by_name_from_cli():
    c, opened, connected = make(usb=["A", "B"], names={"A": "Eduard's iPhone", "B": "Ana's iPhone"}, prefer="ana")
    asyncio.run(c.connect(FakeEng()))
    assert connected == ["B"]


def test_chosen_phone_missing_waits_instead_of_using_another():
    c, opened, connected = make(usb=["A"], wifi=[], prefer="B")
    eng = FakeEng()
    try:
        asyncio.run(c.connect(eng))
    except TimeoutError:
        pass
    assert not connected and not opened
    assert any(t == "device_wait" for t, _ in eng.events)


def test_wifi_pairing_happens_as_soon_as_a_trusted_phone_is_plugged_in(monkeypatch):
    c, *_ = make(usb=["G"], names={"G": "Ana's iPhone"})
    c._wifi_possible = lambda: False
    c.allow_wifi = True
    paired = set()
    monkeypatch.setattr(C, "paired_udids", lambda: set(paired))

    async def ensure(ld):
        paired.add("G")
        return True

    class LD:
        async def close(self):
            pass

    async def fake_usbmux(serial=None, autopair=False):
        return LD()

    monkeypatch.setattr(C, "ensure_wifi_pairing", ensure)
    import pymobiledevice3.lockdown as L
    monkeypatch.setattr(L, "create_using_usbmux", fake_usbmux)
    c.usb._probe_cache["G"] = DeviceInfo("Ana's iPhone", "iPhone 15", "27.1", "G")
    assert asyncio.run(c.setup_wifi_in_background()) == ["Ana's iPhone"]
    assert asyncio.run(c.setup_wifi_in_background()) == []  # once only


def test_untrusted_phone_is_not_paired_yet(monkeypatch):
    c, *_ = make(usb=["G"])
    monkeypatch.setattr(C, "paired_udids", lambda: set())
    called = []

    async def ensure(ld):
        called.append(1)
        return True

    monkeypatch.setattr(C, "ensure_wifi_pairing", ensure)
    assert asyncio.run(c.setup_wifi_in_background()) == [] and not called


def test_thumbnails_recover_after_stale_connection(tmp_path):
    """Cable swapped while the gallery is open: the first batch fails, the next one reconnects and works."""
    from iphone_sync.demo import DemoConnector, demo_phone
    from iphone_sync.thumbs import ThumbService

    phone = demo_phone()
    conn = DemoConnector(phone)
    real = conn.thumb_session
    calls = [0]

    class Dead:
        def afc(self):
            class Cm:
                async def __aenter__(self_):
                    class A:
                        async def get_file_contents(self, p):
                            raise ConnectionResetError("old cable")
                    return A()

                async def __aexit__(self_, *a):
                    pass
            return Cm()

        async def close(self):
            pass

    async def session():
        calls[0] += 1
        return Dead() if calls[0] == 1 else await real()

    conn.thumb_session = session
    logs = []
    t = ThumbService(conn, "demo-thumbs", log=logs.append)
    ids = [f.path if hasattr(f, "path") else f"/DCIM/{f.folder}/{f.name}" for f in phone.files[:3]]
    first = t.get_many(ids)
    assert not any(first.values()) and logs
    second = t.get_many(ids)
    assert all(second.values())


def test_picker_shows_paired_phones_that_are_locked_or_away(monkeypatch):
    """Before pressing Import, every phone that was ever paired shows up - with what to do if it isn't ready."""
    c, *_ = make(usb=["A"], wifi=[], names={"A": "Ana", "B": "Eduard", "C": "Old"})
    c.allow_wifi = True
    monkeypatch.setattr(C, "paired_udids", lambda: {"A", "B", "C"})

    async def network():
        return ["B"]  # the Apple service sees it on the Wi-Fi, but it's locked

    c._network_serials = network
    devices = asyncio.run(c.list_devices(include_unavailable=True))
    assert [(d.udid, d.via, d.state) for d in devices] == [("A", "usb", "ready"), ("B", "wifi", "locked"),
                                                           ("C", "wifi", "away")]
    # importing without a choice still uses a phone that is actually ready
    assert c._resolve(devices).udid == "A"
    # the import itself only ever sees ready phones
    assert [d.udid for d in asyncio.run(c.list_devices())] == ["A"]


def test_only_unavailable_phones_picks_none_ready_first():
    c, *_ = make(usb=[], wifi=[])
    devs = [DeviceInfo("B", "", "", "B", "wifi", "away"), DeviceInfo("C", "", "", "C", "wifi", "ready")]
    assert c._resolve(devs).udid == "C"


def test_forget_removes_pairing_name_and_caches(tmp_path, monkeypatch):
    import pymobiledevice3.common as common
    import pymobiledevice3.pair_records as pr
    from iphone_sync import config
    from iphone_sync.utils import config_dir

    home = tmp_path / "pmd3"
    home.mkdir()
    (home / "remote_AAA.plist").write_bytes(b"x")
    (home / "remote_BBB.plist").write_bytes(b"x")
    (home / "AAA.plist").write_bytes(b"x")
    monkeypatch.setattr(common, "get_home_folder", lambda: home)
    monkeypatch.setattr(pr, "iter_remote_pair_records_by_identifier",
                        lambda: [(p.stem.split("_", 1)[1], p, {}) for p in home.glob("remote_*.plist")])
    config.save({"devices": {"AAA": {"name": "Eduard"}, "BBB": {"name": "Ana"}}})
    for sub in ("library", "thumbs"):
        (config_dir() / sub / "AAA").mkdir(parents=True)
        (config_dir() / sub / "AAA" / "f").write_bytes(b"x")
    c = C.AutoConnector(allow_wifi=True, prefer="AAA")
    removed = asyncio.run(c.forget("AAA"))
    assert set(removed) == {"Wi-Fi pairing", "cable pairing copy", "name", "library copy", "thumbnails"}
    assert not (home / "remote_AAA.plist").exists() and (home / "remote_BBB.plist").exists()
    assert list(config.load()["devices"]) == ["BBB"]
    assert not (config_dir() / "library" / "AAA").exists() and c.prefer is None


# ---------------------------------------------------------------- first-run checklist (step 1: Apple Devices)
def _windows_pc(monkeypatch, *, service_up=False, state="missing", appx=False, winget=True):
    from iphone_sync import device

    monkeypatch.setattr(device.os, "name", "nt")
    monkeypatch.setattr(device, "usbmux_available", lambda: service_up)
    monkeypatch.setattr(device, "service_state", lambda: state)
    monkeypatch.setattr(device, "_apple_devices_installed", lambda: appx)
    monkeypatch.setattr(device.shutil, "which", lambda name: "winget.exe" if winget else None)
    return device


def test_setup_missing_apple_devices(monkeypatch):
    st = _windows_pc(monkeypatch).setup_status()
    assert st == {"windows": True, "apple_devices": False, "service": False, "winget": True}


def test_setup_installed_but_service_not_running(monkeypatch):
    st = _windows_pc(monkeypatch, state="stopped").setup_status()
    assert st["apple_devices"] and not st["service"]


def test_setup_ready_when_service_answers(monkeypatch):
    st = _windows_pc(monkeypatch, service_up=True).setup_status()
    assert st["apple_devices"] and st["service"]


def test_install_without_winget_points_to_the_store(monkeypatch):
    device = _windows_pc(monkeypatch, winget=False)
    ok, message, _ = device.install_apple_devices()
    assert not ok and device.APPLE_DEVICES_URL in message
