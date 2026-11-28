"""Terminal interface.   iphone-sync [--dest DIR] [--parallel N] [--scan-only] [--include-aae] [--demo]"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import date, datetime

from rich.console import Console
from rich.panel import Panel
from rich.progress import (BarColumn, DownloadColumn, Progress, TaskProgressColumn, TextColumn, TimeRemainingColumn,
                           TransferSpeedColumn)
from rich.table import Table

from . import APP_NAME, __version__, config
from .engine import Filter, Options, Summary, SyncEngine
from .media import HEIF_OK
from .utils import fmt_duration, fmt_size, open_path, set_console_title

STATUS_STYLE = {"IMPORTED": "green", "DUPLICATE": "grey50"}
VERDICT_STYLE = {"safe": "bold green", "partial": "bold green", "icloud_only": "bold yellow", "scan_only": "cyan"}


class CliRenderer:
    def __init__(self, console: Console):
        self.c = console
        self.prog: Progress | None = None
        self.total_task = None
        self.slots: dict[int, int] = {}
        self.scan_prog: Progress | None = None
        self.scan_task = None
        self.copy_total = 0

    def step(self, text: str, style: str = "white") -> None:
        self.c.print(f"  [grey50]{datetime.now():%H:%M:%S}[/]  [{style}]{text}[/]")

    def _out(self) -> Console:
        return self.prog.console if self.prog else self.c

    def _stop_progress(self) -> None:
        if self.prog:
            self.prog.stop()
            self.prog = None
        if self.scan_prog:
            self.scan_prog.stop()
            self.scan_prog = None

    # one method per event type -------------------------------------------------
    def __call__(self, kind: str, d: dict) -> None:
        handler = getattr(self, "on_" + kind, None)
        if handler:
            handler(d)

    def on_start(self, d):
        self.c.print(Panel.fit(f"[bold cyan]{APP_NAME}[/]  [grey50]v{d['version']} - iPhone -> PC over USB (Apple AFC)[/]"))
        self.c.print(f"  [grey50]Destination:[/]   {d['dest']}")
        self.c.print(f"  [grey50]Parallel:[/]      {d['parallel']} files at a time")
        self.c.print("  [grey50]Mode:[/]          " + ("[yellow]SCAN ONLY[/]" if d["scan_only"] else "[green]Full import[/]"))
        if not HEIF_OK:
            self.c.print("  [yellow]pillow-heif missing: HEIC dates come from the iPhone, not from EXIF.[/]")
        self.c.rule("[cyan]Preparing[/]")

    def on_archive(self, d):
        self.step(f"Archive: {d['files']} files, {d['hashes']} unique hashes. Free space: {fmt_size(d['free_bytes'])}", "green")

    def on_system(self, d):
        self.step(d["message"], "green" if d.get("ok") else "yellow")

    def on_device_wait(self, d):
        self._stop_progress()
        self.step(d["message"], "bold yellow" if d["reason"] == "trust" else "yellow")

    def on_device_wait_tick(self, d):
        set_console_title(f"{APP_NAME} - waiting for the iPhone ({fmt_duration(d['seconds'])})")

    def on_device(self, d):
        self.c.rule("[cyan]iPhone[/]")
        via = "  [yellow]over Wi-Fi (slower than the cable)[/]" if d.get("via") == "wifi" else ""
        self.step(f"Connected and trusted: {d['name']}  ({d['model']}, iOS {d['ios']}){via}", "green")

    def on_wifi_ready(self, d):
        self.step(f"Wi-Fi import is ready: next time {d['name']} can be imported without the cable.", "green")

    def on_scan_progress(self, d):
        if self.scan_prog is None:
            self.c.rule("[cyan]Scanning the phone[/]")
            self.scan_prog = Progress(TextColumn("  {task.description}"), BarColumn(), TaskProgressColumn(),
                                      console=self.c, transient=True)
            self.scan_prog.start()
            self.scan_task = self.scan_prog.add_task("Scanning", total=max(1, d["total"]))
        self.scan_prog.update(self.scan_task, completed=d["done"], description=f"Scanning /DCIM/{d['folder']}")
        if d["done"] >= d["total"]:
            self.scan_prog.stop()
            self.scan_prog = None

    def on_log(self, d):
        self.step(d["message"], "yellow")

    def on_scan_timing(self, d):
        self.step(f"Phone read in {d['scan'] + d['library'] + d['hashes']:.1f}s (files {d['scan']}s, Photos library "
                  f"{d['library']}s, duplicate check {d['hashes']}s)", "grey50")

    def on_library(self, d):
        if d["state"] == "copying":
            if d["done"] >= d["total"]:
                self.step(f"Photos library copied ({fmt_size(d['total'])})", "grey50")
            return
        if d["state"] == "ready":
            self.step(f"Photos library read ({d['albums']} albums).", "green")
        elif d["state"] == "unavailable":
            self.step("Photos library not available - albums, favourites and 'Recently Deleted' are unknown.", "yellow")

    def on_indexing(self, d):
        if self.scan_prog is None:
            self.c.rule("[cyan]Indexing this folder (one time)[/]")
            self.scan_prog = Progress(TextColumn("  {task.description}"), BarColumn(), TaskProgressColumn(),
                                      DownloadColumn(), console=self.c, transient=True)
            self.scan_prog.start()
            self.scan_task = self.scan_prog.add_task(f"Fingerprinting {d['files']} files", total=max(1, d["total"]))
        self.scan_prog.update(self.scan_task, completed=d["done"])
        if d["done"] >= d["total"]:
            self.scan_prog.stop()
            self.scan_prog = None

    def on_hash_check(self, d):
        if d.get("matched"):
            self.step(f"{d['matched']} file(s) are already in the folder under another name (matched by SHA-1).", "green")

    def on_scan_done(self, d):
        c = self.c
        c.print(f"  [grey50]On the phone:[/]      {d['phone_files']} files ({d['photos']} photos, {d['videos']} videos, "
                f"{d['others']} other) - {fmt_size(d['phone_bytes'])}")
        if d["aae_skipped"]:
            c.print(f"  [grey50].AAE skipped:[/]      {d['aae_skipped']}  (edit settings, not photos; --include-aae to copy them)")
        if d["first_date"]:
            c.print(f"  [grey50]Period to copy:[/]    {d['first_date'][:10]} - {d['last_date'][:10]}")
        c.print(f"  [grey50]Already imported:[/]  [green]{d['already']}[/]")
        if d.get("deleted"):
            c.print(f"  [grey50]Recently Deleted:[/]  {d['deleted']}  [grey50](skipped; --include-deleted to copy them)[/]")
        if d.get("excluded"):
            c.print(f"  [grey50]Not selected:[/]      {d['excluded']}  [grey50](left out by your filters)[/]")
        if d["icloud_only"]:
            c.print(f"  [grey50]Only in iCloud:[/]    [yellow]{d['icloud_only']}[/]  [grey50](original not on the phone - "
                    "can't be copied over USB)[/]")
        c.print(f"  [grey50]To copy now:[/]       [cyan]{d['to_copy']} files ({fmt_size(d['to_copy_bytes'])})[/]")

    def on_low_space(self, d):
        self.step(f"Not enough space: {fmt_size(d['free'])} free, ~{fmt_size(d['needed'])} needed", "red")

    def on_copy_start(self, d):
        self._stop_progress()
        self.copy_total = d["files"]
        self.c.rule(f"[cyan]Copying {d['files']} files[/]")
        self.c.print(f"  [grey50]{'#':<13} {'Date':<16} {'File':<24} {'Type':<5} {'Size':>9} {'Time':>6} {'Speed':>11}  Status[/]")
        self.prog = Progress(TextColumn("  {task.description}"), BarColumn(bar_width=30), TaskProgressColumn(),
                             DownloadColumn(), TransferSpeedColumn(), TextColumn("ETA"), TimeRemainingColumn(),
                             console=self.c)
        self.prog.start()
        self.total_task = self.prog.add_task(f"[bold cyan]Total[/] 0/{d['files']}", total=max(1, d["bytes"]))
        self.slots = {}

    def _slot(self, k: int) -> int:
        if k not in self.slots:
            self.slots[k] = self.prog.add_task(f"[grey50]channel {k + 1}: idle[/]", total=1)
        return self.slots[k]

    def on_channel(self, d):
        if self.prog:
            self.prog.reset(self._slot(d["channel"]), total=max(1, d["size"]),
                            description=f"channel {d['channel'] + 1}: {d['name']}  [grey50]({fmt_size(d['size'])})[/]")

    def on_chunk(self, d):
        if self.prog:
            self.prog.advance(self._slot(d["channel"]), d["bytes"])
            self.prog.advance(self.total_task, d["bytes"])

    def on_chunk_rollback(self, d):
        if self.prog:
            self.prog.advance(self.total_task, -d["bytes"])

    def on_channel_idle(self, d):
        if self.prog:
            self.prog.update(self._slot(d["channel"]), description=f"[grey50]channel {d['channel'] + 1}: idle[/]")

    def on_file_done(self, d):
        date = datetime.fromisoformat(d["date"]).strftime("%d.%m.%Y %H:%M") if d["date"] else "no date"
        name = d["name"] if len(d["name"]) <= 24 else d["name"][:21] + "..."
        st = d["status"]
        self._out().print(
            f"  [grey50][{d['index']:>5}/{d['total']}][/] {date:<16} {name:<24} {d['kind']:<5} {fmt_size(d['size']):>9} "
            f"{d['secs']:>5.1f}s {fmt_size(d['size'] / d['secs']) + '/s':>11}  [{STATUS_STYLE.get(st, 'white')}]{st}[/]"
            + (f"  [grey50]-> {d['saved']}[/]" if d["saved"] else ""))
        if self.prog:
            self.prog.update(self.total_task, description=f"[bold cyan]Total[/] {d['index']}/{d['total']}")
        set_console_title(f"{APP_NAME} {100 * d['index'] // max(1, d['total'])}% - {d['index']}/{d['total']}")

    def on_retry(self, d):
        self._out().print(f"  [yellow]  {d['name']}: retry {d['attempt']}/{d['max']} - {d['error']}[/]")

    def on_file_failed(self, d):
        self._out().print(f"  [red]  FAILED: {d['name']} - {d['error']}[/]")

    def on_disconnected(self, d):
        self._stop_progress()
        self.c.print(f"\n  [yellow][!] Connection to the phone lost ({d['error']}). Nothing is lost - "
                     "it resumes automatically when you reconnect.[/]")

    def on_cable_warning(self, d):
        self.c.print(f"  [red][!] {d['message']}[/]")

    def on_cancelled(self, d):
        self._stop_progress()
        self.c.print("\n  [yellow]Stopped. What was copied stays; next time it continues from here.[/]")

    def on_summary(self, s):
        self._stop_progress()
        c = self.c
        c.rule("[cyan]SUMMARY[/]")
        t = Table(show_header=False, box=None, pad_edge=False)
        t.add_column(style="grey50")
        t.add_column()
        t.add_row("Phone:", s["device"] or "-")
        t.add_row("Duration:", fmt_duration(s["duration"]))
        t.add_row("Transferred:", fmt_size(s["bytes_copied"]))
        t.add_row("Average speed:", fmt_size(s["bytes_copied"] / max(1, s["duration"])) + "/s")
        t.add_row("Imported (new):", f"[green]{s['imported']}[/]  ({s['photos']} photos, {s['videos']} videos, {s['others']} other)")
        t.add_row("Already imported:", str(s["already"]) + (f"  ({s['already_by_hash']} recognised by SHA-1)"
                                                             if s.get("already_by_hash") else ""))
        if s.get("excluded"):
            t.add_row("Not selected:", str(s["excluded"]))
        if s.get("deleted_skipped"):
            t.add_row("Recently Deleted:", f"{s['deleted_skipped']} skipped")
        t.add_row("Duplicates skipped:", str(s["duplicates"]))
        t.add_row("Only in iCloud:", f"[{'yellow' if s['icloud_only'] else 'green'}]{s['icloud_only']}[/]")
        t.add_row("Failed:", f"[{'red' if s['failed'] else 'green'}]{len(s['failed'])}[/]")
        t.add_row("Disconnects:", str(s["disconnects"]))
        t.add_row("Free space left:", fmt_size(s["free_bytes"]))
        t.add_row("Folder:", s["dest"])
        t.add_row("Report (CSV):", s["report"] or "-")
        t.add_row("Log:", s["log"] or "-")
        c.print(t)
        for f in s["failed"][:30]:
            c.print(f"    [yellow]- {f['path'].split('|')[0].replace('AFC2:', '')}: {f['error']}[/]")
        c.print()
        c.print(Panel(s["verdict_text"], style=VERDICT_STYLE.get(s["verdict"], "bold red"), expand=False))
        set_console_title(f"{APP_NAME} - done")


async def _ask_terminal(key: str, question: str, default: bool) -> bool:
    hint = "Y/n" if default else "y/N"
    answer = (await asyncio.to_thread(input, f"  {question} ({hint}) ")).strip().lower()
    if not answer:
        return default
    return answer in ("y", "yes", "d", "da", "s", "si")


def main(argv=None) -> int:
    cfg = config.load()
    ap = argparse.ArgumentParser(prog="iphone-sync",
                                 description="Import iPhone photos & videos over USB - originals, chronological, no duplicates.")
    ap.add_argument("--dest", default=cfg["dest"], help=f"destination folder (default: {cfg['dest']})")
    ap.add_argument("--parallel", type=int, default=cfg["parallel"], help="files copied at the same time, 1-6 (default 3)")
    ap.add_argument("--scan-only", action="store_true", help="only show what would be copied")
    ap.add_argument("--include-aae", action="store_true", default=cfg["include_aae"], help="also copy .AAE edit files")
    sel = ap.add_argument_group("what to import (default: everything new)")
    sel.add_argument("--since", type=date.fromisoformat, metavar="YYYY-MM-DD", help="only items taken on/after this day")
    sel.add_argument("--until", type=date.fromisoformat, metavar="YYYY-MM-DD", help="only items taken on/before this day")
    sel.add_argument("--only", choices=["photos", "videos"], help="only photos or only videos")
    sel.add_argument("--album", help="only items in this album (name from the Photos app)")
    sel.add_argument("--favorites", action="store_true", help="only favourites")
    sel.add_argument("--no-screenshots", action="store_true", help="leave screenshots out")
    sel.add_argument("--include-deleted", action="store_true", help="also copy what is in 'Recently Deleted'")
    ap.add_argument("--usb-only", action="store_true", help="never use Wi-Fi, only the cable")
    ap.add_argument("--device", metavar="NAME_OR_UDID",
                    help="which iPhone, when several are connected (part of its name is enough)")
    ap.add_argument("--list-devices", action="store_true", help="show the iPhones that can be reached and exit")
    ap.add_argument("--no-phone-hash", action="store_true",
                    help="don't use the iPhone's SHA-1 to recognise files already in the folder")
    ap.add_argument("--no-open", action="store_true", help="don't offer to open the folder at the end")
    ap.add_argument("--demo", action="store_true", help="simulate an iPhone (no phone needed)")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = ap.parse_args(argv)

    if sys.platform == "win32":
        os.system("")  # enable ANSI colours in old consoles
    console = Console(highlight=False)
    connector = None
    if args.demo:
        import tempfile

        from .demo import DemoConnector

        connector = DemoConnector(connect_delay=1.5)
        if args.dest == cfg["dest"]:
            args.dest = os.path.join(tempfile.gettempdir(), "iphone-sync-demo")

    if connector is None:
        from .connection import AutoConnector

        connector = AutoConnector(allow_wifi=not args.usb_only and cfg.get("wifi", True), prefer=args.device)
        if args.list_devices:
            devices = asyncio.run(connector.list_devices())
            if not devices:
                console.print("  No iPhone found (cable or Wi-Fi).")
            for d in devices:
                via = "Wi-Fi" if d.via == "wifi" else "cable"
                console.print(f"  {d.name:<28} {d.model:<18} iOS {d.ios:<8} {via:<6} {d.udid}")
            return 0
    renderer = CliRenderer(console)
    flt = None
    if any([args.since, args.until, args.only, args.album, args.favorites, args.no_screenshots]):
        flt = Filter(since=args.since, until=args.until,
                     kinds={"photo"} if args.only == "photos" else {"video"} if args.only == "videos" else None,
                     album=args.album, favorites=args.favorites, no_screenshots=args.no_screenshots)
    engine = SyncEngine(Options(dest=args.dest, parallel=args.parallel, scan_only=args.scan_only,
                                include_aae=args.include_aae, include_deleted=args.include_deleted, filter=flt,
                                check_phone_hashes=not args.no_phone_hash),
                        connector=connector, on_event=renderer, on_ask=_ask_terminal)
    try:
        summary: Summary = asyncio.run(engine.run())
    except KeyboardInterrupt:
        console.print("\n  [yellow]Stopped (Ctrl+C).[/]")
        return 130
    if os.name == "nt" and not args.no_open and not args.scan_only and summary.imported:
        try:
            if input("\n  Press Enter to open the folder (or type N): ").strip().lower() != "n":
                open_path(args.dest)
        except Exception:
            pass
    return 0 if summary.verdict in ("safe", "scan_only", "icloud_only") else 1


if __name__ == "__main__":
    sys.exit(main())
