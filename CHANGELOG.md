# Changelog

## 2.0.1

- **Setup checklist in the app.** Until the first iPhone is connected, the app shows three steps with a live status: install Apple Devices, connect the iPhone with a cable and unlock it, tap Trust. Each step turns green on its own.
- **Apple Devices is checked when the app opens**, not only when an import starts. If it's missing, *Install it for me* installs it from the Microsoft Store, or *Open the Microsoft Store* opens its page. If it's installed but its service isn't running, *Open Apple Devices* starts it.
- README: Apple Devices is now the first thing you see.

## 2.0.0

- **One .exe.** iPhone Sync is now a single `iPhone-Sync.exe` (built on GitHub Actions and attached to each release). No Python, no scripts.
- **New interface.** The phone at the top, the camera roll in the middle, your PC at the bottom. Minimal controls, light and dark mode, works from small windows to wide screens.
- **Sharp on every monitor**, also when the window moves to a second screen with different scaling.
- **Several iPhones.** All paired phones are listed, with what to do when one isn't ready (locked, not around). Switching phones during an import asks first and stops the import cleanly. *Forget* removes a phone's pairing and cached data.
- **Settings > Tools:** add the app to the Desktop and Start menu; save a diagnostic report.
- **Large Photos libraries (1 GB+):** only the changed parts are fetched after the first copy, and an interrupted copy resumes. Stop works at once, also while the library is copied.
- **More robust on busy iPhones:** fewer requests to the phone (the duplicate check only asks about files whose size matches one on the PC), and a clear message when the cable is the problem.
- Gallery thumbnails retry and reconnect on their own (e.g. after swapping the cable).

## 1.x

Cable and Wi-Fi import, gallery with filters, Hidden album privacy, duplicate detection by hash, CSV report, terminal version.
