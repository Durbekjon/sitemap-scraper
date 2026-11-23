"""Scrape engine for the desktop app: storage of scrapes, running, export.

No GUI code here. A "scrape" is one folder of sitemap files the user picked;
it is copied into the app's data folder so it can be resumed later even if
the original folder is gone.
"""
import csv
import json
import os
import re
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from scrape_sitemaps import ORDER, START, columns_for, done_urls, extract_rows, fetch, load_sitemap

APP_NAME = "Sitemap Scraper By Durbek & Bek"  # fixed; there is no setting that changes it
# Folder where scrapes are stored. Kept under the first name of the app so that
# scrapes made before the rename are still listed.
DATA_NAME = "DURBEK_AND_BEK_SCRAPER"

PARALLEL_SITEMAPS = 5   # sitemaps scraped at the same time
TOTAL_WORKERS = 48      # pages fetched at the same time, across all sitemaps of a scrape
DELAY = 0.0
RETRIES = 3
TIMEOUT = 30
XLSX_CELL_LIMIT = 32767
XLSX_ROW_LIMIT = 1_000_000


def data_dir():
    override = os.environ.get("DBS_DATA_DIR")
    if override:
        base = Path(override)
    elif sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home()) / DATA_NAME
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / DATA_NAME
    else:
        base = Path.home() / ("." + DATA_NAME)
    (base / "scrapes").mkdir(parents=True, exist_ok=True)
    return base


def scan_folder(folder):
    """Validate every .txt/.json file in a folder.
    Returns (valid, invalid): valid sitemaps as dicts, invalid as (file, reason)."""
    valid, invalid, seen = [], [], set()
    def natural(p):  # ..._6 before ..._55
        return [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", p.name)]

    for f in sorted(Path(folder).iterdir(), key=natural):
        if not f.is_file() or f.suffix.lower() not in (".txt", ".json"):
            continue
        try:
            sid, urls, selectors = load_sitemap(f)
        except json.JSONDecodeError:
            invalid.append((f.name, "not a sitemap (not valid JSON)"))
            continue
        except Exception as e:
            invalid.append((f.name, f"not a usable sitemap ({e})"))
            continue
        if sid in seen:
            invalid.append((f.name, f"same sitemap _id as another file ({sid})"))
            continue
        seen.add(sid)
        valid.append({
            "path": str(f), "name": f.name, "id": sid,
            "out": re.sub(r"[^\w.-]+", "_", sid) + ".csv",
            "total": len(urls), "selectors": len(selectors),
            "done": 0, "failed": 0, "status": "ready",
        })
    return valid, invalid


SORT_LIMIT = 80 * 1024 * 1024   # results files up to this size are put back in sitemap order
_SORT_LOCK = threading.Lock()   # one file at a time, to keep memory use low


def _count_done(scrape_dir, sm):
    try:
        _, _, selectors = load_sitemap(scrape_dir / "sitemaps" / sm["name"])
        return len(done_urls(scrape_dir / "output" / sm["out"], [ORDER, START] + columns_for(selectors)))
    except Exception:
        return 0


def _restore_order(out, fields, urls):
    """Rewrite the results in the sitemap's URL order (rows arrive in the
    order pages finish downloading). Very large files are left as they are;
    rows of one URL are always together and the order column still sorts them."""
    if out.stat().st_size > SORT_LIMIT:
        return
    with _SORT_LOCK:
        index = {u: i for i, u in enumerate(urls)}
        col = fields.index(START)
        with out.open(newline="", encoding="utf-8-sig") as f:
            reader = csv.reader(f)
            next(reader, None)
            rows = [r for r in reader if len(r) > col]
        rows.sort(key=lambda r: index.get(r[col], len(index)))   # stable: keeps table rows in page order
        tmp = out.with_suffix(".tmp")
        with tmp.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(fields)
            w.writerows(rows)
        tmp.replace(out)


class Store:
    def __init__(self):
        self.root = data_dir() / "scrapes"
        self.lock = threading.Lock()

    def dir(self, scrape):
        return self.root / scrape["id"]

    def load_all(self):
        scrapes = []
        for d in self.root.iterdir():
            meta = d / "scrape.json"
            if not meta.exists():
                continue
            try:
                s = json.loads(meta.read_text(encoding="utf-8"))
            except Exception:
                continue
            # the app was closed while this one was running
            if s["status"] == "running":
                s["status"] = "paused"
            for sm in s["sitemaps"]:
                if sm["status"] in ("running", "queued"):
                    sm["status"] = "paused"
                if sm["status"] != "done":
                    sm["done"] = _count_done(d, sm)
            scrapes.append(s)
        return sorted(scrapes, key=lambda s: s["id"], reverse=True)

    def create(self, folder, valid):
        now = datetime.now()
        sid = now.strftime("%Y%m%d-%H%M%S")
        d = self.root / sid
        (d / "sitemaps").mkdir(parents=True)
        (d / "output").mkdir()
        sitemaps = []
        for v in valid:
            shutil.copyfile(v["path"], d / "sitemaps" / v["name"])
            sitemaps.append({k: v[k] for k in v if k != "path"})
        scrape = {
            "id": sid, "name": Path(folder).name, "source": str(folder),
            "created": now.strftime("%Y-%m-%d %H:%M"), "status": "ready",
            "sitemaps": sitemaps,
        }
        self.save(scrape)
        return scrape

    def save(self, scrape):
        with self.lock:
            meta = self.dir(scrape) / "scrape.json"
            tmp = meta.with_suffix(".tmp")
            tmp.write_text(json.dumps(scrape, indent=2), encoding="utf-8")
            tmp.replace(meta)

    def delete(self, scrape):
        shutil.rmtree(self.dir(scrape), ignore_errors=True)


class _Stopped(Exception):
    pass


class Runner:
    """Runs scrapes in background threads. Progress is written into the
    scrape dicts themselves (sm["done"], sm["status"], ...); the GUI just
    re-reads them on a timer."""

    def __init__(self, store):
        self.store = store
        self.stops = {}

    def is_running(self, scrape):
        return scrape["id"] in self.stops

    def start(self, scrape):
        if self.is_running(scrape):
            return
        stop = threading.Event()
        self.stops[scrape["id"]] = stop
        scrape["status"] = "running"
        for sm in scrape["sitemaps"]:
            if sm["status"] != "done":
                sm["status"], sm["failed"] = "queued", 0
                sm.pop("error", None)
        self.store.save(scrape)
        threading.Thread(target=self._run, args=(scrape, stop), daemon=True).start()

    def stop(self, scrape):
        ev = self.stops.get(scrape["id"])
        if ev:
            ev.set()

    def stop_all(self):
        for ev in list(self.stops.values()):
            ev.set()

    def _run(self, scrape, stop):
        gate = threading.Semaphore(TOTAL_WORKERS)
        todo = [sm for sm in scrape["sitemaps"] if sm["status"] != "done"]

        def one(sm):
            try:
                self._run_sitemap(scrape, sm, stop, gate)
            except Exception as e:
                sm["status"], sm["error"] = "error", str(e)

        try:
            with ThreadPoolExecutor(PARALLEL_SITEMAPS) as pool:
                list(pool.map(one, todo))
        finally:
            states = {sm["status"] for sm in scrape["sitemaps"]}
            if states == {"done"}:
                scrape["status"] = "done"
            else:
                scrape["status"] = "paused" if stop.is_set() else "incomplete"
            self.store.save(scrape)
            self.stops.pop(scrape["id"], None)

    def _run_sitemap(self, scrape, sm, stop, gate):
        if stop.is_set():
            sm["status"] = "paused"
            return
        sm["status"] = "running"
        d = self.store.dir(scrape)
        _, urls, selectors = load_sitemap(d / "sitemaps" / sm["name"])
        fields = [ORDER, START] + columns_for(selectors)
        out = d / "output" / sm["out"]
        done = done_urls(out, fields)   # only the URLs: rows stay on disk, not in memory
        todo = [u for u in urls if u not in done]
        sm["total"], sm["done"], sm["failed"] = len(urls), len(done), 0
        stamp = int(time.time())
        index = {u: i + 1 for i, u in enumerate(urls)}

        def work(url):
            if stop.is_set():
                raise _Stopped()
            with gate:
                if stop.is_set():
                    raise _Stopped()
                try:
                    html, _reason = fetch(url, RETRIES, TIMEOUT, stop.is_set)
                except Exception:
                    if stop.is_set():
                        raise _Stopped()
                    raise
                if DELAY:
                    time.sleep(DELAY)
            found = extract_rows(html, selectors) if html is not None else [{}]
            blank = dict.fromkeys(fields, "")
            return [{**blank, **r, ORDER: f"{stamp}-{index[url]}", START: url} for r in found]

        mode = "a" if done else "w"
        with out.open(mode, newline="", encoding="utf-8-sig" if mode == "w" else "utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            if mode == "w":
                w.writeheader()
            with ThreadPoolExecutor(TOTAL_WORKERS) as pool:
                futures = {pool.submit(work, u): u for u in todo}
                for fut in as_completed(futures):
                    try:
                        rows = fut.result()
                    except _Stopped:
                        continue
                    except Exception:
                        sm["failed"] += 1
                        continue
                    w.writerows(rows)
                    f.flush()
                    done.add(futures[fut])
                    sm["done"] = len(done)
                    sm["rows"] = sm.get("rows", 0) + len(rows)

        _restore_order(out, fields, urls)

        if len(done) == len(urls):
            sm["status"] = "done"
        else:
            sm["status"] = "paused" if stop.is_set() else "incomplete"
        self.store.save(scrape)


def export(store, scrape, dest, fmt):
    """Write one file per sitemap into a new folder inside dest.
    fmt is "csv" or "xlsx". Returns (folder, files_written, cells_truncated)."""
    folder = Path(dest) / f"{scrape['name']}_{scrape['id']}_{fmt}"
    folder.mkdir(parents=True, exist_ok=True)
    written, truncated = 0, 0
    for sm in scrape["sitemaps"]:
        src = store.dir(scrape) / "output" / sm["out"]
        if not src.exists():
            continue
        if fmt == "csv":
            shutil.copyfile(src, folder / sm["out"])
        else:
            from openpyxl import Workbook
            from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
            wb = Workbook(write_only=True)
            ws = wb.create_sheet("data")
            with src.open(newline="", encoding="utf-8-sig") as f:
                header = None
                for n, row in enumerate(csv.reader(f)):
                    if header is None:
                        header = row
                    elif n % XLSX_ROW_LIMIT == 0:   # Excel sheets hold about a million rows
                        ws = wb.create_sheet(f"data{n // XLSX_ROW_LIMIT + 1}")
                        ws.append(header)
                    clean = []
                    for v in row:
                        v = ILLEGAL_CHARACTERS_RE.sub("", v)
                        if len(v) > XLSX_CELL_LIMIT:
                            v, truncated = v[:XLSX_CELL_LIMIT], truncated + 1
                        clean.append(v)
                    ws.append(clean)
            wb.save(folder / (Path(sm["out"]).stem + ".xlsx"))
        written += 1
    return folder, written, truncated
