"""The destination folder: hash index, import manifest, reports and final file naming."""

from __future__ import annotations

import csv
import hashlib
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

from .utils import file_kind

# "2024-11-15_14-30-22_IMG_1234.HEIC" or "no-date_IMG_1234.HEIC" (and the legacy Romanian "fara-data_")
NAME_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}|no-date|fara-data)_(.+)$")

# Statuses written to the report
IMPORTED = "IMPORTED"
DUPLICATE = "DUPLICATE"
ALREADY_IMPORTED = "ALREADY_IMPORTED"
ICLOUD_ONLY = "ICLOUD_ONLY"
FAILED = "FAILED"
NOT_COPIED = "NOT_COPIED"  # cancelled / scan-only
EXCLUDED = "NOT_SELECTED"  # left out by the user's selection or filters
DELETED = "RECENTLY_DELETED"  # in the Photos app's "Recently Deleted" album - skipped by default
SAFE_STATUSES = {IMPORTED, DUPLICATE, ALREADY_IMPORTED}


@dataclass
class PhoneFile:
    path: str  # on the iPhone, e.g. /DCIM/100APPLE/IMG_0001.HEIC
    folder: str
    name: str
    size: int
    date: Optional[datetime]
    kind: str
    birth: int = 0  # device timestamp (seconds) - part of the identity key

    @property
    def key(self) -> str:
        """Identity on the phone. Path alone is not enough: iOS reuses IMG_0001 after IMG_9999."""
        return f"AFC2:{self.path}|{self.size}|{self.birth}"

    @property
    def legacy_key(self) -> str:
        return "AFC:" + self.path


class Archive:
    """Everything known about the destination folder.

    Files on disk:
      .hashes.txt      SHA-256 of every imported file (the real duplicate guard)
      .imported.txt    identity keys of phone files already handled (lets us skip without downloading)
      .partial/        in-flight downloads; never leaves half files in the archive
      _Reports/        CSV report + log of every run
    Legacy files from the first (Romanian) version - .hashuri.txt, .copiate.txt - are read too.
    """

    def __init__(self, dest: Path):
        self.dest = dest
        self.partial = dest / ".partial"
        self.reports = dest / "_Reports"
        self.f_hashes = dest / ".hashes.txt"
        self.f_manifest = dest / ".imported.txt"
        self.f_sha1 = dest / ".sha1.txt"  # "SHA1<TAB>file name" - matches the hash the iPhone computes itself
        for d in (self.dest, self.partial, self.reports):
            d.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            try:
                import ctypes

                ctypes.windll.kernel32.SetFileAttributesW(str(self.partial), 0x2)  # hidden
            except Exception:
                pass
        for p in self.partial.glob("*"):
            try:
                p.unlink()
            except OSError:
                pass

        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        self.f_log = self.reports / f"import_{stamp}.log"
        self.f_csv = self.reports / f"import_{stamp}.csv"

        self.hashes: set[str] = set()
        for f in (self.f_hashes, dest / ".hashuri.txt"):
            self.hashes |= {l.strip().upper() for l in _read_lines(f)}
        self.manifest: set[str] = set()
        for f in (self.f_manifest, dest / ".copiate.txt"):
            self.manifest |= set(_read_lines(f))

        self.sha1_by_name: dict[str, str] = {}
        for line in _read_lines(self.f_sha1):
            h, _, name = line.partition("\t")
            if name:
                self.sha1_by_name[name] = h.upper()
        self.sha1: set[str] = set(self.sha1_by_name.values())
        self.media_files: list[Path] = []

        # original name + size of everything already in the folder (used only together with the legacy key)
        self.existing: set[tuple[str, int]] = set()
        self.file_count = 0
        for p in self.dest.iterdir():
            if p.is_file() and not p.name.startswith("."):
                self.file_count += 1
                self.media_files.append(p)
                m = NAME_PREFIX.match(p.name)
                original = m.group(2) if m else p.name
                try:
                    self.existing.add((original.lower(), p.stat().st_size))
                except OSError:
                    pass

    # ------------------------------------------------------------------
    def already_imported(self, f: PhoneFile) -> bool:
        if f.key in self.manifest:
            return True
        # Old manifests only stored the path. Trust them only if a file with the same name AND size
        # is still in the folder - otherwise download again and let the hash decide.
        return f.legacy_key in self.manifest and (f.name.lower(), f.size) in self.existing

    def add_hash(self, h: str) -> None:
        self.hashes.add(h)
        with open(self.f_hashes, "a", encoding="utf-8") as fh:
            fh.write(h + "\n")

    def add_sha1(self, h: str, name: str) -> None:
        h = h.upper()
        self.sha1.add(h)
        self.sha1_by_name[name] = h
        with open(self.f_sha1, "a", encoding="utf-8") as fh:
            fh.write(f"{h}\t{name}\n")

    def unindexed(self) -> list[Path]:
        """Files in the folder whose SHA-1 is not known yet (imported by older versions or other tools)."""
        return [p for p in self.media_files if p.name not in self.sha1_by_name]

    def index_sha1(self, files: list[Path], progress=lambda done, total, nbytes: None, cancelled=lambda: False) -> None:
        """One-time pass: SHA-1 of files already in the folder, so the phone can tell what is here already."""
        total = sum(_size(p) for p in files)
        done = 0
        for p in files:
            if cancelled():
                return
            h = hashlib.sha1()
            try:
                with open(p, "rb") as fh:
                    while chunk := fh.read(8 * 1024 * 1024):
                        h.update(chunk)
                        done += len(chunk)
                        progress(done, total, len(chunk))
            except OSError:
                continue
            self.add_sha1(h.hexdigest(), p.name)

    def mark_imported(self, f: PhoneFile) -> None:
        self.manifest.add(f.key)
        with open(self.f_manifest, "a", encoding="utf-8") as fh:
            fh.write(f.key + "\n")

    def log(self, text: str) -> None:
        with open(self.f_log, "a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {text}\n")

    def final_path(self, date: Optional[datetime], name: str, h: str) -> Path:
        name = NAME_PREFIX.sub(r"\2", name)
        base = f"{date:%Y-%m-%d_%H-%M-%S}_{name}" if date else f"no-date_{name}"
        p = self.dest / base
        if p.exists():
            stem, ext = os.path.splitext(base)
            p = self.dest / f"{stem}_{h[:8]}{ext}"
        return p

    def write_report(self, rows: list[dict]) -> Optional[Path]:
        """One row per file on the phone, so the CSV doubles as a 'safe to delete' checklist."""
        if not rows:
            return None
        cols = ["Time", "iPhone file", "iPhone folder", "Date", "Type", "Size (MB)", "Status",
                "Safe to delete from iPhone", "Saved as", "Duration (s)", "SHA-256", "Details"]
        sep, dec = _excel_separators()
        num = lambda x: f"{x:.2f}".replace(".", dec)  # noqa: E731
        with open(self.f_csv, "w", encoding="utf-8-sig", newline="") as fh:
            w = csv.writer(fh, delimiter=sep)
            w.writerow(cols)
            for r in rows:
                f: PhoneFile = r["file"]
                w.writerow([
                    r.get("time", ""), f.name, f.folder,
                    f.date.strftime("%Y-%m-%d %H:%M:%S") if f.date else "", f.kind,
                    num(f.size / 1024**2), r["status"],
                    "YES" if r["status"] in SAFE_STATUSES else "NO",
                    r.get("saved", ""), num(r["secs"]) if r.get("secs") is not None else "",
                    r.get("hash", ""), r.get("details", ""),
                ])
        return self.f_csv


def _size(p: Path) -> int:
    try:
        return p.stat().st_size
    except OSError:
        return 0


def _excel_separators() -> tuple[str, str]:
    """Excel in Italian/Romanian/German... locales expects ';' and a decimal comma."""
    try:
        import locale

        old = locale.setlocale(locale.LC_NUMERIC)
        locale.setlocale(locale.LC_NUMERIC, "")
        dec = locale.localeconv()["decimal_point"]
        locale.setlocale(locale.LC_NUMERIC, old)
    except Exception:
        dec = "."
    return (";", ",") if dec == "," else (",", ".")


def _read_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [l.strip() for l in path.read_text(encoding="utf-8-sig").splitlines() if l.strip()]


__all__ = ["Archive", "PhoneFile", "file_kind", "IMPORTED", "DUPLICATE", "ALREADY_IMPORTED", "ICLOUD_ONLY",
           "FAILED", "NOT_COPIED", "EXCLUDED", "DELETED", "SAFE_STATUSES"]
