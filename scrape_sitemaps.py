#!/usr/bin/env python3
"""
Batch runner for Web Scraper (webscraper.io) sitemap files.

Put sitemap files (.txt or .json, as exported from Web Scraper) into the
"sitemaps" folder next to this script, then run:

    python3 scrape_sitemaps.py

Sitemaps are processed 5 at a time (--parallel); as soon as one finishes the
next one in the folder starts. For each sitemap it fetches every startUrl, applies the
selectors, and writes output/<sitemap _id>.csv with the same columns Web
Scraper exports. A finished sitemap is moved to "done". If a run is
interrupted or some URLs fail, just run it again: it continues where it
stopped and only fetches what is missing.

Supports flat sitemaps (all selectors directly under _root) with selector
types SelectorText, SelectorHTML, SelectorElementAttribute, SelectorLink,
SelectorImage and SelectorTable. Sitemaps that need clicking, scrolling, pagination or nested
selectors are skipped with a message instead of being scraped wrongly.

Requires: pip3 install beautifulsoup4 lxml urllib3 certifi
"""
import argparse
import csv
import json
import re
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

try:
    from bs4 import BeautifulSoup
except ImportError:
    sys.exit("Missing dependency. Run:  pip3 install beautifulsoup4 lxml")

try:
    import certifi
    import urllib3
except ImportError:
    sys.exit("Missing dependency. Run:  pip3 install urllib3 certifi")

CA_FILE = certifi.where()  # bundled certificates, so HTTPS also works inside the packaged app

try:  # optional fast path, see _extract_fast()
    import lxml.html
    from cssselect import HTMLTranslator
    FAST = True
except ImportError:
    FAST = False

# scraped cells (HTML tables) can be far longer than csv's default 128 KB limit
csv.field_size_limit(2 ** 31 - 1)

try:
    import lxml  # noqa: F401
    PARSER = "lxml"
except ImportError:
    PARSER = "html.parser"

HERE = Path(__file__).resolve().parent
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)
SUPPORTED = {
    "SelectorText", "SelectorHTML", "SelectorElementAttribute",
    "SelectorLink", "SelectorImage", "SelectorTable",
}
GONE = {404, 410}  # page does not exist: record an empty row, don't retry
ORDER, START = "web-scraper-order", "web-scraper-start-url"
GATE = threading.Semaphore(48)  # replaced in main() from --workers


# ---------------------------------------------------------------- sitemap --

def load_sitemap(path):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    urls = data.get("startUrl") or []
    if isinstance(urls, str):
        urls = [urls]
    selectors = data.get("selectors") or []
    if not urls or not selectors:
        raise ValueError("no startUrl or no selectors")
    for s in selectors:
        if s.get("type") not in SUPPORTED:
            raise ValueError(f"selector {s.get('id')}: type {s.get('type')} is not supported")
        if s.get("parentSelectors", ["_root"]) != ["_root"]:
            raise ValueError(f"selector {s.get('id')}: nested selectors are not supported")
    # keep order, drop duplicate URLs
    urls = list(dict.fromkeys(u.strip() for u in urls if u and u.strip()))
    return data.get("_id") or path.stem, urls, selectors


def table_columns(sel):
    return [c["name"] for c in sel.get("columns", []) if c.get("extract", True)]


def columns_for(selectors):
    cols = []
    for s in selectors:
        if s["type"] == "SelectorTable":
            cols.extend(table_columns(s))
            continue
        cols.append(s["id"])
        if s["type"] == "SelectorLink":
            cols.append(s["id"] + "-href")
        elif s["type"] == "SelectorImage":
            cols[-1] = s["id"] + "-src"
    return cols


# ------------------------------------------------------------- extraction --

def is_multiple(sel):
    return bool(sel.get("multiple")) or sel.get("multipleType") not in (None, "singleColumn")


def value_of(el, sel):
    t = sel["type"]
    if t == "SelectorHTML":
        v = el.decode_contents()
    elif t == "SelectorElementAttribute":
        v = el.get(sel.get("extractAttribute", ""), "")
    elif t == "SelectorImage":
        v = el.get("src", "")
    else:
        v = el.get_text()
    if isinstance(v, list):
        v = " ".join(v)
    v = (v or "").strip()
    rx = sel.get("regex")
    if rx:
        m = re.search(rx, v)
        v = m.group(0) if m else ""
    return v


def _fill(row, sel, found):
    key = sel["id"] + ("-src" if sel["type"] == "SelectorImage" else "")
    row[key] = "\n".join(value_of(e, sel) for e in found)
    if sel["type"] == "SelectorLink":
        row[sel["id"] + "-href"] = "\n".join(e.get("href", "") for e in found)


def extract_slow(html, selectors):
    """Reference implementation: build the whole page with BeautifulSoup."""
    soup = BeautifulSoup(html, PARSER)
    row = {}
    for sel in selectors:
        found = soup.select(sel["selector"])
        _fill(row, sel, found if is_multiple(sel) else found[:1])
    return row


_XPATH = {}


def _extract_fast(html, selectors):
    """Same result as extract_slow, several times faster on big pages: lxml
    finds the wanted elements, and only those small pieces go through
    BeautifulSoup (most of a page is usually content nobody selected)."""
    doc = lxml.html.document_fromstring(html)
    row = {}
    for sel in selectors:
        css = sel["selector"]
        if css not in _XPATH:
            _XPATH[css] = HTMLTranslator().css_to_xpath(css)
        found = doc.xpath(_XPATH[css])
        if not is_multiple(sel):
            found = found[:1]
        nodes = []
        for e in found:
            piece = lxml.html.tostring(e, encoding="unicode", with_tail=False)
            node = BeautifulSoup(piece, "lxml").find(e.tag)
            if node is None:
                raise ValueError("element lost when re-parsed")
            nodes.append(node)
        _fill(row, sel, nodes)
    return row


def _text(el):
    return el.text_content().strip()


def _table_rows(doc, sel):
    """Rows of a SelectorTable: one dict per data row, keyed by column name.
    Columns are matched to cells by the text of the header row, as Web Scraper does."""
    key = ("table", sel["selector"], sel.get("tableHeaderRowSelector"), sel.get("tableDataRowSelector"))
    if key not in _XPATH:
        tr = HTMLTranslator()
        _XPATH[key] = (
            tr.css_to_xpath(sel["selector"]),
            tr.css_to_xpath(sel.get("tableHeaderRowSelector") or "tr:nth-of-type(1)"),
            tr.css_to_xpath(sel.get("tableDataRowSelector") or "tr"),
        )
    table_xp, head_xp, data_xp = _XPATH[key]
    wanted = [(c["header"].strip(), c["name"]) for c in sel.get("columns", []) if c.get("extract", True)]
    out = []
    tables = doc.xpath(table_xp)
    for table in tables[:1]:
        head = table.xpath(head_xp)
        if not head:
            continue
        head = head[0]
        position = {}
        for i, cell in enumerate(head.xpath("./td|./th")):
            position.setdefault(_text(cell), i)
        for tr_el in table.xpath(data_xp):
            if tr_el is head:
                continue
            cells = tr_el.xpath("./td|./th")
            if not cells:
                continue
            out.append({name: (_text(cells[position[h]]) if h in position and position[h] < len(cells) else "")
                        for h, name in wanted})
    if not is_multiple(sel):
        out = out[:1]
    return out


def extract_rows(html, selectors):
    """All output rows for one page. A page gives one row, unless it has a
    table selector: then one row per table row, with the other columns repeated."""
    tables = [s for s in selectors if s["type"] == "SelectorTable"]
    rows = [extract(html, [s for s in selectors if s["type"] != "SelectorTable"])]
    if tables:
        if not FAST:
            raise RuntimeError("table selectors need the lxml and cssselect libraries")
        doc = lxml.html.document_fromstring(html)
        for sel in tables:
            found = _table_rows(doc, sel) or [dict.fromkeys(table_columns(sel), "")]
            rows = [{**base, **r} for base in rows for r in found]
    return rows


def extract(html, selectors):
    if FAST:
        try:
            return _extract_fast(html, selectors)
        except Exception:
            pass  # unusual selector or markup: use the reference implementation
    return extract_slow(html, selectors)


# ---------------------------------------------------------------- network --

_POOL = None
_POOL_LOCK = threading.Lock()
_COOL = {"until": 0.0, "step": 0}   # shared slow-down when the site says "too many requests"
THROTTLED = {429, 503}


def http():
    """One shared connection pool: connections are kept open and reused,
    which is several times faster than opening a new one for every page."""
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = urllib3.PoolManager(
                maxsize=128, cert_reqs="CERT_REQUIRED", ca_certs=CA_FILE, retries=False,
                headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip, deflate"})
        return _POOL


def cooldown_left():
    """Seconds all downloads are still paused for (0 when not paused)."""
    return max(0.0, _COOL["until"] - time.time())


def _slow_down():
    with _POOL_LOCK:
        if cooldown_left() == 0:
            _COOL["step"] = min(_COOL["step"] + 1, 5)
            _COOL["until"] = time.time() + 15 * 2 ** _COOL["step"]   # 30 s ... 8 min


def _pause(seconds, should_stop):
    end = time.time() + seconds
    while time.time() < end or cooldown_left():
        if should_stop and should_stop():
            raise RuntimeError("stopped")
        time.sleep(0.25)


def fetch(url, retries, timeout, should_stop=None):
    """Return (html, None) on success, (None, reason) when the page is gone
    for good; raise RuntimeError after the retries are used up."""
    last = ""
    for attempt in range(retries + 1):
        _pause(0, should_stop)
        try:
            r = http().request("GET", url, timeout=urllib3.Timeout(connect=10, read=timeout))
            if r.status == 200:
                if _COOL["step"] and time.time() > _COOL["until"] + 120:
                    _COOL["step"] = 0
                m = re.search(r"charset=([\w-]+)", r.headers.get("content-type", ""), re.I)
                try:
                    return r.data.decode(m.group(1) if m else "utf-8", errors="replace"), None
                except LookupError:
                    return r.data.decode("utf-8", errors="replace"), None
            if r.status in GONE:
                return None, f"HTTP {r.status}"
            last = f"HTTP {r.status}"
            if r.status in THROTTLED:
                _slow_down()
        except Exception as e:  # timeouts, connection resets, DNS...
            last = f"{type(e).__name__}: {e}"
        if attempt < retries:
            _pause(min(60, 3 * 2 ** attempt), should_stop)
    raise RuntimeError(last)


# ------------------------------------------------------------------- run ---

def read_done(csv_path):
    if not csv_path.exists():
        return {}
    with csv_path.open(newline="", encoding="utf-8-sig") as f:
        done = {}
        for r in csv.DictReader(f):
            if r.get(START):
                done.setdefault(r[START], []).append(r)
        return done


def done_urls(csv_path, fields):
    """URLs already saved in a results file (empty if its columns differ)."""
    if not csv_path.exists():
        return set()
    with csv_path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        if next(reader, None) != fields:
            return set()
        col = fields.index(START)
        return {r[col] for r in reader if len(r) > col and r[col]}


def run_sitemap(path, args):
    sid, urls, selectors = load_sitemap(path)

    def log(msg, **_):
        print(f"[{sid}] {msg}", flush=True)

    if args.limit:
        urls = urls[: args.limit]
    fields = [ORDER, START] + columns_for(selectors)
    out = args.output / f"{sid}.csv"
    failed_file = args.output / f"{sid}_failed.txt"
    done = read_done(out)
    if done and list(next(iter(done.values()))[0].keys()) != fields:
        log("existing CSV has different columns; starting it over")
        done = {}
    todo = [u for u in urls if u not in done]
    log(f"{len(urls)} URLs, {len(done)} already done, {len(todo)} to fetch")

    stamp = int(time.time())
    index = {u: i + 1 for i, u in enumerate(urls)}
    lock = threading.Lock()
    failed, gone = [], []

    def work(url):
        with GATE:  # shared by all sitemaps running in parallel
            html, reason = fetch(url, args.retries, args.timeout)
            time.sleep(args.delay)
        found = extract_rows(html, selectors) if html is not None else [{}]
        rows = [{**dict.fromkeys(fields, ""), **r, ORDER: f"{stamp}-{index[url]}", START: url} for r in found]
        return rows, reason

    mode = "a" if done else "w"
    with out.open(mode, newline="", encoding="utf-8-sig" if mode == "w" else "utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        if mode == "w":
            w.writeheader()
        with ThreadPoolExecutor(args.workers) as pool:
            futures = {pool.submit(work, u): u for u in todo}
            for n, fut in enumerate(as_completed(futures), 1):
                url = futures[fut]
                try:
                    rows, reason = fut.result()
                    with lock:
                        w.writerows(rows)
                        f.flush()
                        done[url] = rows
                    if reason:
                        gone.append((url, reason))
                except Exception as e:
                    failed.append((url, str(e)))
                if n % 25 == 0 or n == len(todo):
                    log(f"{n}/{len(todo)} fetched, {len(failed)} failed", flush=True)

    # rewrite in the sitemap's URL order
    with out.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for u in urls:
            w.writerows(done.get(u, ()))

    if failed:
        failed_file.write_text("".join(f"{u}\t{why}\n" for u, why in failed), encoding="utf-8")
    elif failed_file.exists():
        failed_file.unlink()

    empty = sum(1 for u in urls if u in done and not any(r[c] for r in done[u] for c in fields[2:]))
    log(f"saved {sum(len(v) for v in done.values())} rows for {len(done)} URLs -> {out}")
    if gone:
        log(f"{len(gone)} pages no longer exist (blank rows): " + ", ".join(u for u, _ in gone[:5])
              + (" ..." if len(gone) > 5 else ""))
    if empty:
        log(f"{empty} rows have no data in any column")
    if failed:
        log(f"{len(failed)} URLs FAILED, listed in {failed_file}. Run again to retry them.")
    return not failed


def main():
    p = argparse.ArgumentParser(description="Run Web Scraper sitemap files in a batch.")
    p.add_argument("--input", type=Path, default=HERE / "sitemaps", help="folder with sitemap files")
    p.add_argument("--output", type=Path, default=HERE / "output", help="folder for CSV files")
    p.add_argument("--done", type=Path, default=HERE / "done", help="finished sitemaps are moved here")
    p.add_argument("--parallel", type=int, default=5, help="sitemaps processed at the same time")
    p.add_argument("--workers", type=int, default=48,
                   help="pages fetched at the same time, in total across all sitemaps")
    p.add_argument("--delay", type=float, default=0.0, help="pause after each page, per worker (seconds)")
    p.add_argument("--retries", type=int, default=4)
    p.add_argument("--timeout", type=int, default=30)
    p.add_argument("--limit", type=int, default=0, help="only the first N URLs (for testing; sitemap is not moved)")
    args = p.parse_args()

    for d in (args.input, args.output, args.done):
        d.mkdir(parents=True, exist_ok=True)
    files = sorted(f for f in args.input.iterdir() if f.suffix.lower() in (".txt", ".json"))
    if not files:
        print(f"No sitemap files in {args.input}")
        return

    global GATE
    GATE = threading.Semaphore(max(1, args.workers))
    print(f"{len(files)} sitemap files, {args.parallel} at a time", flush=True)

    def one(path):
        print(f"[{path.name}] started", flush=True)
        try:
            ok = run_sitemap(path, args)
        except Exception as e:
            print(f"[{path.name}] SKIPPED: {e}", flush=True)
            return path.name, "skipped"
        if ok and not args.limit:
            shutil.move(str(path), str(args.done / path.name))
        return path.name, "done" if ok else "incomplete"

    with ThreadPoolExecutor(max(1, args.parallel)) as pool:
        results = list(pool.map(one, files))

    print("\nSummary")
    for name, state in results:
        print(f"  {state:<10} {name}")
    if any(s != "done" for _, s in results):
        sys.exit(1)


if __name__ == "__main__":
    main()
