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
import contextvars
import csv
import queue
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

try:
    from patchright.sync_api import sync_playwright as _sync_playwright
    _PATCHRIGHT = True
except Exception:  # missing, or broken in a packaged build
    _PATCHRIGHT = False

try:
    from camoufox.sync_api import Camoufox as _Camoufox
    _CAMOUFOX = True
except Exception:  # missing, or broken in a packaged build
    _CAMOUFOX = False

FLARESOLVERR_URL = "http://127.0.0.1:8191/v1"   # set to "" to disable
# FlareSolverr opens a Chrome for every request; too many at once and they all
# time out. Every FlareSolverr call waits for one of these slots.
PROXY = ""   # e.g. socks5://127.0.0.1:40000 (Cloudflare WARP): FlareSolverr and the browser go through it


def _with_proxy(payload):
    """A FlareSolverr command with the proxy added (for sessions.create; requests
    in a session use the session's proxy)."""
    if PROXY:
        payload["proxy"] = {"url": PROXY}
    return payload


def _fs_post(payload, timeout):
    import urllib.request, json as _json
    req = urllib.request.Request(
        FLARESOLVERR_URL, data=_json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return _json.loads(resp.read())


def _fs_get(url, timeout):
    """One page through FlareSolverr; FlareSolverr's reply. With a proxy the page
    is loaded in a short session: FlareSolverr ignores the proxy of a one-off
    request and would connect directly."""
    wait = max(timeout, 30)
    get = {"cmd": "request.get", "url": url, "maxTimeout": wait * 1000}
    if not PROXY:
        return _fs_post(get, wait + 30)
    created = _fs_post(_with_proxy({"cmd": "sessions.create"}), 60)
    if created.get("status") != "ok":
        return created
    try:
        return _fs_post({**get, "session": created["session"]}, wait + 30)
    finally:
        try:
            _fs_post({"cmd": "sessions.destroy", "session": created["session"]}, 60)
        except Exception:
            pass


class _AdaptiveSlots:
    """How many FlareSolverr sessions run at once. Starts at `start`; after
    `grow_after` pages in a row that the site accepted, one more (up to `most`);
    when the site refuses (autodoc does with too many sessions), one fewer
    (down to 1)."""

    def __init__(self, start=4, most=8, grow_after=3):
        self.limit, self.most, self.grow_after = start, most, grow_after
        self.busy, self.streak = 0, 0
        self.cond = threading.Condition()

    def __enter__(self):
        with self.cond:
            while self.busy >= self.limit:
                self.cond.wait()
            self.busy += 1
        return self

    def __exit__(self, *exc):
        with self.cond:
            self.busy -= 1
            self.cond.notify_all()

    def accepted(self):
        with self.cond:
            self.streak += 1
            if self.streak >= self.grow_after and self.limit < self.most:
                self.limit += 1
                self.streak = 0
                log_event(f"FlareSolverr: the site accepts, now {self.limit} sessions at once")
                self.cond.notify_all()

    def refused(self):
        with self.cond:
            self.streak = 0
            if self.limit > 1:
                self.limit -= 1
                log_event(f"FlareSolverr: the site refused, now {self.limit} sessions at once")


FS_SLOTS = _AdaptiveSlots()

# when the site refuses FlareSolverr's AJAX requests page after page, every
# page wastes minutes on refused sessions before the browser gets it: after
# REFUSED_PAGES_LIMIT pages in a row, send pages straight to the browser for
# REFUSED_PAUSE seconds, then try FlareSolverr again
REFUSED_PAGES_LIMIT, REFUSED_PAUSE = 2, 600
_REFUSED = {"streak": 0, "until": 0.0}
_REFUSED_LOCK = threading.Lock()


def _refusal_skip():
    with _REFUSED_LOCK:
        return time.time() < _REFUSED["until"]


def _note_refused_page(refused):
    with _REFUSED_LOCK:
        if not refused:
            _REFUSED["streak"] = 0
            return
        _REFUSED["streak"] += 1
        if _REFUSED["streak"] >= REFUSED_PAGES_LIMIT and time.time() >= _REFUSED["until"]:
            _REFUSED["until"] = time.time() + REFUSED_PAUSE
            log_event(f"FlareSolverr: the site refused {_REFUSED['streak']} pages in a row; "
                      f"pages go straight to the browser for the next {REFUSED_PAUSE // 60} minutes")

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
    "SelectorLink", "SelectorImage", "SelectorTable", "SelectorElementClick",
    "SelectorElement",
}
# selectors that are steps or containers, not columns
STRUCTURAL = {"SelectorElementClick", "SelectorElement", "SelectorElementScroll",
              "SelectorPagination", "SelectorSitemapXmlLink"}
PARENT = ("_parent_", "_parent")   # "the element itself" (Web Scraper accepts both)
GONE = {404, 410}  # page does not exist: record an empty row, don't retry
ORDER, START = "web-scraper-order", "web-scraper-start-url"
GATE = threading.Semaphore(48)  # replaced in main() from --workers


# -------------------------------------------------------------------- log --

# where log lines go for the page being scraped: set by the caller (the app
# writes them to the scrape's log file); nothing is logged when unset
LOG_SINK = contextvars.ContextVar("LOG_SINK", default=None)


def log_event(msg):
    sink = LOG_SINK.get()
    if sink is not None:
        try:
            sink(msg)
        except Exception:
            pass


def _in_context(fn):
    """fn for another thread, logging to the same place as this one."""
    ctx = contextvars.copy_context()
    return lambda *a, **k: ctx.copy().run(fn, *a, **k)


# ---------------------------------------------------------------- sitemap --

def load_sitemap(path):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    urls = data.get("startUrl") or []
    if isinstance(urls, str):
        urls = [urls]
    selectors = data.get("selectors") or []
    if not urls or not selectors:
        raise ValueError("no startUrl or no selectors")
    # any selector type and any nesting is accepted: types this app does not
    # know are read as text, and selectors under links are read on the linked pages
    for sel in selectors:
        sel.setdefault("selector", "")
        sel.setdefault("parentSelectors", ["_root"])
    # keep order, drop duplicate URLs
    urls = list(dict.fromkeys(u.strip() for u in urls if u and u.strip()))
    return data.get("_id") or path.stem, urls, selectors


def table_columns(sel):
    return [c["name"] for c in sel.get("columns", []) if c.get("extract", True)]


def columns_for(selectors):
    cols = []
    for s in selectors:
        if s["type"] in STRUCTURAL:
            continue
        if s["type"] == "SelectorTable":
            cols.extend(table_columns(s))
            continue
        cols.append(s["id"])
        if s["type"] in ("SelectorLink", "SelectorPopupLink"):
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
    elif t == "SelectorElementStyle":
        want = (sel.get("extractStyle") or "").strip().lower()
        v = ""
        for part in (el.get("style") or "").split(";"):
            k, _, val = part.partition(":")
            if k.strip().lower() == want:
                v = val.strip()
    elif t == "SelectorGroup" and sel.get("extractAttribute"):
        v = el.get(sel["extractAttribute"], "")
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


def _has_elements(selectors):
    return any(s["type"] == "SelectorElement" for s in selectors)


def extract_tree(html, selectors):
    """Rows for a sitemap with SelectorElement selectors, as Web Scraper does it:
    each element found gives its own row, filled by the selectors under it.
    Click selectors are steps, not data: what is under them is read in their
    parent's place (the clicks were already done in the browser).
    At one level, single values are repeated on every row, and 'multiple'
    selectors are lined up with the element rows by position (the 1st title goes
    with the 1st product); with no element selector there, they are joined."""
    soup = BeautifulSoup(html, PARSER)
    kids = {}
    for sel in selectors:
        for p in sel.get("parentSelectors", ["_root"]):
            kids.setdefault(p, []).append(sel)

    def level(parent_id):
        """Data and element selectors that belong to parent_id, looking through clicks."""
        out = []
        for sel in kids.get(parent_id, []):
            if sel["type"] == "SelectorElementClick":
                out.extend(level(sel["id"]))
            else:
                out.append(sel)
        return out

    def find(ctx, sel):
        css = sel["selector"].strip()
        found = [ctx] if css in PARENT else ctx.select(css)
        return found if is_multiple(sel) else found[:1]

    def rows_in(ctx, parent_id):
        sels = level(parent_id)
        shared, lists, element_rows, tables = {}, {}, [], []
        for sel in sels:
            if sel["type"] == "SelectorElement":
                for el in find(ctx, sel):
                    element_rows.extend(rows_in(el, sel["id"]))
            elif sel["type"] == "SelectorTable":
                tables.append(sel)
            else:
                found = find(ctx, sel)
                key = sel["id"] + ("-src" if sel["type"] == "SelectorImage" else "")
                vals = [value_of(e, sel) for e in found]
                hrefs = [e.get("href", "") for e in found] if sel["type"] == "SelectorLink" else None
                if is_multiple(sel) and any(s["type"] == "SelectorElement" for s in sels):
                    lists[key] = vals
                    if hrefs is not None:
                        lists[sel["id"] + "-href"] = hrefs
                else:
                    shared[key] = "\n".join(vals)
                    if hrefs is not None:
                        shared[sel["id"] + "-href"] = "\n".join(hrefs)
        n = max([len(element_rows)] + [len(v) for v in lists.values()])
        rows = [] if n else [shared]
        for i in range(n):
            row = dict(shared)
            for key, vals in lists.items():
                row[key] = vals[i] if i < len(vals) else ""
            if i < len(element_rows):
                row.update(element_rows[i])
            rows.append(row)
        if tables:   # as in extract_rows: one row per table row, the rest repeated
            if not FAST:
                raise RuntimeError("table selectors need the lxml and cssselect libraries")
            doc = lxml.html.document_fromstring(str(ctx))
            for sel in tables:
                found = _table_rows(doc, sel) or [dict.fromkeys(table_columns(sel), "")]
                rows = [{**base, **r} for base in rows for r in found]
        return rows

    return rows_in(soup, "_root")


def extract_rows(html, selectors):
    """All output rows for one page. A page gives one row, unless it has a
    table selector: then one row per table row, with the other columns repeated."""
    if _has_elements(selectors):
        return extract_tree(html, selectors)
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


# ---------------------------------------------------------------- crawling --

LINKS = {"SelectorLink", "SelectorPopupLink", "SelectorPagination", "SelectorSitemapXmlLink"}
_BASIC = {"SelectorText", "SelectorHTML", "SelectorElementAttribute", "SelectorLink",
          "SelectorImage", "SelectorTable", "SelectorElementClick", "SelectorElement"}
MAX_PAGES = 5000   # pages followed from one start URL at most


def _children(selectors):
    kids = {}
    for sel in selectors:
        for p in sel.get("parentSelectors") or ["_root"]:
            kids.setdefault(p, []).append(sel)
    return kids


def needs_crawl(selectors):
    """True if the sitemap opens other pages (links with selectors under them,
    pagination, sitemap.xml) or uses selector types the fast paths don't read."""
    kids = _children(selectors)
    for sel in selectors:
        t = sel["type"]
        if t not in _BASIC:
            return True
        if t == "SelectorLink" and kids.get(sel["id"]):
            return True
    return False


def _xml_urls(xml, get_html, seen, depth=0):
    """Page URLs in a sitemap.xml, following sitemap indexes."""
    locs = [m.strip() for m in re.findall(r"<loc>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</loc>", xml or "", re.S)]
    if "<sitemapindex" in (xml or "") and depth < 3:
        out = []
        for u in locs:
            if u not in seen:
                seen.add(u)
                out += _xml_urls(get_html(u), get_html, seen, depth + 1)
        return out
    return locs


def crawl_rows(start_url, html, selectors, get_html, should_stop=None):
    """Rows for any sitemap, as Web Scraper makes them: elements give one row
    each, and links, pagination and sitemap.xml selectors open their pages, whose
    rows are read with the selectors under them. Click and scroll selectors are
    read from the page as it is (their parent's place). get_html(url) returns a
    page's HTML or None."""
    from urllib.parse import urljoin
    kids = _children(selectors)
    visited = {start_url}
    budget = {"left": MAX_PAGES}

    def level(parent_id, seen=()):
        out = []
        for sel in kids.get(parent_id, []):
            if sel["type"] == "SelectorElementClick" and sel["id"] not in seen:
                out.extend(level(sel["id"], seen + (sel["id"],)))
            else:
                out.append(sel)
        return out

    def find(ctx, sel):
        css = (sel.get("selector") or "").strip()
        if css in PARENT:
            found = [ctx]
        elif not css:
            found = []
        else:
            try:
                found = ctx.select(css)
            except Exception:
                found = []
        if sel["type"] == "SelectorGroup":
            return found
        return found if is_multiple(sel) or sel["type"] == "SelectorPagination" else found[:1]

    def fetch_all(urls):
        urls = [u for u in urls if u]
        if not urls:
            return []
        with ThreadPoolExecutor(min(6, len(urls))) as pool:
            pages = list(zip(urls, pool.map(_in_context(get_html), urls)))
        for u, page in pages:
            if not page:
                log_event(f"crawl: could not load linked page: {u}")
        return pages

    def new_urls(urls):
        out = []
        for u in urls:
            if u in visited or budget["left"] <= 0:
                continue
            visited.add(u)
            budget["left"] -= 1
            out.append(u)
        return out

    def link_targets(ctx, sel, base):
        if sel["type"] == "SelectorSitemapXmlLink":
            xml_urls = sel.get("sitemapXmlUrls") or []
            if isinstance(xml_urls, str):
                xml_urls = [xml_urls]
            if not xml_urls:
                xml_urls = [urljoin(base, "/sitemap.xml")]
            found = []
            for _, xml in fetch_all(xml_urls):
                found += _xml_urls(xml, get_html, set(xml_urls))
            rx = sel.get("sitemapXmlUrlRegex")
            if rx:
                found = [u for u in found if re.search(rx, u)]
            return [(None, u) for u in found]
        out = []
        for el in find(ctx, sel):
            a = el if el.name == "a" or el.get("href") else (el.find("a", href=True) or el)
            href = (a.get("href") or a.get("data-href") or "").strip()
            if not href or href.startswith(("javascript:", "mailto:", "tel:", "#")):
                continue
            out.append((el, urljoin(base, href).split("#")[0]))
        return out

    def rows_in(ctx, parent_id, base):
        if should_stop and should_stop():
            raise RuntimeError("stopped")
        # pagination last, so a page's own rows come before the next page's
        sels = sorted(level(parent_id), key=lambda x: x["type"] == "SelectorPagination")
        shared, lists, element_rows, followed, tables = {}, {}, [], [], []
        pages = []   # rows of further pagination pages: rows of their own
        has_elements = any(s["type"] in ("SelectorElement", "SelectorElementScroll") for s in sels)
        for sel in sels:
            t = sel["type"]
            follows = t in LINKS and (kids.get(sel["id"]) or t in ("SelectorPagination", "SelectorSitemapXmlLink"))
            if t in ("SelectorElement", "SelectorElementScroll"):
                for el in find(ctx, sel):
                    element_rows.extend(rows_in(el, sel["id"], base))
            elif t == "SelectorTable":
                tables.append(sel)
            elif follows:
                if t == "SelectorPagination" and parent_id != sel["id"]:
                    # the first page itself, unless its selectors were already read here
                    here = {x["id"] for x in sels}
                    if any(k["id"] not in here for k in kids.get(sel["id"], []) if k is not sel):
                        followed.extend(rows_in(ctx, sel["id"], base))
                targets = link_targets(ctx, sel, base)
                if t == "SelectorPagination":
                    limit = int(sel.get("paginationLimit") or 0)
                    if limit:
                        targets = targets[:limit]
                fresh = new_urls([u for _, u in targets])
                log_event(f"crawl: {sel['id']} ({t}) on {base}: {len(targets)} links, "
                          f"{len(fresh)} new, {budget['left']} pages left in the budget")
                label = {u: el for el, u in targets}
                for u, page in fetch_all(fresh):
                    if not page:
                        continue
                    got = rows_in(BeautifulSoup(page, PARSER), sel["id"], u)
                    if t == "SelectorPagination":
                        pages.extend(got)
                        continue
                    if t in ("SelectorLink", "SelectorPopupLink"):
                        el = label.get(u)
                        extra = {sel["id"]: value_of(el, sel) if el is not None else "", sel["id"] + "-href": u}
                        got = [{**extra, **r} for r in got]
                    followed.extend(got)
            elif t in STRUCTURAL:
                continue
            else:
                found = find(ctx, sel)
                key = sel["id"] + ("-src" if t == "SelectorImage" else "")
                vals = [value_of(e, sel) for e in found]
                hrefs = ([urljoin(base, e.get("href", "")) if e.get("href") else "" for e in found]
                         if t in ("SelectorLink", "SelectorPopupLink") else None)
                if is_multiple(sel) and has_elements:
                    lists[key] = vals
                    if hrefs is not None:
                        lists[sel["id"] + "-href"] = hrefs
                else:
                    shared[key] = "\n".join(vals)
                    if hrefs is not None:
                        shared[sel["id"] + "-href"] = "\n".join(hrefs)
        n = max([len(element_rows)] + [len(v) for v in lists.values()])
        rows = []
        for i in range(n):
            row = dict(shared)
            for key, vals in lists.items():
                row[key] = vals[i] if i < len(vals) else ""
            if i < len(element_rows):
                row.update(element_rows[i])
            rows.append(row)
        rows += [{**shared, **r} for r in followed]
        if not rows and (shared or not pages):
            rows = [shared]
        if tables and FAST:
            doc = lxml.html.document_fromstring(str(ctx) or "<html></html>")
            for sel in tables:
                found = _table_rows(doc, sel) or [dict.fromkeys(table_columns(sel), "")]
                rows = [{**r0, **r} for r0 in rows for r in found]
        return rows + pages

    return rows_in(BeautifulSoup(html, PARSER), "_root", start_url)


def extract(html, selectors):
    if FAST:
        try:
            return _extract_fast(html, selectors)
        except Exception:
            pass  # unusual selector or markup: use the reference implementation
    return extract_slow(html, selectors)


def _has_click_selectors(selectors):
    return any(s["type"] == "SelectorElementClick" for s in selectors)


def _click_order(selectors):
    """Return SelectorElementClick selectors in execution order (parents before children)."""
    click_map = {s["id"]: s for s in selectors if s["type"] == "SelectorElementClick"}
    ordered, seen = [], set()

    def visit(sid):
        if sid in seen or sid not in click_map:
            return
        seen.add(sid)
        for p in click_map[sid].get("parentSelectors", []):
            visit(p)
        ordered.append(click_map[sid])

    for sid in click_map:
        visit(sid)
    return ordered


def _extract_clicked(html, selectors):
    """Extract data from a fully click-expanded page.
    Root selectors produce one shared value per URL; click-chain leaf selectors
    produce one row per matched element (all expansions visible at once)."""
    if _has_elements(selectors):
        return extract_tree(html, selectors)
    click_ids = {s["id"] for s in selectors if s["type"] == "SelectorElementClick"}
    root_sels = [s for s in selectors
                 if s["type"] != "SelectorElementClick"
                 and all(p in ("_root", "_parent_") for p in s.get("parentSelectors", ["_root"]))]
    leaf_sels = [s for s in selectors
                 if s["type"] != "SelectorElementClick"
                 and any(p in click_ids for p in s.get("parentSelectors", ["_root"]))]

    shared = extract(html, root_sels) if root_sels else {}

    if not leaf_sels:
        return [shared] if shared else [{}]

    soup = BeautifulSoup(html, PARSER)
    per_col = {}
    for sel in leaf_sels:
        found = soup.select(sel["selector"])
        vals = [value_of(el, sel) for el in found]
        key = sel["id"] + ("-src" if sel["type"] == "SelectorImage" else "")
        per_col[key] = vals
        if sel["type"] == "SelectorLink":
            per_col[sel["id"] + "-href"] = [el.get("href", "") for el in found]

    max_len = max((len(v) for v in per_col.values()), default=0)
    if max_len == 0:
        return [shared]

    rows = []
    for i in range(max_len):
        row = dict(shared)
        for key, vals in per_col.items():
            row[key] = vals[i] if i < len(vals) else ""
        rows.append(row)
    return rows


# ---------------------------------------------------------------- network --

_POOL = None
_POOL_LOCK = threading.Lock()
_COOL = {"until": 0.0, "step": 0}   # shared slow-down when the site says "too many requests"
THROTTLED = {429, 503}

# ---------------------------------------------------------- browser fallback --
# Used when Cloudflare Turnstile blocks the plain HTTP request.
#
# Playwright's sync API uses greenlets internally and cannot be called from
# multiple threads at once.  All browser work therefore runs in one dedicated
# daemon thread; worker threads submit (url, timeout) via a queue and block
# on a threading.Event until the result arrives.

_CF_MARKERS = (
    "window._cf_chl_opt",
    "<title>Just a moment...",
)

_CF_SITEKEY_RE = re.compile(r'data-sitekey=["\']([^"\']{20,})["\']', re.IGNORECASE)

# Minimal HTML that loads the Turnstile widget for a given sitekey.
# Served at the actual target URL via page.route so the domain context is correct
# and Cloudflare sets cf_clearance for that domain after solving.
_TURNSTILE_TEMPLATE = """\
<!DOCTYPE html><html><body>
<div id="cf"></div>
<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer></script>
<script>
window.onload = function() {{
  turnstile.render('#cf', {{
    sitekey: '{sitekey}',
    callback: function(t) {{
      var i = document.createElement('input');
      i.name = 'cf-turnstile-response'; i.value = t;
      document.body.appendChild(i);
    }}
  }});
}};
</script>
</body></html>"""

_BW_QUEUE   = None             # queue.Queue, set by the browser thread on startup
_BW_THREAD  = None
_BW_T_LOCK  = threading.Lock()
BW_COUNT    = 3                # browsers working at the same time
BW_IDLE_LIMIT = 180            # give up a page when its browser made no click for this long
BW_PAGE_LIMIT = 1800           # ... or after this long in all
_BW_EXTRA   = []               # threads of the browsers after the first
_BW_SHARED_Q = queue.Queue()   # pages for the browsers: each takes the next one
_BW_SEM     = threading.Semaphore(BW_COUNT * 2)   # pages waiting or open in the browsers at once

# FlareSolverr CF-clearance cookies cached per domain so each URL doesn't re-solve.
# Entry: domain -> {"cookies": [...], "ua": "...", "ts": float}
_FS_COOKIE_CACHE: dict = {}
_FS_COOKIE_CACHE_TTL = 1500  # seconds (~25 min; CF clearance lasts ~30 min)


def _is_cf_page(html):
    return any(m in html for m in _CF_MARKERS)


def __flaresolverr_fetch_unlocked(url, timeout):
    """Fetch a URL through FlareSolverr. Returns solution dict with 'response',
    'cookies', and 'userAgent' keys."""
    data = _fs_get(url, timeout)
    if data.get("status") != "ok":
        raise RuntimeError(data.get("message", "FlareSolverr error"))
    return data["solution"]


def _ensure_no_cf(page, url, ctx=None, timeout=30):
    """If the current page shows a CF challenge, attempt to resolve it in-place.
    If FlareSolverr is configured, tries it first (inject cookies into ctx).
    Raises RuntimeError if the challenge is not cleared after retries."""
    html = page.content()
    if not _is_cf_page(html):
        return

    # Try FlareSolverr first — gets cf_clearance for Chrome-based browsers
    if FLARESOLVERR_URL and ctx is not None:
        try:
            fs_data = _flaresolverr_fetch(url, timeout)
            cookies = fs_data.get("cookies", [])
            ua = fs_data.get("userAgent", "")
            if cookies:
                from urllib.parse import urlparse as _urlparse
                import time as _time
                domain = _urlparse(url).netloc
                _FS_COOKIE_CACHE[domain] = {"cookies": cookies, "ua": ua, "ts": _time.time()}
                ctx.add_cookies(cookies)
                if ua:
                    # reload with FlareSolverr's UA so CF sees consistent fingerprint
                    try:
                        ctx.set_extra_http_headers({"User-Agent": ua})
                    except Exception:
                        pass
                page.goto(url, timeout=30_000, wait_until="domcontentloaded")
                if not _is_cf_page(page.content()):
                    return
        except Exception:
            pass

    m = _CF_SITEKEY_RE.search(html)
    sitekey = m.group(1) if m else None

    if sitekey:
        tpl = _TURNSTILE_TEMPLATE.format(sitekey=sitekey)
        page.route(url, lambda route: route.fulfill(
            content_type="text/html; charset=utf-8", body=tpl))
        page.goto(url, timeout=30_000, wait_until="domcontentloaded")
        token = ""
        for _ in range(60):
            try:
                token = page.evaluate(
                    "() => { var e = document.querySelector"
                    "('[name=cf-turnstile-response]'); return e ? e.value : ''; }"
                )
            except Exception:
                token = ""
            if token:
                break
            try:
                page.click("iframe[src*='challenges.cloudflare.com']", timeout=100)
            except Exception:
                pass
            page.wait_for_timeout(500)
        page.unroute(url)

    page.goto(url, timeout=30_000, wait_until="domcontentloaded")
    for _ in range(20):
        if not _is_cf_page(page.content()):
            return
        page.wait_for_timeout(1000)
    raise RuntimeError("Cloudflare challenge not resolved")


def _solve_and_fetch(browser, url, timeout):
    import time as _time
    from urllib.parse import urlparse as _urlparse
    ctx = browser.new_context()
    try:
        domain = _urlparse(url).netloc
        cached = _FS_COOKIE_CACHE.get(domain)
        if cached and (_time.time() - cached["ts"]) < _FS_COOKIE_CACHE_TTL:
            try:
                ctx.add_cookies(cached["cookies"])
                if cached["ua"]:
                    ctx.set_extra_http_headers({"User-Agent": cached["ua"]})
            except Exception:
                pass
        page = ctx.new_page()
        page.goto(url, timeout=30_000, wait_until="domcontentloaded")
        _ensure_no_cf(page, url, ctx=ctx, timeout=timeout)
        try:
            page.wait_for_load_state("networkidle", timeout=15_000)
        except Exception:
            pass
        html = page.content()
        if _is_cf_page(html):
            raise RuntimeError("Cloudflare challenge not resolved")
        return html
    finally:
        ctx.close()


_OVERLAY_DISMISS_JS = """
(function() {
    // Click cookie/consent accept buttons — try specific selectors first
    var acceptSelectors = [
        'button[data-cookies="allow_all_cookies"]',
        'button[data-action*="accept"]',
        'button[id*="accept"]',
        '#onetrust-accept-btn-handler',
        '.cookie-accept', '#cookie-accept',
        '#CybotCookiebotDialogBodyButtonAccept',
        'button[class*="accept"]',
    ];
    var accepted = false;
    for (var i = 0; i < acceptSelectors.length; i++) {
        var btn = document.querySelector(acceptSelectors[i]);
        if (btn) { try { btn.click(); accepted = true; } catch(e) {} break; }
    }
    // Hide overlays that intercept clicks (after accept attempt)
    document.querySelectorAll('.overlay, [data-target-popup]').forEach(
        function(el) { el.style.pointerEvents = 'none'; el.style.display = 'none'; }
    );
    // Hide cookie/notification popups
    document.querySelectorAll('[data-popup-cookies], .popup--notification').forEach(
        function(el) { el.style.display = 'none'; }
    );
    // Hide loader spinners
    ['#loader', '#loader-spinner', '.loader', '.loading-overlay'].forEach(function(sel) {
        var el = document.querySelector(sel);
        if (el) el.style.display = 'none';
    });
})();
"""


class _Abandoned(Exception):
    """The page's caller stopped waiting: stop clicking it."""


def _xhr_tracker(page):
    """Counts the page's XHR/fetch requests still loading (not trackers or
    images, which keep "networkidle" from ever coming on sites like autodoc)."""
    pending = {"n": 0}

    def started(req):
        if req.resource_type in ("xhr", "fetch"):
            pending["n"] += 1

    def ended(req):
        if req.resource_type in ("xhr", "fetch"):
            pending["n"] = max(0, pending["n"] - 1)

    page.on("request", started)
    page.on("requestfinished", ended)
    page.on("requestfailed", ended)
    return pending


def _wait_loaded(page, pending, least_ms, most_ms=5000):
    """Wait least_ms, then until no XHR/fetch is loading for 250 ms (at most most_ms)."""
    page.wait_for_timeout(least_ms)
    quiet, waited = 0, least_ms
    while waited < most_ms:
        if pending["n"] == 0:
            quiet += 50
            if quiet >= 250:
                return
        else:
            quiet = 0
        page.wait_for_timeout(50)
        waited += 50


def _elements_html(page, css):
    """The matching elements, as small BeautifulSoup trees, read in the page:
    much faster than reading the whole (large) page after every click."""
    try:
        pieces = page.eval_on_selector_all(css, "els => els.map(e => e.outerHTML)")
    except Exception:
        return None
    out = []
    for piece in pieces:
        frag = BeautifulSoup(piece, PARSER)
        body = frag.body or frag
        el = next((c for c in body.children if getattr(c, "name", None)), None)
        if el is not None:
            out.append(el)
    return out


def _clicked_rows_nested(page, selectors, abort=None):
    """Click like Web Scraper: open each parent button, then its child buttons
    one by one, and read the data selectors after each last-level click. Needed
    for accordions (e.g. autodoc's fitment), where opening one make closes the
    others, so reading the page once at the end would only see the last make.
    Returns None if the sitemap has no data selectors under click selectors."""
    if _has_elements(selectors):
        return None
    clicks = [s for s in selectors if s["type"] == "SelectorElementClick"]
    click_ids = {s["id"] for s in clicks}
    leaf_sels = [s for s in selectors if s["type"] != "SelectorElementClick"
                 and any(p in click_ids for p in s.get("parentSelectors", ["_root"]))]
    if not leaf_sels:
        return None
    root_sels = [s for s in selectors if s["type"] != "SelectorElementClick"
                 and all(p in ("_root", "_parent_") for p in s.get("parentSelectors", ["_root"]))]
    children = {}
    for c in clicks:
        for par in c.get("parentSelectors", ["_root"]):
            children.setdefault(par, []).append(c)
    tops = [c for c in clicks if not any(p in click_ids for p in c.get("parentSelectors", ["_root"]))]
    found = {s["id"]: [] for s in leaf_sels}
    seen = {s["id"]: {} for s in leaf_sels}
    shared_html = [page.content()]
    pending = _xhr_tracker(page)
    soup_cache = {}

    def matches(css):
        got = _elements_html(page, css)
        if got is None:   # a selector the browser can't run: read the whole page
            if "soup" not in soup_cache:
                soup_cache["soup"] = BeautifulSoup(page.content(), PARSER)
            got = soup_cache.pop("soup").select(css)
        return got

    def collect(click_id):
        for sel in leaf_sels:
            if click_id not in sel.get("parentSelectors", []):
                continue
            for el in matches(sel["selector"]):
                # the same element read again (e.g. after its list loaded): keep the fuller copy
                key = str(el)[:400]
                if key in seen[sel["id"]]:
                    i = seen[sel["id"]][key]
                    if len(str(el)) > len(str(found[sel["id"]][i][0])):
                        found[sel["id"]][i] = (el, sel)
                    continue
                seen[sel["id"]][key] = len(found[sel["id"]])
                found[sel["id"]].append((el, sel))

    def any_visible(sels):
        for k in sels:
            try:
                for e in page.locator(k["clickElementSelector"]).all():
                    if e.is_visible():
                        return True
            except Exception:
                pass
        return False

    def run(sel, depth=0):
        try:
            elements = page.locator(sel["clickElementSelector"]).all()
        except Exception:
            elements = []
        least = min(max(int(sel.get("delay", 0) or 0), 300), 2000)
        for el in elements:
            if abort and abort():
                raise _Abandoned()
            try:
                if not el.is_visible():
                    continue
                el.scroll_into_view_if_needed(timeout=1000)
                try:
                    el.click(timeout=3000)
                except Exception:
                    el.click(force=True, timeout=1000)
            except Exception:
                continue
            _wait_loaded(page, pending, least)
            kids = children.get(sel["id"], [])
            if kids and not any_visible(kids):
                # it was open already and the click closed it: open it again
                try:
                    el.click(timeout=3000)
                    _wait_loaded(page, pending, least)
                except Exception:
                    pass
            for kid in kids:
                if depth < 5:
                    run(kid, depth + 1)
            collect(sel["id"])

    for top in tops:
        run(top)
    shared = extract(shared_html[0], root_sels) if root_sels else {}
    cols = {}
    for sel in leaf_sels:
        key = sel["id"] + ("-src" if sel["type"] == "SelectorImage" else "")
        cols[key] = [value_of(el, s) for el, s in found[sel["id"]]]
        if sel["type"] == "SelectorLink":
            cols[sel["id"] + "-href"] = [el.get("href", "") for el, _ in found[sel["id"]]]
    n = max((len(v) for v in cols.values()), default=0)
    if n == 0:
        return [shared]
    return [{**shared, **{k: (v[i] if i < len(v) else "") for k, v in cols.items()}} for i in range(n)]


def _click_and_extract(browser, url, selectors, timeout, abort=None):
    """Load page, execute the full click chain, then extract data from the
    expanded DOM. Returns a list of row dicts (one per expanded leaf element)."""
    import time as _time
    from urllib.parse import urlparse as _urlparse
    ctx = browser.new_context()
    try:
        # Inject cached FlareSolverr cookies so same-domain URLs skip re-solving CF.
        domain = _urlparse(url).netloc
        cached = _FS_COOKIE_CACHE.get(domain)
        if cached and (_time.time() - cached["ts"]) < _FS_COOKIE_CACHE_TTL:
            try:
                ctx.add_cookies(cached["cookies"])
                if cached["ua"]:
                    ctx.set_extra_http_headers({"User-Agent": cached["ua"]})
            except Exception:
                pass
        page = ctx.new_page()
        page.goto(url, timeout=30_000, wait_until="domcontentloaded")
        _ensure_no_cf(page, url, ctx=ctx, timeout=timeout)

        # Wait for page to settle, dismiss cookie popups / loaders
        try:
            page.wait_for_load_state("networkidle", timeout=8_000)
        except Exception:
            page.wait_for_timeout(1000)
        try:
            page.evaluate(_OVERLAY_DISMISS_JS)
        except Exception:
            pass
        # Wait for any loader spinner triggered by accept click to disappear
        try:
            page.wait_for_selector("#loader", state="hidden", timeout=8_000)
        except Exception:
            pass
        # Re-run to hide anything that re-appeared during accept-triggered load
        try:
            page.evaluate(_OVERLAY_DISMISS_JS)
        except Exception:
            pass

        nested = _clicked_rows_nested(page, selectors, abort)
        if nested is not None:
            return nested

        # Execute click selectors in topological order (parents before children)
        for click_sel in _click_order(selectors):
            click_css = click_sel["clickElementSelector"]
            delay_ms = click_sel.get("delay", 0)
            try:
                elements = page.locator(click_css).all()
            except Exception:
                elements = []
            for el in elements:
                try:
                    if not el.is_visible():   # hidden buttons are not clicked (as in Web Scraper)
                        continue
                except Exception:
                    pass
                try:
                    el.scroll_into_view_if_needed(timeout=1000)
                    el.click(timeout=3000)
                    if delay_ms:
                        page.wait_for_timeout(delay_ms)
                except Exception:
                    # Force-click as fallback (bypasses intercepting-element check)
                    try:
                        el.click(force=True, timeout=1000)
                        if delay_ms:
                            page.wait_for_timeout(delay_ms)
                    except Exception:
                        pass
            page.wait_for_timeout(500)

        try:
            page.wait_for_load_state("networkidle", timeout=5_000)
        except Exception:
            page.wait_for_timeout(500)

        return _extract_clicked(page.content(), selectors)
    finally:
        ctx.close()


_BW_START_ERROR = ""


def _browser_proxy():
    """Playwright launch option for PROXY (Cloudflare's pass is tied to the IP)."""
    return {"proxy": {"server": PROXY}} if PROXY else {}


def _launch_chromium(pw):
    """Use the computer's own Chrome or Edge first (nothing to download), then
    patchright's Chromium, downloading it if it is missing."""
    errors = []
    for channel in ("chrome", "msedge", None):
        try:
            kw = {"channel": channel} if channel else {}
            return pw.chromium.launch(headless=True, **kw, **_browser_proxy())
        except Exception as e:
            errors.append(f"{channel or 'chromium'}: {str(e).splitlines()[0][:120]}")
    try:
        _install_patchright_chromium()
        return pw.chromium.launch(headless=True, **_browser_proxy())
    except Exception as e:
        errors.append(f"after download: {str(e).splitlines()[0][:160]}")
    raise RuntimeError("no browser found (" + "; ".join(errors) + ")")


def _install_patchright_chromium():
    """Download patchright's Chromium. Runs patchright's own driver directly:
    in the packaged app sys.executable is the app, and running it with
    "-m patchright" would only open a second window of the app."""
    import subprocess
    from patchright._impl._driver import compute_driver_executable, get_driver_env
    node, cli = compute_driver_executable()
    flags = {"creationflags": 0x08000000} if sys.platform == "win32" else {}   # no console window
    r = subprocess.run([node, cli, "install", "chromium", "chromium-headless-shell"], env=get_driver_env(),
                       capture_output=True, text=True, errors="replace", **flags)
    if r.returncode:
        out = (r.stderr or r.stdout or "").strip().splitlines()
        raise RuntimeError("downloading Chromium failed: " + (out[-1] if out else f"exit code {r.returncode}"))


def _browser_thread_fn(ready):
    """Runs forever in its own thread; owns the entire browser session.
    Tries camoufox first (better CF fingerprint), falls back to patchright."""
    global _BW_QUEUE
    q = _BW_SHARED_Q

    def _run_loop(browser):
        global _BW_QUEUE
        _BW_QUEUE = q
        ready.set()
        while True:
            item = q.get()
            if item is None:
                break
            url, timeout, selectors, result = item
            if result.get("abandoned"):   # its caller stopped waiting
                result["done"].set()
                continue
            result["started"].set()
            try:
                if selectors is not None:
                    def still_wanted():
                        # called before every click: also shows the waiter the page is moving
                        result["clicks"] = result.get("clicks", 0) + 1
                        result["last"] = time.time()
                        return result.get("abandoned")
                    result["rows"] = _click_and_extract(browser, url, selectors, timeout, still_wanted)
                else:
                    result["html"] = _solve_and_fetch(browser, url, timeout)
            except Exception as e:
                result["err"] = e
            finally:
                result["done"].set()

    # When FlareSolverr is configured, its cf_clearance cookie is tied to Chrome's
    # TLS fingerprint. Use patchright (Chromium) so the injected cookie is accepted.
    # Only fall back to camoufox when FlareSolverr is not in use.
    use_camoufox = _CAMOUFOX and not FLARESOLVERR_URL

    if use_camoufox:
        def _launch_camoufox():
            try:
                return _Camoufox(headless=True, i_know_what_im_doing=True)
            except Exception:
                if getattr(sys, "frozen", False):
                    raise   # in the packaged app sys.executable is the app itself
                import subprocess
                subprocess.run(
                    [sys.executable, "-m", "camoufox", "fetch"],
                    check=True,
                )
                return _Camoufox(headless=True, i_know_what_im_doing=True)

        try:
            with _launch_camoufox() as browser:
                _run_loop(browser)
            return
        except Exception:
            pass   # the queue is shared with the other browsers: leave it; try Chromium

    if not _PATCHRIGHT:
        ready.set()
        return
    try:
        pw = _sync_playwright().start()
        browser = _launch_chromium(pw)
        _run_loop(browser)
        try:
            browser.close()
            pw.stop()
        except Exception:
            pass
    except Exception as e:
        global _BW_START_ERROR
        _BW_START_ERROR = f"{type(e).__name__}: {e}".strip()[:400]
        ready.set()


_BW_READY = None


def _start_browser_thread():
    """Start the browser thread if needed and wait until it is ready. The first
    start can download Chromium (~150 MB), so every caller waits for it, not
    just the one that started it."""
    global _BW_THREAD, _BW_READY, _BW_START_ERROR
    with _BW_T_LOCK:
        if _BW_THREAD is None or not _BW_THREAD.is_alive():
            _BW_READY = threading.Event()
            _BW_START_ERROR = ""
            _BW_THREAD = threading.Thread(
                target=_browser_thread_fn, args=(_BW_READY,), daemon=True,
            )
            _BW_THREAD.start()
        ready = _BW_READY
    if not ready.wait(timeout=900) and not _BW_START_ERROR:
        _BW_START_ERROR = "still starting after 15 minutes (downloading Chromium?)"
    # the first browser works: start the others, which take pages from the same queue
    if _BW_QUEUE is not None:
        with _BW_T_LOCK:
            _BW_EXTRA[:] = [t for t in _BW_EXTRA if t.is_alive()]
            while len(_BW_EXTRA) < BW_COUNT - 1:
                t = threading.Thread(target=_browser_thread_fn, args=(threading.Event(),), daemon=True)
                t.start()
                _BW_EXTRA.append(t)
                log_event(f"browser: started another browser ({len(_BW_EXTRA) + 1} of {BW_COUNT})")


def _browsers_alive():
    return any(t and t.is_alive() for t in [_BW_THREAD] + _BW_EXTRA)


def __fetch_flaresolverr_unlocked(url, timeout):
    """Fetch via a local FlareSolverr container. Returns HTML string."""
    data = _fs_get(url, timeout)
    if data.get("status") != "ok":
        raise RuntimeError(f"FlareSolverr: {data.get('message', 'unknown error')}")
    html = data["solution"]["response"]
    if _is_cf_page(html):
        raise RuntimeError("FlareSolverr: Cloudflare challenge not resolved")
    return html


def _flaresolverr_fetch(url, timeout):
    with FS_SLOTS:
        return __flaresolverr_fetch_unlocked(url, timeout)


def _fetch_flaresolverr(url, timeout):
    with FS_SLOTS:
        return __fetch_flaresolverr_unlocked(url, timeout)


def _fetch_flaresolverr_expanded(url, timeout, tries=2, selectors=None):
    """selectors given: load the AJAX content only if they would click it open."""
    with FS_SLOTS:
        return __fetch_flaresolverr_expanded_unlocked(url, timeout, tries, selectors)


class _SessionRefused(Exception):
    pass


class _Refused(RuntimeError):
    """The site refused every session for a page: retrying soon won't help."""


def __fetch_flaresolverr_expanded_unlocked(url, timeout, tries=2, selectors=None):
    """_expand_once, with a fresh FlareSolverr session if the site refuses one."""
    for i in range(tries):
        if _refusal_skip():
            # the site started refusing while this page waited for a session
            raise _Refused("FlareSolverr skipped: the site is refusing its AJAX requests")
        try:
            html = _expand_once(url, timeout, selectors)
            FS_SLOTS.accepted()
            _note_refused_page(False)
            return html
        except _SessionRefused:
            FS_SLOTS.refused()
            log_event(f"FlareSolverr session {i + 1}/{tries}: the site refused the AJAX requests"
                      f" (\"Verification required\"): {url}")
            if i == tries - 1:
                _note_refused_page(True)
                raise _Refused("FlareSolverr: the site refused the AJAX requests")
            if _refusal_skip():
                raise _Refused("FlareSolverr: the site refuses the AJAX requests (other pages too)")
            time.sleep(5 * (i + 1))   # back off: refusals come in bursts


def _expand_once(url, timeout, selectors=None):
    """Fetch page via FlareSolverr session, then expand [data-toggle-maker] Block 0
    AJAX content by calling /ajax/product/related-auto for each make in the same
    session (which carries the Turnstile token from the page load).
    Returns enriched HTML with Block 0 items injected alongside the pre-loaded
    Block 1 content."""
    import urllib.request as _ur, json as _js
    from urllib.parse import urlparse as _up
    from bs4 import BeautifulSoup as _BS

    base = f"{_up(url).scheme}://{_up(url).netloc}"
    _to = max(timeout, 60)

    def _fs(payload):
        raw = _js.dumps(payload).encode()
        req = _ur.Request(
            FLARESOLVERR_URL, data=raw,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with _ur.urlopen(req, timeout=_to + 60) as r:
            return _js.loads(r.read())

    r = _fs(_with_proxy({"cmd": "sessions.create"}))
    if r.get("status") != "ok":
        raise RuntimeError("FlareSolverr: session create failed")
    sid = r["session"]
    try:
        t0 = time.time()
        r2 = _fs({"cmd": "request.get", "url": url, "session": sid,
                  "maxTimeout": _to * 1000})
        log_event(f"FlareSolverr page load: {r2.get('status')} {r2.get('message', '')!s:.120} "
                  f"in {time.time() - t0:.1f}s: {url}")
        if r2.get("status") != "ok":
            raise RuntimeError("FlareSolverr: page load failed")
        html = r2["solution"]["response"]
        if _is_cf_page(html):
            raise RuntimeError("FlareSolverr: CF not resolved in session")

        soup = _BS(html, PARSER)
        if selectors is not None and not _needs_ajax_expansion(soup, selectors):
            return html   # nothing to load: the page as it is
        for make_el in soup.select("[data-toggle-maker]"):
            maker_id  = make_el.get("data-maker-id")  or make_el.get("data-makerid")
            article_id = make_el.get("data-article-id") or make_el.get("data-articleid")
            mtype     = make_el.get("data-type") or "pkw"
            if not maker_id or not article_id:
                continue
            ajax_url = (f"{base}/ajax/product/related-auto"
                        f"?productId={article_id}&makerId={maker_id}&type={mtype}")
            try:
                r3 = _fs({"cmd": "request.get", "url": ajax_url, "session": sid,
                           "maxTimeout": 30000})
                if r3.get("status") == "ok":
                    if "Verification required" in r3["solution"]["response"]:
                        raise _SessionRefused()
                    frag = _BS(r3["solution"]["response"], PARSER)
                    ul = frag.find("ul")
                    if ul:
                        make_el.insert_after(ul)
            except _SessionRefused:
                raise
            except Exception:
                pass
        # vehicle lists the site loads when a model is clicked
        for model_el in soup.select("[data-toggle-model]"):
            vlist = model_el.find_next_sibling(attrs={"data-vehicles-list": True})
            if vlist is None or vlist.find("li"):
                continue
            q = {k: model_el.get("data-" + a) for k, a in
                 (("articleId", "article-id"), ("makerId", "maker-id"), ("modelId", "model-id"))}
            if not all(q.values()):
                continue
            try:
                r5 = _fs({"cmd": "request.get", "session": sid, "maxTimeout": 30000,
                          "url": f"{base}/ajax/product/related/vehicles?articleId={q['articleId']}"
                                 f"&makerId={q['makerId']}&modelId={q['modelId']}"})
                body = r5["solution"]["response"]
                if "Verification required" in body:
                    raise _SessionRefused()
                pre = _BS(body, PARSER).find("pre")
                data = _js.loads(pre.get_text() if pre else _BS(body, PARSER).get_text())
                for v in (data.get("vehicles") or {}).values() if isinstance(data.get("vehicles"), dict) else (data.get("vehicles") or []):
                    li = soup.new_tag("li")
                    li.append(_BS(v.get("title", ""), PARSER))
                    vlist.append(li)
            except _SessionRefused:
                raise
            except Exception:
                pass
        # mark the makes as opened, as clicking them does on the site
        for make_el in soup.select("[data-toggle-maker]"):
            item = make_el.parent
            if item is not None and "show" not in (item.get("class") or []):
                item["class"] = (item.get("class") or []) + ["show"]
        # mark the vehicle models as opened, as clicking them does on the site
        # (sitemaps select the opened ones, e.g. "li.show")
        for title in soup.select("li > span.product-info-block__item-list__title"):
            li = title.parent
            if "show" not in (li.get("class") or []):
                li["class"] = (li.get("class") or []) + ["show"]
        # "Show OEM numbers" accordions: the site loads the list from /ajax/similar-oem
        def oem_html(article_id):
            """The list's HTML ("" if the product has none), or None if refused."""
            try:
                r4 = _fs({"cmd": "request.get", "session": sid, "maxTimeout": 30000,
                          "url": f"{base}/ajax/similar-oem?articleId={article_id}"})
                body = _BS(r4["solution"]["response"], PARSER)
                pre = body.find("pre")
                data = _js.loads(pre.get_text() if pre else body.get_text())
            except Exception:
                return None
            return data["html"] or "" if "html" in data else None

        for n, oem_el in enumerate(soup.select("[data-show-similar-oem-ajax]")):
            article_id = oem_el.get("data-article-id")
            if not article_id:
                continue
            got = oem_html(article_id)
            if got is None and n == 0:
                # the first call was refused: this session is not verified, a new one is quicker
                raise _SessionRefused()
            for attempt in range(2):
                if got is not None:
                    break
                time.sleep(1 + attempt)
                got = oem_html(article_id)
            if got is None:
                # still refused: start over with a new session rather than save
                # rows with OEM numbers missing
                raise _SessionRefused()
            if got:
                frag = _BS(got, PARSER)
                oem_el.append(frag.find("ul") or frag)
        return str(soup)
    finally:
        try:
            _fs({"cmd": "sessions.destroy", "session": sid})
        except Exception:
            pass


def _needs_ajax_expansion(soup, selectors):
    """True if the page has content the click selectors would load by AJAX
    (fitment makes, or OEM numbers that a click selector opens)."""
    if soup.select("[data-toggle-maker]"):
        return True
    oem = soup.select("[data-show-similar-oem-ajax]")
    if not oem:
        return False
    for sel in selectors:
        if sel["type"] != "SelectorElementClick":
            continue
        try:
            hits = soup.select(sel.get("clickElementSelector", ""))
        except Exception:
            continue
        if any(h.has_attr("data-show-similar-oem-ajax") or h.find_parent(attrs={"data-show-similar-oem-ajax": True})
               for h in hits):
            return True
    return False


_LAST_STATIC_ERROR = {}


def fetch_clicked_static(url, selectors, timeout):
    """Rows for a sitemap with click selectors, without a browser: the page comes
    from FlareSolverr and what the clicks would load (fitment, OEM numbers) is
    fetched in the same FlareSolverr session. Returns None if this does not work
    for this page or sitemap, so the caller uses the browser instead."""
    if not FLARESOLVERR_URL:
        return None
    click_ids = {s["id"] for s in selectors if s["type"] == "SelectorElementClick"}
    leaf_ids = {s["id"] for s in selectors if s["type"] != "SelectorElementClick"
                and any(p in click_ids for p in s.get("parentSelectors", ["_root"]))}
    if not leaf_ids and not _has_elements(selectors):
        return None
    if _refusal_skip():
        _LAST_STATIC_ERROR[url] = "FlareSolverr skipped: the site is refusing its AJAX requests"
        log_event(f"FlareSolverr skipped (the site is refusing it), straight to the browser: {url}")
        return None
    for attempt in range(2):   # FlareSolverr sometimes fails a page (HTTP 500): one more try
        try:
            # one page load: in a session, with the AJAX content added if needed
            html = _fetch_flaresolverr_expanded(url, timeout, selectors=selectors)
            rows = _extract_clicked(html, selectors)
            break
        except Exception as e:
            _LAST_STATIC_ERROR[url] = f"{type(e).__name__}: {e}"[:300]
            log_event(f"FlareSolverr try {attempt + 1}/2 failed: {_LAST_STATIC_ERROR[url]}")
            if attempt or isinstance(e, _Refused):
                return None
            time.sleep(3)
    if leaf_ids:
        ok = any(r.get(lid) for r in rows for lid in leaf_ids)
    else:
        ok = any(v for r in rows for v in r.values())
    if not ok and not _root_matches(html, selectors):
        # the page loaded but has nothing the sitemap looks for (e.g. an OEM number
        # with no products, which autodoc redirects to its home page): an empty
        # result, not a failure; a browser would find nothing either
        return [{}]
    if not ok and not _click_targets_exist(html, selectors):
        # nothing on the page to click (e.g. a product with no vehicle list): the
        # clicked columns stay empty, and a browser would find no more
        return rows or [{}]
    if not ok:
        log_event(f"FlareSolverr page has none of the clicked data; the browser will be used: {url}")
    return rows if ok else None


def _click_targets_exist(html, selectors):
    """True if any click selector's buttons are on the page (or can't be checked)."""
    from bs4 import BeautifulSoup as _BS
    soup = _BS(html, PARSER)
    for sel in selectors:
        if sel["type"] != "SelectorElementClick":
            continue
        css = sel.get("clickElementSelector", "")
        if not css:
            return True
        try:
            if soup.select_one(css):
                return True
        except Exception:
            return True   # a selector we can't check here: let the browser decide
    return False


def _root_matches(html, selectors):
    """True if any top-level selector finds something on the page."""
    from bs4 import BeautifulSoup as _BS
    soup = _BS(html, PARSER)
    for sel in selectors:
        if "_root" not in sel.get("parentSelectors", ["_root"]):
            continue
        css = sel.get("selector", "")
        if not css or css in PARENT:
            continue
        try:
            if soup.select_one(css):
                return True
        except Exception:
            return True   # a selector we can't check here: let the browser decide
    return False


def _browser_submit(url, timeout, selectors, should_stop, wait_secs):
    """Internal: submit a job to the browser thread and return the result dict."""
    if not _CAMOUFOX and not _PATCHRIGHT:
        raise RuntimeError(
            "No browser backend installed. Run one of:\n"
            "  pip install camoufox[geoip] && python -m camoufox fetch\n"
            "  pip install patchright && python -m patchright install chromium"
        )
    _start_browser_thread()
    if _BW_QUEUE is None:
        raise RuntimeError("Browser could not start" + (f": {_BW_START_ERROR}" if _BW_START_ERROR else ""))
    result = {"done": threading.Event(), "started": threading.Event()}
    log_event(f"browser: queued{' (with clicks)' if selectors else ''}: {url}")
    t0 = time.time()
    with _BW_SEM:
        if should_stop and should_stop():
            raise RuntimeError("stopped")
        _BW_QUEUE.put((url, timeout, selectors, result))
        # the time limit counts from when the browser starts this page, not
        # while it waits behind other pages in the queue
        while not result["started"].wait(timeout=2):
            if (should_stop and should_stop()) or not _browsers_alive():
                result["abandoned"] = True
                raise RuntimeError("stopped" if should_stop and should_stop() else "browser stopped")
        log_event(f"browser: started after {time.time() - t0:.1f}s in the queue: {url}")
        t1 = time.time()
        # a page with many lists to open can take long: give up only when the
        # browser has not moved on it (no click) for BW_IDLE_LIMIT seconds,
        # or after BW_PAGE_LIMIT seconds in all
        result["last"] = t1
        gave_up = None
        while not result["done"].wait(timeout=5):
            now = time.time()
            if should_stop and should_stop():
                gave_up = "stopped"
            elif now - result["last"] > min(wait_secs, BW_IDLE_LIMIT):
                gave_up = f"no progress for {now - result['last']:.0f}s"
            elif now - t1 > BW_PAGE_LIMIT:
                gave_up = f"over {BW_PAGE_LIMIT}s"
            if gave_up:
                result["abandoned"] = True
                log_event(f"browser: gave up ({gave_up}, {result.get('clicks', 0)} clicks done): {url}")
                break
        if gave_up:
            pass   # result has no rows: the caller reports the time-out
        elif "err" in result:
            log_event(f"browser: error after {time.time() - t1:.1f}s: "
                      f"{type(result['err']).__name__}: {result['err']}")
        else:
            got = result.get("rows")
            log_event(f"browser: done in {time.time() - t1:.1f}s, {result.get('clicks', 0)} clicks"
                      + (f", {len(got)} rows" if got is not None else "") + f": {url}")
    return result


def _fetch_browser(url, timeout, should_stop=None):
    """Submit url to the browser thread; block until rendered HTML is returned."""
    result = _browser_submit(url, timeout, None, should_stop, 120)
    if "err" in result:
        raise result["err"]
    if "html" not in result:
        raise RuntimeError("Browser fetch timed out")
    return result["html"]


def _fetch_browser_rows(url, selectors, timeout, should_stop=None):
    """Submit url+click-selectors to the browser thread; return extracted rows."""
    result = _browser_submit(url, timeout, selectors, should_stop, 600)   # pages with many lists to open take minutes
    if "err" in result:
        raise result["err"]
    if "rows" not in result:
        raise RuntimeError("Browser click-fetch timed out")
    return result["rows"]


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
    cf_blocked = False
    for attempt in range(retries + 1):
        _pause(0, should_stop)
        t0 = time.time()
        try:
            r = http().request("GET", url, timeout=urllib3.Timeout(connect=10, read=timeout))
            log_event(f"GET {url} -> HTTP {r.status}, {len(r.data)} bytes, {time.time() - t0:.1f}s"
                      f" (try {attempt + 1}/{retries + 1})")
            if r.status == 200:
                if _COOL["step"] and time.time() > _COOL["until"] + 120:
                    _COOL["step"] = 0
                m = re.search(r"charset=([\w-]+)", r.headers.get("content-type", ""), re.I)
                try:
                    html = r.data.decode(m.group(1) if m else "utf-8", errors="replace")
                except LookupError:
                    html = r.data.decode("utf-8", errors="replace")
                if not _is_cf_page(html):
                    return html, None
                cf_blocked = True
                last = "Cloudflare challenge"
                log_event(f"Cloudflare challenge page: {url}")
                break   # retrying with urllib3 won't help
            if r.status in GONE:
                log_event(f"page gone (HTTP {r.status}), saved as an empty row: {url}")
                return None, f"HTTP {r.status}"
            last = f"HTTP {r.status}"
            if r.status == 403:
                body = r.data.decode("utf-8", errors="replace")
                if "cloudflare" in r.headers.get("server", "").lower() or _is_cf_page(body):
                    cf_blocked = True
                    break   # Cloudflare's own block page: retrying the same way won't help
                log_event(f"refused (HTTP 403): slowing down: {url}")
                _slow_down()   # any other site: we are being refused for now, wait and retry
            if r.status in THROTTLED:
                log_event(f"throttled (HTTP {r.status}): slowing down: {url}")
                _slow_down()
        except Exception as e:  # timeouts, connection resets, DNS...
            last = f"{type(e).__name__}: {e}"
            log_event(f"GET {url} failed after {time.time() - t0:.1f}s (try {attempt + 1}/{retries + 1}): {last}")
        if attempt < retries:
            _pause(min(60, 3 * 2 ** attempt), should_stop)
    if cf_blocked:
        if FLARESOLVERR_URL:
            log_event(f"trying FlareSolverr: {url}")
            try:
                html = _fetch_flaresolverr(url, timeout)
                log_event(f"FlareSolverr OK, {len(html)} chars: {url}")
                return html, None
            except Exception as e:
                log_event(f"FlareSolverr failed: {type(e).__name__}: {e}")
        log_event(f"trying the browser: {url}")
        html = _fetch_browser(url, timeout, should_stop)
        log_event(f"browser OK, {len(html)} chars: {url}")
        return html, None
    log_event(f"giving up after {retries + 1} tries: {url}: {last}")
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

    use_clicks = _has_click_selectors(selectors)
    # IDs of non-click selectors whose parent is a click selector (the "leaf" data fields)
    _click_ids_set = {s["id"] for s in selectors if s["type"] == "SelectorElementClick"}
    _leaf_ids = frozenset(
        s["id"] for s in selectors
        if s["type"] != "SelectorElementClick"
        and any(p in _click_ids_set for p in s.get("parentSelectors", ["_root"]))
    )

    crawl = needs_crawl(selectors)

    def page_html(u):
        try:
            return fetch(u, args.retries, args.timeout)[0]
        except Exception:
            return None

    def work(url):
        with GATE:  # shared by all sitemaps running in parallel
            if crawl:
                html, reason = fetch(url, args.retries, args.timeout)
                found = crawl_rows(url, html, selectors, page_html) if html is not None else [{}]
            elif use_clicks:
                # Fast path: when FlareSolverr is configured, skip the browser by
                # fetching HTML directly.  If [data-toggle-maker] Block 0 elements are
                # present, open a FlareSolverr session so the page load solves the
                # Turnstile; then call each AJAX endpoint in the same session and inject
                # the results before extracting — no browser needed at all.
                static = fetch_clicked_static(url, selectors, args.timeout)
                static_ok = static is not None
                if static_ok:
                    found, reason = static, None
                if not static_ok:
                    found = _fetch_browser_rows(url, selectors, args.timeout)
                    reason = None
            else:
                html, reason = fetch(url, args.retries, args.timeout)
                found = extract_rows(html, selectors) if html is not None else [{}]
            time.sleep(args.delay)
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
