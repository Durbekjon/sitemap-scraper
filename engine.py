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
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from scrape_sitemaps import (
    ORDER, START, BeautifulSoup, PARSER, FLARESOLVERR_URL,
    columns_for, done_urls, extract_rows, fetch, load_sitemap,
    _has_click_selectors, _extract_clicked, needs_crawl, crawl_rows,
    fetch_clicked_static, LOG_SINK, log_event,
)
import scrape_sitemaps as _ss
import traceback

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


def _settings_path():
    return data_dir() / "settings.json"


def load_settings():
    try:
        return json.loads(_settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def get_proxy():
    return load_settings().get("proxy", "")


def set_proxy(proxy):
    """Save the proxy (e.g. socks5://127.0.0.1:40000; "" for none) and use it now."""
    import scrape_sitemaps
    proxy = (proxy or "").strip()
    settings = load_settings()
    settings["proxy"] = proxy
    _settings_path().write_text(json.dumps(settings, indent=2), encoding="utf-8")
    scrape_sitemaps.PROXY = proxy


def apply_settings():
    import scrape_sitemaps
    scrape_sitemaps.PROXY = get_proxy()


def scan_folder(folder):
    """Validate every .txt/.json file in a folder (see scan_files)."""
    return scan_files(Path(folder).iterdir())


def scan_files(files):
    """Validate the given .txt/.json sitemap files.
    Returns (valid, invalid): valid sitemaps as dicts, invalid as (file, reason)."""
    valid, invalid, seen, names = [], [], set(), set()
    def natural(p):  # ..._6 before ..._55
        return [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", p.name)]

    for f in sorted({Path(f) for f in files}, key=natural):
        if not f.is_file() or f.suffix.lower() not in (".txt", ".json"):
            continue
        if f.name in names:
            invalid.append((f.name, "another chosen file has the same name"))
            continue
        names.add(f.name)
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


def _source_name(source):
    if isinstance(source, (list, tuple)):
        paths = [Path(p) for p in source]
        return paths[0].stem if len(paths) == 1 else paths[0].parent.name
    return Path(source).name


def _source_text(source):
    if isinstance(source, (list, tuple)):
        return "; ".join(str(p) for p in source)
    return str(source)


# ------------------------------------------------------------ FlareSolverr --

FLARESOLVERR_CONTAINER = "flaresolverr"
FLARESOLVERR_IMAGE = "ghcr.io/flaresolverr/flaresolverr:latest"


def _no_window():
    # keep console windows from flashing up on Windows
    return {"creationflags": 0x08000000} if sys.platform == "win32" else {}


def _docker_exe():
    exe = shutil.which("docker")
    if exe:
        return exe
    for c in ("/usr/local/bin/docker", "/opt/homebrew/bin/docker",
              "/Applications/Docker.app/Contents/Resources/bin/docker",
              r"C:\Program Files\Docker\Docker\resources\bin\docker.exe"):
        if Path(c).exists():
            return c
    return None


def _docker(*args, timeout=20):
    exe = _docker_exe()
    if not exe:
        return None
    try:
        return subprocess.run([exe, *args], capture_output=True, text=True,
                              timeout=timeout, **_no_window())
    except (OSError, subprocess.TimeoutExpired):
        return None


def flaresolverr_running():
    """True if FlareSolverr is listening (or is turned off in the scraper).
    Only the port is checked: while it is busy scraping, FlareSolverr can take
    many seconds to answer a request, but its port still opens at once."""
    if not FLARESOLVERR_URL:
        return True
    import socket
    from urllib.parse import urlparse
    u = urlparse(FLARESOLVERR_URL)
    for _ in range(2):
        try:
            with socket.create_connection((u.hostname, u.port or 80), timeout=3):
                return True
        except OSError:
            time.sleep(1)
    return False


def docker_installed():
    return _docker_exe() is not None


def docker_download_url():
    import platform
    if sys.platform == "darwin":
        arch = "arm64" if platform.machine() == "arm64" else "amd64"
        return f"https://desktop.docker.com/mac/main/{arch}/Docker.dmg"
    if sys.platform == "win32":
        return "https://desktop.docker.com/win/main/amd64/Docker%20Desktop%20Installer.exe"
    return "https://docs.docker.com/desktop/"


def _brew_exe():
    for c in (shutil.which("brew"), "/opt/homebrew/bin/brew", "/usr/local/bin/brew"):
        if c and Path(c).exists():
            return c
    return None


def docker_install_command():
    """Shell command that installs Docker Desktop, or None if this computer has no
    package manager we can use (Homebrew on Mac, winget on Windows)."""
    if sys.platform == "darwin":
        brew = _brew_exe()
        return f'"{brew}" install --cask docker' if brew else None
    if sys.platform == "win32":
        if shutil.which("winget"):
            return ("winget install -e --id Docker.DockerDesktop "
                    "--accept-package-agreements --accept-source-agreements")
    return None


def run_install_in_terminal(cmd):
    """Run the install command in a visible terminal window, so the user can see it
    and type their password if asked. Returns False if it could not be opened."""
    try:
        if sys.platform == "darwin":
            script = cmd.replace("\\", "\\\\").replace('"', '\\"')
            return subprocess.run(["osascript", "-e",
                f'tell application "Terminal" to do script "{script}"',
                "-e", 'tell application "Terminal" to activate']).returncode == 0
        if sys.platform == "win32":
            subprocess.Popen(["cmd", "/c", "start", "Install Docker", "cmd", "/k", cmd])
            return True
    except OSError:
        pass
    return False


def docker_running():
    r = _docker("info", timeout=15)
    return bool(r) and r.returncode == 0


def launch_docker():
    """Ask the OS to start Docker Desktop. Returns False if it cannot be found."""
    try:
        if sys.platform == "darwin":
            return subprocess.run(["open", "-a", "Docker"]).returncode == 0
        if sys.platform == "win32":
            exe = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Docker/Docker/Docker Desktop.exe"
            if not exe.exists():
                return False
            subprocess.Popen([str(exe)], **_no_window())
            return True
        return subprocess.run(["systemctl", "--user", "start", "docker-desktop"]).returncode == 0
    except OSError:
        return False


def flaresolverr_exe():
    """Path of a native FlareSolverr program (the Windows release zip), or None.
    Running it directly is much lighter than Docker on slow computers."""
    names = ("flaresolverr.exe",) if sys.platform == "win32" else ("flaresolverr",)
    exe = shutil.which("flaresolverr")
    if exe:
        return exe
    app_dir = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
    roots = [app_dir, Path.home(), Path("C:/"),
             Path(os.environ.get("LOCALAPPDATA", "")), Path(os.environ.get("ProgramFiles", ""))]
    for root in roots:
        for folder in ("", "flaresolverr", "FlareSolverr", "flaresolverr/flaresolverr", "FlareSolverr/flaresolverr"):
            for name in names:
                p = root / folder / name
                if p.is_file():
                    return str(p)
    return None


def launch_flaresolverr_exe():
    """Start the native FlareSolverr program. Returns False if there is none."""
    exe = flaresolverr_exe()
    if not exe:
        return False
    try:
        subprocess.Popen([exe], cwd=str(Path(exe).parent),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **_no_window())
        return True
    except OSError:
        return False


def start_flaresolverr():
    """Start the FlareSolverr container, creating it if needed.
    Returns (ok, message). The first creation downloads the image (can take minutes)."""
    r = _docker("start", FLARESOLVERR_CONTAINER)
    if r and r.returncode == 0:
        return True, ""
    r = _docker("run", "-d", "--name", FLARESOLVERR_CONTAINER, "-p", "8191:8191",
                "--restart", "unless-stopped", FLARESOLVERR_IMAGE, timeout=900)
    if r and r.returncode == 0:
        return True, ""
    return False, (r.stderr.strip() if r else "docker did not respond")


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

    def create(self, source, valid):
        """source: the folder or file(s) the sitemaps came from (used for the name)."""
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
            "id": sid, "name": _source_name(source), "source": _source_text(source),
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


class ScrapeLog:
    """The scrape's log file (scrape.log in its folder): everything that
    happens while it runs, one timestamped line per event."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()

    def write(self, msg, where=""):
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        thread = threading.current_thread().name
        line = f"{stamp} [{thread}]" + (f" [{where}]" if where else "") + f" {msg}"
        text = "\n".join(l if i == 0 else "    " + l for i, l in enumerate(line.splitlines())) + "\n"
        with self.lock:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(text)


def log_path(store, scrape):
    return store.dir(scrape) / "scrape.log"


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
                sm.pop("last_error", None)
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
        slog = ScrapeLog(log_path(self.store, scrape))
        slog.write(f"=== run started: scrape \"{scrape['name']}\", {len(todo)} sitemaps to do "
                   f"(of {len(scrape['sitemaps'])}); workers {TOTAL_WORKERS}, parallel sitemaps "
                   f"{PARALLEL_SITEMAPS}, retries {RETRIES}, timeout {TIMEOUT}s, delay {DELAY}s; "
                   f"FlareSolverr {_ss.FLARESOLVERR_URL or 'off'}; proxy {_ss.PROXY or 'off'}")

        def one(sm):
            try:
                self._run_sitemap(scrape, sm, stop, gate, slog)
            except Exception as e:
                sm["status"], sm["error"] = "error", str(e)
                slog.write(f"sitemap stopped with an error: {type(e).__name__}: {e}\n"
                           + traceback.format_exc(), sm["name"])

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
            slog.write(f"=== run ended: {scrape['status']}" + "".join(
                f"\n{sm['name']}: {sm['status']}, {sm.get('done', 0)}/{sm.get('total', 0)} URLs done, "
                f"{sm.get('failed', 0)} failed, {sm.get('rows', 0)} rows" for sm in scrape["sitemaps"]))

    def _run_sitemap(self, scrape, sm, stop, gate, slog):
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
        types = sorted({x["type"] for x in selectors})
        slog.write(f"sitemap started: {len(urls)} URLs, {len(done)} already done, {len(todo)} to do; "
                   f"{len(selectors)} selectors ({', '.join(types)})", sm["name"])

        use_clicks = _has_click_selectors(selectors)
        _click_ids_set = {s["id"] for s in selectors if s["type"] == "SelectorElementClick"}
        _leaf_ids = frozenset(
            s["id"] for s in selectors
            if s["type"] != "SelectorElementClick"
            and any(p in _click_ids_set for p in s.get("parentSelectors", ["_root"]))
        )

        crawl = needs_crawl(selectors)
        slog.write("method: " + ("crawl (follows links / pagination)" if crawl else
                                 "clicks (FlareSolverr, then the browser)" if use_clicks else
                                 "plain page fetch"), sm["name"])

        def page_html(u):
            """A linked page's HTML, or None if it is gone or fails."""
            try:
                return fetch(u, RETRIES, TIMEOUT, stop.is_set)[0]
            except Exception:
                return None

        def work(url):
            LOG_SINK.set(lambda m: slog.write(m, sm["name"]))
            if stop.is_set():
                raise _Stopped()
            t0 = time.time()
            log_event(f"page {index[url]}/{len(urls)} start: {url}")
            with gate:
                if stop.is_set():
                    raise _Stopped()
                if crawl:
                    html, _reason = fetch(url, RETRIES, TIMEOUT, stop.is_set)
                    found = crawl_rows(url, html, selectors, page_html, stop.is_set) if html is not None else [{}]
                elif use_clicks:
                    found = fetch_clicked_static(url, selectors, TIMEOUT)
                    static_ok = found is not None
                    if not static_ok:
                        from scrape_sitemaps import _fetch_browser_rows, _LAST_STATIC_ERROR
                        log_event(f"FlareSolverr path did not work, using the browser: {url}")
                        try:
                            found = _fetch_browser_rows(url, selectors, TIMEOUT, stop.is_set)
                        except Exception as e:
                            why = _LAST_STATIC_ERROR.pop(url, "")
                            raise RuntimeError(f"{e}" + (f" (FlareSolverr: {why})" if why else "")) from e
                else:
                    try:
                        html, _reason = fetch(url, RETRIES, TIMEOUT, stop.is_set)
                    except Exception:
                        if stop.is_set():
                            raise _Stopped()
                        raise
                    found = extract_rows(html, selectors) if html is not None else [{}]
                if DELAY:
                    time.sleep(DELAY)
            filled = sum(1 for r in found for v in r.values() if v)
            log_event(f"page {index[url]}/{len(urls)} done in {time.time() - t0:.1f}s: "
                      f"{len(found)} rows, {filled} filled cells: {url}")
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
                    except Exception as e:
                        sm["failed"] += 1
                        sm["last_error"] = f"{type(e).__name__}: {e}"[:500]   # why the last page failed
                        slog.write(f"page FAILED: {futures[fut]}: {type(e).__name__}: {e}\n"
                                   + "".join(traceback.format_exception(type(e), e, e.__traceback__)),
                                   sm["name"])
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
        slog.write(f"sitemap {sm['status']}: {sm['done']}/{len(urls)} URLs done, {sm['failed']} failed, "
                   f"{sm.get('rows', 0)} rows in total", sm["name"])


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
