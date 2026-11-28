import pytest
import asyncio
from datetime import date, datetime

from iphone_sync.archive import Archive
from iphone_sync.demo import DemoConnector, FakeFile, FakePhone, demo_phone
from iphone_sync.engine import Filter, Options, SyncEngine
from iphone_sync.library import group_files


def phone():
    files = []
    for i in range(1, 9):
        files.append(FakeFile("100APPLE", f"IMG_{i:04d}.HEIC", 40_000 + i, datetime(2025, 1, i, 12), seed=i))
    files.append(FakeFile("100APPLE", "IMG_0001.MOV", 90_000, datetime(2025, 1, 1, 12), seed=101))  # Live Photo
    files.append(FakeFile("100APPLE", "IMG_E0002.HEIC", 20_000, datetime(2025, 1, 2, 12), seed=102))  # edited copy
    files.append(FakeFile("100APPLE", "IMG_0009.MOV", 300_000, datetime(2025, 2, 1, 12), seed=103))  # a video
    return FakePhone(files=files, favorites={"IMG_0003.HEIC"}, trashed={"IMG_0008.HEIC"},
                     albums={"Lisbon": {"IMG_0004.HEIC", "IMG_0005.HEIC"}})


def run(dest, p, **opts):
    ev = []
    eng = SyncEngine(Options(dest=dest, **opts), connector=DemoConnector(p), on_event=lambda t, d: ev.append((t, d)))
    return asyncio.run(eng.run()), ev


def saved(dest):
    return sorted(x.name.split("_", 2)[2] for x in dest.iterdir() if x.is_file() and not x.name.startswith("."))


def test_grouping_live_and_edit():
    s, ev = run_catalog()
    items = {i["name"]: i for i in ev}
    assert items["IMG_0001.HEIC"]["live"] and items["IMG_0001.HEIC"]["files"] == ["IMG_0001.HEIC", "IMG_0001.MOV"]
    assert items["IMG_0002.HEIC"]["edited"] and "IMG_E0002.HEIC" in items["IMG_0002.HEIC"]["files"]
    assert items["IMG_0009.MOV"]["kind"] == "video" and not items["IMG_0009.MOV"]["live"]


def run_catalog(tmp=None):
    import tempfile
    from pathlib import Path
    d = Path(tempfile.mkdtemp())
    s, ev = run(d, phone(), scan_only=True, catalog=True)
    cat = dict(ev)["catalog"]
    return s, cat["items"]


def test_catalog_has_library_info():
    s, items = run_catalog()
    by = {i["name"]: i for i in items}
    assert by["IMG_0003.HEIC"]["favorite"]
    assert by["IMG_0004.HEIC"]["albums"] == ["Lisbon"]
    assert by["IMG_0008.HEIC"]["state"] == "deleted"
    assert by["IMG_0001.HEIC"]["state"] == "new"
    assert s.verdict == "scan_only" and s.imported == 0


def test_recently_deleted_skipped_by_default(tmp_path):
    s, _ = run(tmp_path, phone())
    assert "IMG_0008.HEIC" not in saved(tmp_path)
    assert s.deleted_skipped == 1 and s.verdict == "safe" and "Recently Deleted" in s.verdict_text
    assert "RECENTLY_DELETED" in open(s.report, encoding="utf-8-sig").read()


def test_include_deleted(tmp_path):
    s, _ = run(tmp_path, phone(), include_deleted=True)
    assert "IMG_0008.HEIC" in saved(tmp_path) and s.deleted_skipped == 0


def test_selection_imports_only_chosen_items_with_companions(tmp_path):
    s, _ = run(tmp_path, phone(), selection={"/DCIM/100APPLE/IMG_0001.HEIC", "/DCIM/100APPLE/IMG_0002.HEIC"})
    assert saved(tmp_path) == ["IMG_0001.HEIC", "IMG_0001.MOV", "IMG_0002.HEIC", "IMG_E0002.HEIC"]
    assert s.verdict == "partial" and s.excluded == 6  # 0003-0007 + 0009.MOV (0008 is in Recently Deleted, counted apart)
    report = open(s.report, encoding="utf-8-sig").read()
    assert "NOT_SELECTED" in report


def test_second_import_after_partial(tmp_path):
    run(tmp_path, phone(), selection={"/DCIM/100APPLE/IMG_0001.HEIC"})
    s, _ = run(tmp_path, phone())
    assert s.imported == 8 and s.verdict == "safe"  # everything except the already imported item and the deleted one


def test_filters(tmp_path):
    s, _ = run(tmp_path / "fav", phone(), filter=Filter(favorites=True))
    assert saved(tmp_path / "fav") == ["IMG_0003.HEIC"]
    s, _ = run(tmp_path / "alb", phone(), filter=Filter(album="lisbon"))
    assert saved(tmp_path / "alb") == ["IMG_0004.HEIC", "IMG_0005.HEIC"]
    s, _ = run(tmp_path / "vid", phone(), filter=Filter(kinds={"video"}))
    assert saved(tmp_path / "vid") == ["IMG_0009.MOV"]
    s, _ = run(tmp_path / "jan", phone(), filter=Filter(since=date(2025, 1, 3), until=date(2025, 1, 4)))
    assert saved(tmp_path / "jan") == ["IMG_0003.HEIC", "IMG_0004.HEIC"]


def test_phone_hash_recognises_renamed_files(tmp_path):
    p = phone()
    f = p.files[2]  # IMG_0003.HEIC, already on the PC under another name (e.g. imported with another tool)
    (tmp_path / "holiday-photo-renamed.heic").write_bytes(f.content(0, f.size))
    s, ev = run(tmp_path, p)
    assert s.already_by_hash == 1
    names = [d["name"] for t, d in ev if t == "file_done"]
    assert "IMG_0003.HEIC" not in names  # never downloaded
    assert any(t == "indexing" for t, _ in ev)
    # second run: index already built, nothing to re-hash
    s2, ev2 = run(tmp_path, p)
    assert not any(t == "indexing" for t, _ in ev2) and s2.imported == 0


def test_imported_files_get_sha1(tmp_path):
    run(tmp_path, phone())
    a = Archive(tmp_path)
    assert not a.unindexed() and len(a.sha1) == 10


def test_without_library_it_asks_first(tmp_path):
    """No Photos library = hidden photos can't be recognised: stop unless the user says continue."""
    p = phone()
    p.with_library = False
    s, _ = run(tmp_path / "no", p)
    assert s.imported == 0 and s.cancelled
    asked = []

    async def yes(key, question, default):
        asked.append(key)
        return True

    p2 = phone()
    p2.with_library = False
    eng = SyncEngine(Options(dest=tmp_path / "yes"), connector=DemoConnector(p2), on_ask=yes)
    s = asyncio.run(eng.run())
    assert asked == ["no_library"] and s.imported == 11 and s.verdict == "safe"


def test_hidden_album_is_never_touched(tmp_path):
    p = phone()
    p.hidden = {"IMG_0001.HEIC"}  # a Live Photo: its .MOV must stay out too
    hashed = []
    from iphone_sync import demo
    orig = demo.FakeAfc.get_file_hash

    async def spy(self, path):
        hashed.append(path)
        return await orig(self, path)

    demo.FakeAfc.get_file_hash = spy
    try:
        (tmp_path / "2020-01-01_00-00-00_x.bin").write_bytes(b"something already in the folder")  # forces the phone-hash check
        s, ev = run(tmp_path, p, catalog=True)
    finally:
        demo.FakeAfc.get_file_hash = orig
    names = saved(tmp_path)
    assert "IMG_0001.HEIC" not in names and "IMG_0001.MOV" not in names
    cat = [i["name"] for i in dict(ev)["catalog"]["items"]]
    assert "IMG_0001.HEIC" not in cat
    mosaic = [i["name"] for i in dict(ev)["files"]["items"]]
    assert "IMG_0001.HEIC" not in mosaic and "IMG_0001.MOV" not in mosaic
    assert not any("IMG_0001" in h for h in hashed)
    report = open(s.report, encoding="utf-8-sig").read()
    assert "IMG_0001" not in report
    assert s.hidden_skipped == 2 and s.verdict == "safe" and "Hidden album" in s.verdict_text
    private = [d for t, d in ev if t == "private_hidden"]
    assert private and set(private[0]["ids"]) == {"/DCIM/100APPLE/IMG_0001.HEIC", "/DCIM/100APPLE/IMG_0001.MOV"}


def test_hidden_thumbnails_are_purged(tmp_path):
    from iphone_sync.thumbs import ThumbService, purge
    p = demo_phone(count=40, speed=0)
    ts = ThumbService(DemoConnector(p), "DEMO")
    i = f"/DCIM/{p.files[0].folder}/{p.files[0].name}"
    ts.get_many([i])
    assert ts.cached(i)
    assert purge("DEMO", [i]) == 1 and not ts.cached(i)


def test_thumbnails(tmp_path):
    from iphone_sync.thumbs import ThumbService
    p = demo_phone(count=20, speed=0)
    ts = ThumbService(DemoConnector(p), "DEMO")
    ids = [f"/DCIM/{f.folder}/{f.name}" for f in p.files[:5]]
    got = ts.get_many(ids)
    assert all(v and v.startswith("file:") for v in got.values())
    assert ts.get_many(ids) == got  # second time from the cache


def test_wifi_style_session_one_connection_per_channel(tmp_path):
    """Over Wi-Fi each copy channel opens its own photo-service connection."""
    from iphone_sync import demo

    opened = []

    class CountingAfc(demo.FakeAfc):
        async def __aenter__(self):
            opened.append(self)
            return self

    class WifiLikeSession(demo._Session):
        parallel_afc = True

        def afc(self):
            return CountingAfc(self.phone)

    class Conn(DemoConnector):
        async def connect(self, eng):
            return WifiLikeSession(self.phone)

    p = phone()
    eng = SyncEngine(Options(dest=tmp_path, parallel=3), connector=Conn(p))
    s = asyncio.run(eng.run())
    assert s.imported == 10 and s.verdict == "safe"
    assert len(opened) == 3  # the scan connection + 2 extra channels


def test_read_timeout_counts_as_disconnect(tmp_path, monkeypatch):
    import iphone_sync.engine as E
    from iphone_sync import demo

    monkeypatch.setattr(E, "READ_TIMEOUT", 0.2)
    p = phone()
    stalled = {"done": False}
    orig = demo.FakeAfc.fread

    async def slow(self, handle, n):
        if not stalled["done"]:
            stalled["done"] = True
            await asyncio.sleep(5)  # Wi-Fi gone: no data, no error
        return await orig(self, handle, n)

    monkeypatch.setattr(demo.FakeAfc, "fread", slow)
    s, _ = run(tmp_path, p)
    assert s.disconnects == 1 and s.imported == 10 and s.verdict == "safe"


def test_locked_phone_waits_instead_of_failing(tmp_path, monkeypatch):
    """Over Wi-Fi a locked iPhone answers NO_RESOURCES: wait for the unlock, don't stop the import."""
    from pymobiledevice3.exceptions import AfcException
    from iphone_sync import demo

    calls = {"n": 0}
    orig = demo.FakeAfc.listdir

    async def listdir(self, path):
        if path == "/DCIM" and calls["n"] < 2:
            calls["n"] += 1
            raise AfcException("Opcode: READ_DIR failed with status: 3", 3, "/DCIM")
        return await orig(self, path)

    monkeypatch.setattr(demo.FakeAfc, "listdir", listdir)
    import iphone_sync.engine as E

    async def fast_sleep(self, seconds):
        self.check_cancelled()

    monkeypatch.setattr(E.SyncEngine, "sleep", fast_sleep)
    s, ev = run(tmp_path, phone())
    assert s.imported == 10 and s.verdict == "safe"
    assert sum(1 for t, d in ev if t == "device_wait" and d["reason"] == "locked") == 2


def test_photos_library_copies_only_what_changed(tmp_path):
    """The small WAL changes all the time; the 100+ MB main file must not be copied again because of it."""
    import sqlite3
    from iphone_sync.library import load_library

    db_path = tmp_path / "src.sqlite"
    db = sqlite3.connect(db_path)
    db.executescript("CREATE TABLE ZASSET(Z_PK INTEGER PRIMARY KEY, ZDIRECTORY, ZFILENAME, ZHIDDEN);"
                     "INSERT INTO ZASSET VALUES(1,'DCIM/100APPLE','IMG_1.HEIC',0);")
    db.commit()
    db.close()
    files = {"Photos.sqlite": [db_path.read_bytes(), "t1"], "Photos.sqlite-wal": [b"", "w1"]}
    copied = []

    class Afc:
        async def exists(self, p):
            return p.split("/")[-1] in files

        async def stat(self, p):
            data, mtime = files[p.split("/")[-1]]
            return {"st_size": len(data), "st_mtime": mtime}

        async def get_file_contents(self, p):
            copied.append(p.split("/")[-1])
            return files[p.split("/")[-1]][0]

    cache = tmp_path / "cache"
    assert asyncio.run(load_library(Afc(), cache)) is not None
    assert sorted(copied) == ["Photos.sqlite", "Photos.sqlite-wal"]
    copied.clear()
    files["Photos.sqlite-wal"][1] = "w2"  # the phone was used: only the WAL changed
    lib = asyncio.run(load_library(Afc(), cache))
    assert copied == ["Photos.sqlite-wal"] and lib.meta("/DCIM/100APPLE/IMG_1.HEIC") is not None
    copied.clear()
    asyncio.run(load_library(Afc(), cache))
    assert copied == []  # nothing changed: nothing copied


def test_unreadable_folder_is_skipped_not_fatal(tmp_path, monkeypatch):
    from pymobiledevice3.exceptions import AfcException
    from iphone_sync import demo

    p = phone()
    p.files.append(FakeFile("101APPLE", "IMG_0100.HEIC", 1000, datetime(2025, 3, 1), seed=777))
    orig = demo.FakeAfc.listdir

    async def listdir(self, path):
        if path == "/DCIM/101APPLE":
            raise AfcException("Opcode: READ_DIR failed with status: 3", 3, path)
        return await orig(self, path)

    monkeypatch.setattr(demo.FakeAfc, "listdir", listdir)
    s, ev = run(tmp_path, p)
    assert s.imported == 10  # everything in 100APPLE
    assert s.verdict == "incomplete" and "101APPLE" in s.verdict_text  # never "you can delete" then
    assert any(t == "log" and "101APPLE" in d["message"] for t, d in ev)
    assert not any(t == "device_wait" and d.get("reason") == "locked" for t, d in ev)


def test_big_library_copy_resumes_after_disconnect(tmp_path):
    """A 1.7 GB Photos database over a flaky link: after a drop the copy continues, it doesn't restart."""
    import sqlite3
    from iphone_sync.library import load_library

    db_path = tmp_path / "src.sqlite"
    db = sqlite3.connect(db_path)
    db.executescript("CREATE TABLE ZASSET(Z_PK INTEGER PRIMARY KEY, ZDIRECTORY, ZFILENAME, ZHIDDEN);"
                     "INSERT INTO ZASSET VALUES(1,'DCIM/100APPLE','IMG_1.HEIC',1);"
                     "CREATE TABLE PAD(x); ")
    db.execute("INSERT INTO PAD VALUES(?)", (b"x" * (12 * 1024 * 1024),))
    db.commit()
    db.close()
    data = db_path.read_bytes()
    read_from = []
    fail = [True]

    class Afc:
        async def exists(self, p):
            return p.endswith("Photos.sqlite")

        async def stat(self, p):
            return {"st_size": len(data), "st_mtime": "t1"}

        async def fopen(self, p, m):
            self.off = 0
            return 1

        async def fseek(self, h, off, whence=0):
            self.off = off

        async def fread(self, h, n):
            if fail[0] and self.off >= 4 * 1024 * 1024:
                fail[0] = False
                raise ConnectionResetError("dropped")
            read_from.append(self.off)
            piece = data[self.off:self.off + n]
            self.off += len(piece)
            return piece

        async def fclose(self, h):
            pass

    cache = tmp_path / "cache"
    with pytest.raises(ConnectionResetError):
        asyncio.run(load_library(Afc(), cache))
    read_from.clear()
    logs = []
    lib = asyncio.run(load_library(Afc(), cache, log=logs.append))
    assert read_from[0] == 4 * 1024 * 1024  # continued, not from 0
    assert lib.meta("/DCIM/100APPLE/IMG_1.HEIC").hidden
    assert any("resuming" in m for m in logs)


def test_phone_hash_only_for_matching_sizes(tmp_path):
    """Importing someone else's phone into a full folder: no reason to make the iPhone hash 7,000 files."""
    p = phone()
    hashed = []
    from iphone_sync import demo
    orig = demo.FakeAfc.get_file_hash

    async def spy(self, path):
        hashed.append(path)
        return await orig(self, path)

    demo.FakeAfc.get_file_hash = spy
    try:
        for i in range(5):
            (tmp_path / f"2020-01-01_00-00-0{i}_other.jpg").write_bytes(b"x" * (1000 + i))
        f = p.files[2]
        (tmp_path / "renamed.heic").write_bytes(f.content(0, f.size))
        s, _ = run(tmp_path, p)
    finally:
        demo.FakeAfc.get_file_hash = orig
    assert hashed == [f"/DCIM/{f.folder}/{f.name}"] and s.already_by_hash == 1


def test_phone_hash_stops_when_phone_runs_out_of_resources(tmp_path):
    from pymobiledevice3.exceptions import AfcException
    from pymobiledevice3.services.afc import AfcError
    from iphone_sync import demo

    p = phone()
    for f in p.files:  # every file has a same-size twin in the folder
        (tmp_path / f"twin_{f.name}").write_bytes(b"\0" * f.size)
    calls = []
    orig = demo.FakeAfc.get_file_hash

    async def busy(self, path):
        calls.append(path)
        raise AfcException("hash refused", AfcError.NO_RESOURCES)

    demo.FakeAfc.get_file_hash = busy
    try:
        s, _ = run(tmp_path, p)
    finally:
        demo.FakeAfc.get_file_hash = orig
    assert len(calls) <= 4 and s.imported == 10 and not s.failed


def test_changed_library_downloads_only_changed_blocks(tmp_path):
    """Photos rewrites a few pages of its 1.7 GB database: fetch those blocks, not the whole file again."""
    import hashlib
    import sqlite3
    from iphone_sync.library import load_library

    db_path = tmp_path / "src.sqlite"
    db = sqlite3.connect(db_path)
    db.executescript("CREATE TABLE ZASSET(Z_PK INTEGER PRIMARY KEY, ZDIRECTORY, ZFILENAME, ZHIDDEN);"
                     "INSERT INTO ZASSET VALUES(1,'DCIM/100APPLE','IMG_1.HEIC',0);CREATE TABLE PAD(x);")
    db.execute("INSERT INTO PAD VALUES(?)", (b"x" * (30 * 1024 * 1024),))
    db.commit()
    db.close()
    state = {"data": db_path.read_bytes(), "mtime": "t1"}
    read = [0]

    class Afc:
        async def exists(self, p):
            return p.endswith("Photos.sqlite")

        async def stat(self, p):
            return {"st_size": len(state["data"]), "st_mtime": state["mtime"]}

        async def get_file_hash_range(self, p, start, length):
            return hashlib.sha1(state["data"][start:start + length]).digest()

        async def fopen(self, p, m):
            self.off = 0
            return 1

        async def fseek(self, h, off, whence=0):
            self.off = off

        async def fread(self, h, n):
            piece = state["data"][self.off:self.off + n]
            self.off += len(piece)
            read[0] += len(piece)
            return piece

        async def fclose(self, h):
            pass

    cache = tmp_path / "cache"
    asyncio.run(load_library(Afc(), cache))
    assert read[0] == len(state["data"])
    # the phone hides the photo: SQLite rewrites one page
    db = sqlite3.connect(db_path)
    db.execute("UPDATE ZASSET SET ZHIDDEN=1")
    db.commit()
    db.close()
    state.update(data=db_path.read_bytes(), mtime="t2")
    read[0] = 0
    lib = asyncio.run(load_library(Afc(), cache))
    assert 0 < read[0] <= 16 * 1024 * 1024  # a block or two, not 30 MB
    assert lib.meta("/DCIM/100APPLE/IMG_1.HEIC").hidden  # and the result is right
    assert (cache / "Photos.sqlite").read_bytes() == state["data"]


def test_stop_interrupts_the_library_copy(tmp_path):
    """Stop must work at once, not after the 1.7 GB database has finished copying."""
    from iphone_sync.engine import Cancelled
    from iphone_sync.library import load_library

    data = b"\0" * (40 * 1024 * 1024)
    stop = [False]
    reads = [0]

    class Afc:
        async def exists(self, p):
            return p.endswith("Photos.sqlite")

        async def stat(self, p):
            return {"st_size": len(data), "st_mtime": "t"}

        async def fopen(self, p, m):
            return 1

        async def fseek(self, h, off, whence=0):
            pass

        async def fread(self, h, n):
            reads[0] += 1
            stop[0] = True  # the user presses Stop during the first piece
            return data[:n]

        async def fclose(self, h):
            pass

    def check():
        if stop[0]:
            raise Cancelled()

    with pytest.raises(Cancelled):
        asyncio.run(load_library(Afc(), tmp_path / "c", check=check))
    assert reads[0] == 1
