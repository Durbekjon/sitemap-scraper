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

from scrape_sitemaps import ORDER, START, columns_for, extract, fetch, load_sitemap, read_done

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
                    sm["done"] = len(read_done(d / "output" / sm["out"]))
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
        done = read_done(out)
        if done and list(next(iter(done.values())).keys()) != fields:
            done = {}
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
            row = dict.fromkeys(fields, "")
            if html is not None:
                row.update(extract(html, selectors))
            row[ORDER], row[START] = f"{stamp}-{index[url]}", url
            return row

        mode = "a" if done else "w"
        with out.open(mode, newline="", encoding="utf-8-sig" if mode == "w" else "utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            if mode == "w":
                w.writeheader()
            with ThreadPoolExecutor(TOTAL_WORKERS) as pool:
                futures = {pool.submit(work, u): u for u in todo}
                for fut in as_completed(futures):
                    try:
                        row = fut.result()
                    except _Stopped:
                        continue
                    except Exception:
                        sm["failed"] += 1
                        continue
                    w.writerow(row)
                    f.flush()
                    done[futures[fut]] = row
                    sm["done"] = len(done)

        with out.open("w", newline="", encoding="utf-8-sig") as f:  # sitemap order
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(done[u] for u in urls if u in done)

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
                for row in csv.reader(f):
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
