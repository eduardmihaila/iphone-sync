# PyInstaller recipe for a single "iPhone Sync.exe" (no Python needed on the PC that runs it).
# Build it with build_exe.bat in the project folder.
import os

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules, copy_metadata

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))

# Code the app reaches only through imports inside functions or by name at run time.
hidden = []
for pkg in ("iphone_sync", "pytun_pmd3", "pmd_pytcp", "pmd_net_addr", "qh3", "opack2", "sslpsk_pmd3", "bpylist2", "ifaddr",
            "pillow_heif", "webview", "clr_loader"):
    try:
        hidden += collect_submodules(pkg)
    except Exception:
        pass
hidden += collect_submodules(
    "pymobiledevice3",
    filter=lambda name: not name.startswith(("pymobiledevice3.cli", "pymobiledevice3.tunneld",
                                             "pymobiledevice3.services.web_protocol")))

datas = [(os.path.join(ROOT, "iphone_sync", "gui", "web"), os.path.join("iphone_sync", "gui", "web"))]
binaries = []
# several of pymobiledevice3's libraries read their own version at import time
for dist in ("pymobiledevice3", "pywebview", "pillow_heif"):
    try:
        datas += copy_metadata(dist, recursive=True)
    except Exception:
        pass
# pytun_pmd3 ships wintun.dll, which the Wi-Fi tunnel code loads as soon as it is imported
for pkg in ("pymobiledevice3", "webview", "pythonnet", "clr_loader", "pillow_heif", "qh3", "pytun_pmd3", "pmd_pytcp"):
    try:
        datas += collect_data_files(pkg, excludes=["**/*.dll", "**/*.pyd"])
        binaries += collect_dynamic_libs(pkg)
    except Exception:
        pass

a = Analysis(
    [os.path.join(ROOT, "run_gui.py")],
    pathex=[ROOT],
    binaries=binaries,
    datas=datas,
    hiddenimports=hidden,
    # Parts of pymobiledevice3 the app never uses (developer shells, web servers, video): smaller and faster .exe
    excludes=["IPython", "fastapi", "uvicorn", "av", "tkinter", "matplotlib", "pytest", "jedi",
              "pymobiledevice3.cli", "pymobiledevice3.tunneld", "pymobiledevice3.services.web_protocol"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="iPhone Sync",
    icon=os.path.join(SPECPATH, "icon.ico"),
    console=False,
    upx=False,
    runtime_tmpdir=None,
)
