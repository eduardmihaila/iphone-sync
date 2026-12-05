# iPhone Sync

Copy every photo and video from your iPhone to your PC over a USB cable: the untouched originals, renamed in chronological order, with no duplicates. You only delete from the phone once the app has checked that everything is safe.

> [!IMPORTANT]
> **Before you start, install [Apple Devices](https://apps.microsoft.com/detail/9np83lwlpz9k) from the Microsoft Store** (free, by Apple).
> It contains the USB driver Windows needs to see an iPhone. Without it, the iPhone charges but never shows up.
> The app checks this when it opens and can install it for you. iTunes works too.

![iPhone Sync importing a camera roll](docs/screenshot.png)

The phone is at the top, its camera roll in the middle and your PC at the bottom: every photo is a square that turns green once it is safely on the PC. Light and dark mode follow Windows.

I built this because the usual ways of getting a full iPhone onto a Windows PC were too slow for me. With iPhone Sync I imported **42 GB in 22 minutes** over a cable.

## What it does

- **Talks to the iPhone directly** using Apple's file protocol (AFC, via [pymobiledevice3](https://github.com/doronz88/pymobiledevice3)), with no Windows Explorer/MTP layer in between.
- **Copies several files at once** (3 by default) and computes a SHA-256 hash while each file downloads, so nothing is read twice.
- **Always gets the originals.** HEIC and MOV stay HEIC and MOV, with no conversion.
- **Never creates duplicates.** Every file's hash is recorded. The same photo is never stored twice, even when it was saved twice on the phone or imported in an earlier run.
- **Resumes on its own.** If the cable comes out, it waits, reconnects and continues. Half-copied files never reach your folder.
- **Puts everything in one folder in time order**, e.g. `2025-08-15_21-04-12_IMG_4208.HEIC`, using the real capture date (EXIF for photos, QuickTime metadata for videos).
- **Writes a CSV report** that lists every file on the phone, with a *Safe to delete from iPhone* column.
- **Keeps the PC awake** while it runs.

## Choose what to import

Press **Choose what to import** and the app reads the phone in a few seconds, without downloading anything. It then shows your camera roll grouped by month:

![Choosing what to import](docs/gallery.png)

- **Thumbnails come from the iPhone's own Photos cache** (`/PhotoData/Thumbnails`), about 90 KB each, so the gallery loads quickly without touching the originals.
- **Filters:** photos or videos, an album from the Photos app, favourites, screenshots, and a date range.
- **Selecting:** click a photo, shift-click to select a range, or select a whole month at once.
- **Live Photos and edits stay together.** Choosing `IMG_1234.HEIC` also imports its Live Photo video (`IMG_1234.MOV`) and the edited copy (`IMG_E1234.HEIC`).
- **Recently Deleted is skipped.** Photos you deleted are still on the phone for 30 days. The app reads the Photos library (`Photos.sqlite`) and leaves them out unless you ask for them.
- **Recognises photos you already have under another name.** The iPhone can compute the SHA-1 of a file itself, so files already in your folder (renamed, or imported with another tool) are skipped without being downloaded. The first time, the app fingerprints the files already in the folder; this happens only once.

**Import everything new** does the same in one click, with no gallery.

## Privacy: the Hidden album stays hidden

On the iPhone, the Hidden album is locked with Face ID, but its files sit in the same camera-roll folder as everything else. iPhone Sync reads the Photos library and drops hidden items **before anything else touches them**:

- they never appear in the gallery;
- no thumbnail is fetched;
- the iPhone is not asked for their hash;
- they are never copied, and they don't appear in the report.

A Live Photo's video and any edited copy stay out with the photo. If the Photos library can't be read, the hidden items can't be recognised, so the app stops and asks before it continues.

The app keeps a copy of the Photos library database in the user's profile (`%APPDATA%\iphone-sync\library`) to read albums and flags. It never leaves the PC.

## Over Wi-Fi

When no cable is connected, the app imports over Wi-Fi.

- **Setup is automatic.** The first time the iPhone is connected by cable, the app also creates a Wi-Fi pairing. There is no prompt on the phone, because the cable is already trusted.
- **Over Wi-Fi it uses Apple's newer secure tunnel (iOS 17.4+).** The tunnel's network stack runs inside the app (pure Python, via pymobiledevice3), so it needs **no administrator rights** and no virtual network adapter. The classic Wi-Fi connection that iTunes used still connects on recent iOS, but its photo service drops the connection.
- **Speed:** about 7.5 MB/s with 3 channels on an iPhone 12 (iOS 27), compared with about 31 MB/s over the cable. That's convenient for a few GB; for a full camera roll, use the cable.
- **If Wi-Fi drops mid-import,** the import resumes like it does after a cable disconnect.

You can turn Wi-Fi off in Settings. From the terminal, `--usb-only` does the same.

## When it's safe to delete

The app only says *"You can delete it from the phone"* when **every** file on the iPhone is verified to be on the PC.

There is one trap most import tools ignore. With **Optimize iPhone Storage** turned on, many originals live only in iCloud, and the phone keeps a small preview. Those originals can't be copied over USB. If you then delete photos on the iPhone, they are **also deleted from iCloud**. iPhone Sync counts those files, outlines them in amber, and tells you to download them first (Settings > Photos > Download and Keep Originals).

![Summary after an import](docs/screenshot-done.png)

## Download and run (Windows 10/11)

1. Download **`iPhone-Sync.exe`** from the [latest release](../../releases/latest). It's a single file: no installer, no Python.
2. **Install [Apple Devices](https://apps.microsoft.com/detail/9np83lwlpz9k) from the Microsoft Store first.** It provides Apple's USB driver. When the app opens it shows a 3-step checklist (Apple Devices, cable, Trust) and can install Apple Devices for you.
3. Start `iPhone-Sync.exe`, connect the iPhone with a cable, unlock it and tap **Trust** when asked.

The .exe isn't code-signed, so the first time Windows may show *"Windows protected your PC"*: click **More info**, then **Run anyway**.

In **Settings** you can add iPhone Sync to the Desktop and the Start menu, and save a diagnostic report if an iPhone doesn't show up.

## Troubleshooting

- **The iPhone is charging but doesn't show up.** First check that **Apple Devices** is installed (step 1 of the checklist in the app must be green). Then: the cable may be charge-only. Use a data cable (ideally the one that came with the iPhone), plugged straight into the PC rather than a hub. If the connection keeps dropping, the app says so: that is almost always the cable or the port.
- **"The iPhone refused access to its photos"** even though it's unlocked. The iPhone's file service is stuck. Restart the iPhone.
- **It doesn't show up over Wi-Fi.** It must be unlocked with the screen on and on the same network as the PC, and it must have been connected by cable once. Over Wi-Fi, set Auto-Lock to *Never* while importing: when the screen locks, the iPhone closes the connection.
- **Anything else:** Settings > *Save a diagnostic report* writes `_Reports\diagnose.txt` in the destination folder (what the PC sees of the Apple service, the iPhones and the network; no photos, no personal data). Attach it to an issue.

## Run from source

```
pip install -r requirements.txt
python -m iphone_sync.gui            # desktop app
python -m iphone_sync.gui --demo     # with a simulated iPhone, no phone needed
```

Build the .exe yourself with `build_exe.bat` (it puts `iPhone Sync.exe` in the project folder). Every push to `main` is tested and the .exe is built on GitHub Actions; pushing a tag such as `v2.0.0` publishes it as a release.

### Terminal version

```
python -m iphone_sync                       # import to the saved folder
python -m iphone_sync --scan-only           # only show what is new
python -m iphone_sync --dest "E:\Photos" --parallel 4 --include-aae
python -m iphone_sync --since 2025-06-01 --until 2025-06-30 --only photos
python -m iphone_sync --album "Trip to Lisbon" --favorites --no-screenshots
python -m iphone_sync --list-devices        # then --device "Ana" (part of the name, or the UDID)
python -m iphone_sync --demo                # simulated iPhone
```

## How it works

```
iphone_sync/
  engine.py    scan + parallel copy; reports everything as events (no UI code)
  archive.py   destination folder: hash index, imported list, naming, CSV report
  library.py   the Photos library: albums, favourites, Recently Deleted; Live Photo grouping
  thumbs.py    gallery thumbnails from the phone's Photos cache
  wifi.py      Wi-Fi: pairing over the cable, Bonjour discovery, userspace tunnel
  connection.py  picks the cable when it is plugged in, Wi-Fi otherwise
  device.py    Apple service checks on Windows, pairing ("Trust"), AFC session
  media.py     capture date from EXIF / QuickTime
  cli.py       terminal interface (rich)
  diagnose.py  the diagnostic report (Settings, or --diagnose)
  gui/         desktop window (pywebview) + web/index.html
packaging/     PyInstaller recipe and icon for the .exe
  demo.py      simulated iPhone for tests and --demo
```

The CLI and the desktop app are two views of the same engine.

The destination folder holds a few hidden helper files: `.hashes.txt` (SHA-256 of every imported file), `.sha1.txt` (SHA-1 fingerprints, compared with the hashes the iPhone computes), `.imported.txt` (phone files already handled, so later runs skip them without downloading) and `_Reports/` (CSV + log for every run).

## Tests

```
pip install -r requirements-dev.txt
python -m pytest
```

The tests run the engine against the simulated iPhone and cover: a full import, re-runs, duplicates, a cable pulled mid-copy, unreadable files, cancelling, iCloud-only originals, iOS reusing file names after IMG_9999, selection and filters, Live Photo grouping, Recently Deleted, and recognising renamed files by SHA-1.

## Status

- Built and used on Windows 11 with an iPhone 12 and an iPhone 15 (iOS 18 and later). Older iPhones are supported (the Photos library format of iOS 13 and earlier is read too). Over Wi-Fi it needs iOS 17.4 or later.
- **Several iPhones:** every phone on the cable, and every phone paired for Wi-Fi, is listed at the top of the app, with what to do if it isn't ready (locked, not around). Choosing another phone during an import asks first and stops the import cleanly. *Settings > iPhones on this PC > Forget* removes a phone's pairing and cached data from the PC.
- **Large libraries:** the Photos database can be over 1 GB. It is copied once; afterwards only the parts that changed are fetched (the iPhone hashes them itself), and an interrupted copy continues where it stopped.
- Works on screens with different scaling (e.g. a laptop at 150 % and a monitor at 100 %).
- macOS and Linux should work with the terminal version (pymobiledevice3 supports them) but are untested.

Issues and pull requests are welcome.

## License

MIT, see [LICENSE](LICENSE).
