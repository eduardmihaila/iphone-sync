import asyncio
from datetime import datetime

from iphone_sync.archive import Archive
from iphone_sync.demo import DemoConnector, FakeFile, FakePhone, demo_phone
from iphone_sync.engine import Options, SyncEngine


def small_phone(**kw):
    files = [FakeFile("100APPLE", f"IMG_{i:04d}.HEIC", 50_000 + i, datetime(2025, 1, 1 + i), seed=i) for i in range(1, 11)]
    return FakePhone(files=files, **kw)


def run(dest, phone, **opts):
    events = []
    eng = SyncEngine(Options(dest=dest, **opts), connector=DemoConnector(phone),
                     on_event=lambda t, d: events.append((t, d)))
    s = asyncio.run(eng.run())
    return s, events


def test_full_import_is_safe(tmp_path):
    s, ev = run(tmp_path, small_phone())
    assert s.imported == 10 and not s.failed and s.verdict == "safe", s.verdict_text
    files = [p for p in tmp_path.iterdir() if p.is_file() and not p.name.startswith(".")]
    assert len(files) == 10
    assert sorted(p.name for p in files)[0] == "2025-01-02_00-00-00_IMG_0001.HEIC"
    assert (tmp_path / ".hashes.txt").exists()


def test_second_run_skips_without_download(tmp_path):
    run(tmp_path, small_phone())
    s, ev = run(tmp_path, small_phone())
    assert s.imported == 0 and s.already == 10 and s.verdict == "safe"
    assert not any(t == "chunk" for t, _ in ev)


def test_icloud_only_is_never_called_safe(tmp_path):
    p = small_phone()
    p.icloud_only = [FakeFile("100APPLE", "IMG_0500.HEIC", 0, datetime(2024, 5, 1), seed=500)]
    s, _ = run(tmp_path, p)
    assert s.imported == 10 and s.icloud_only == 1
    assert s.verdict == "icloud_only" and "iCloud" in s.verdict_text
    report = open(s.report, encoding="utf-8-sig").read()
    assert "ICLOUD_ONLY" in report


def test_reused_name_and_size_is_not_skipped(tmp_path):
    """iOS restarts numbering: a NEW photo with the same name+size as an old one must still be imported."""
    old = small_phone()
    run(tmp_path, old)
    new = small_phone()
    for f in new.files:
        f.seed += 100           # different content
        f.date = f.date.replace(year=2026)  # different birth time
    s, _ = run(tmp_path, new)
    assert s.imported == 10, s


def test_legacy_manifest_needs_matching_file(tmp_path):
    p = small_phone()
    (tmp_path / ".copiate.txt").write_text("".join(f"AFC:/DCIM/100APPLE/{f.name}\n" for f in p.files))
    # only one of them really exists in the folder
    f0 = p.files[0]
    (tmp_path / f"2025-01-02_00-00-00_{f0.name}").write_bytes(b"x" * f0.size)
    a = Archive(tmp_path)
    from iphone_sync.archive import PhoneFile
    pf = lambda f: PhoneFile(f"/DCIM/100APPLE/{f.name}", "100APPLE", f.name, f.size, f.date, "photo", 1)
    assert a.already_imported(pf(f0))
    assert not a.already_imported(pf(p.files[1]))


def test_duplicates_detected(tmp_path):
    p = small_phone()
    p.files[5].seed = p.files[2].seed
    p.files[5].size = p.files[2].size
    s, _ = run(tmp_path, p)
    assert s.imported == 9 and s.duplicates == 1 and s.verdict == "safe"


def test_disconnect_resumes(tmp_path):
    p = small_phone(disconnect_after=200_000)
    s, ev = run(tmp_path, p)
    assert s.disconnects == 1 and s.imported == 10 and s.verdict == "safe"
    assert not list((tmp_path / ".partial").iterdir())


def test_broken_file_fails_and_blocks_verdict(tmp_path):
    p = small_phone()
    p.broken = {"IMG_0003.HEIC"}
    s, _ = run(tmp_path, p, parallel=2)
    assert len(s.failed) == 1 and s.imported == 9 and s.verdict == "failed"


def test_scan_only_copies_nothing(tmp_path):
    s, ev = run(tmp_path, small_phone(), scan_only=True)
    assert s.imported == 0 and s.verdict == "scan_only"
    assert dict(ev)["scan_done"]["to_copy"] == 10


def test_cancel(tmp_path):
    p = small_phone(speed=200_000)
    eng = SyncEngine(Options(dest=tmp_path), connector=DemoConnector(p))

    async def go():
        t = asyncio.create_task(eng.run())
        await asyncio.sleep(0.4)
        eng.request_cancel()
        return await t

    s = asyncio.run(go())
    assert s.cancelled and s.verdict == "incomplete"
    assert not list((tmp_path / ".partial").iterdir())


def test_demo_phone_runs(tmp_path):
    ph = demo_phone(count=30, speed=0)
    s, _ = run(tmp_path, ph)
    assert s.duplicates == 1 and s.icloud_only == 3 and s.verdict == "icloud_only"


def test_worn_cable_gets_a_warning(tmp_path):
    """Drop after drop over USB: tell the user it's the cable, once - and still finish the import."""
    p = small_phone(disconnect_after=100_000, flaky=3)
    s, ev = run(tmp_path, p)
    warnings = [d for t, d in ev if t == "cable_warning"]
    assert len(warnings) == 1 and "cable" in warnings[0]["message"]
    assert s.disconnects == 4 and s.imported == 10 and s.verdict == "safe"


def test_single_drop_is_not_blamed_on_the_cable(tmp_path):
    s, ev = run(tmp_path, small_phone(disconnect_after=200_000))
    assert not any(t == "cable_warning" for t, _ in ev)
