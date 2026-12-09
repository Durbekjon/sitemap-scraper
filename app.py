"""Sitemap Scraper By Durbek & Bek desktop app (PySide6)."""
import json
import os
import shutil
import sys
import time
from pathlib import Path

from PySide6.QtCore import QPointF, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QIcon, QPainter, QPalette, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QFileDialog, QFrame, QHBoxLayout,
    QHeaderView, QLabel, QMainWindow, QMessageBox, QProgressDialog, QProgressBar, QPushButton,
    QSplitter, QStackedWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

import engine
from scrape_sitemaps import cooldown_left
from engine import APP_NAME

STATUS = {
    "ready": "Ready", "queued": "Queued", "running": "Running", "paused": "Paused",
    "done": "Done", "incomplete": "Incomplete", "error": "Error",
}



def resource(rel):
    """Path of a bundled file, both when run from source and when packaged."""
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / rel


LOGO = "assets/icon.png"

# ------------------------------------------------------------------ theme --

THEMES = {
    "dark": dict(
        bg="#14161b", surface="#1c1f26", surface2="#252932", border="#2f3440",
        text="#e9ebf1", muted="#8f97a8", accent="#4f8cff", accent_hover="#6b9eff",
        track="#2b303b", green="#3ecf8e", amber="#f0b23e", red="#f2665e",
    ),
    "light": dict(
        bg="#f4f5f8", surface="#ffffff", surface2="#f3f4f7", border="#dde1e8",
        text="#1b1f28", muted="#687085", accent="#2f6fed", accent_hover="#1f5ddb",
        track="#e4e7ee", green="#1f9d63", amber="#b97a09", red="#d6453d",
    ),
}
T = {}  # the active theme, filled by apply_theme()


def rgba(hex_color, alpha):
    r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    return f"rgba({r},{g},{b},{alpha})"


def mix(fg, bg, alpha):
    """Solid colour of fg laid over bg at the given opacity."""
    f = [int(fg[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(bg[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x * alpha + y * (1 - alpha)):02x}" for x, y in zip(f, b))


def status_color(status):
    return {
        "done": T["green"], "running": T["accent"], "paused": T["amber"],
        "incomplete": T["red"], "error": T["red"],
    }.get(status, T["muted"])


def check_icon():
    """Draw the white tick used in checked boxes; returns its path for QSS."""
    base = engine.data_dir()
    for name, size in (("check.png", 16), ("check@2x.png", 32)):
        pm = QPixmap(size, size)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(QColor("#ffffff"), size / 8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        k = size / 16
        p.drawPolyline([QPointF(4 * k, 8.5 * k), QPointF(7 * k, 11.5 * k), QPointF(12.5 * k, 5 * k)])
        p.end()
        pm.save(str(base / name))
    return (base / "check.png").as_posix()


def build_qss(t, check):
    return f"""
    QWidget {{ color: {t['text']}; font-size: 13px; }}
    QMainWindow, QDialog, QMessageBox {{ background: {t['bg']}; }}
    QLabel#title {{ font-size: 21px; font-weight: 700; }}
    QLabel#section {{ font-size: 16px; font-weight: 650; }}
    QLabel#muted {{ color: {t['muted']}; }}
    QLabel#emptyTitle {{ font-size: 17px; font-weight: 650; }}
    QFrame#card {{ background: {t['surface']}; border: 1px solid {t['border']}; border-radius: 12px; }}

    QTableWidget {{
        background: transparent; alternate-background-color: transparent;
        border: none; outline: 0; gridline-color: transparent;
        selection-background-color: {t['select']}; selection-color: {t['text']};
    }}
    QTableWidget::item {{ padding: 0 12px; border: none; border-bottom: 1px solid {t['border']}; }}
    QTableWidget::item:selected {{ background: {t['select']}; color: {t['text']}; }}
    QHeaderView {{ background: transparent; border: none; }}
    QHeaderView::section {{
        background: transparent; color: {t['muted']}; border: none;
        border-bottom: 1px solid {t['border']}; padding: 10px 12px;
        font-size: 11px; font-weight: 600;
    }}
    QTableCornerButton::section {{ background: transparent; border: none; }}
    QTableWidget::indicator {{
        width: 16px; height: 16px; border-radius: 5px;
        border: 1.5px solid {t['muted']}; background: transparent;
    }}
    QTableWidget::indicator:checked {{
        background: {t['accent']}; border-color: {t['accent']}; image: url("{check}");
    }}

    QPushButton {{
        background: {t['surface2']}; border: 1px solid {t['border']}; border-radius: 8px;
        padding: 7px 16px; font-weight: 500;
    }}
    QPushButton:hover {{ border-color: {t['muted']}; }}
    QPushButton:pressed {{ background: {t['border']}; }}
    QPushButton:disabled {{ color: {rgba(t['muted'], 0.55)}; background: transparent; }}
    QPushButton#primary {{
        background: {t['accent']}; border-color: {t['accent']}; color: #ffffff; font-weight: 600;
    }}
    QPushButton#primary:hover {{ background: {t['accent_hover']}; border-color: {t['accent_hover']}; }}
    QPushButton#primary:disabled {{
        background: {t['track']}; border-color: {t['track']}; color: {rgba(t['muted'], 0.7)};
    }}
    QPushButton#danger {{ background: transparent; border-color: transparent; color: {t['red']}; }}
    QPushButton#danger:hover {{ background: {rgba(t['red'], 0.12)}; }}
    QPushButton#danger:disabled {{ color: {rgba(t['muted'], 0.55)}; }}

    QProgressBar {{
        background: {t['track']}; border: none; border-radius: 3px;
        min-height: 6px; max-height: 6px;
    }}
    QProgressBar::chunk {{ background: {t['accent']}; border-radius: 3px; }}
    QProgressBar[complete="true"]::chunk {{ background: {t['green']}; }}

    QScrollBar:vertical {{ background: transparent; width: 10px; margin: 4px 2px; }}
    QScrollBar::handle:vertical {{ background: {t['border']}; border-radius: 3px; min-height: 32px; }}
    QScrollBar::handle:vertical:hover {{ background: {t['muted']}; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
    QScrollBar:horizontal {{ height: 0; }}
    QSplitter::handle {{ background: transparent; }}
    QToolTip {{ background: {t['surface2']}; color: {t['text']}; border: 1px solid {t['border']}; }}
    """


def apply_theme(app):
    forced = os.environ.get("DBS_THEME")
    dark = forced == "dark" if forced else app.styleHints().colorScheme() == Qt.ColorScheme.Dark
    T.clear()
    T.update(THEMES["dark" if dark else "light"], name="dark" if dark else "light")
    T["select"] = mix(T["accent"], T["surface"], 0.18 if dark else 0.10)
    pal = QPalette()
    for role, key in (
        (QPalette.Window, "bg"), (QPalette.Base, "surface"), (QPalette.AlternateBase, "surface"),
        (QPalette.Button, "surface2"), (QPalette.WindowText, "text"), (QPalette.Text, "text"),
        (QPalette.ButtonText, "text"), (QPalette.Highlight, "select"),
        (QPalette.HighlightedText, "text"), (QPalette.PlaceholderText, "muted"),
    ):
        pal.setColor(role, QColor(T[key]))
    app.setPalette(pal)
    app.setStyleSheet(build_qss(T, check_icon()))


# ---------------------------------------------------------------- widgets --

def button(text, kind=None):
    b = QPushButton(text)
    b.setCursor(Qt.PointingHandCursor)
    if kind:
        b.setObjectName(kind)
    return b


def label(text="", kind=None, wrap=False):
    lb = QLabel(text)
    if kind:
        lb.setObjectName(kind)
    lb.setWordWrap(wrap)
    return lb


def card(*widgets):
    """A rounded panel; returns (frame, layout)."""
    frame = QFrame()
    frame.setObjectName("card")
    lay = QVBoxLayout(frame)
    lay.setContentsMargins(6, 6, 6, 6)
    lay.setSpacing(0)
    for w in widgets:
        lay.addWidget(w)
    return frame, lay


def make_table(headers, stretch_col=0, progress_col=None, status_col=None):
    t = QTableWidget(0, len(headers))
    t.setHorizontalHeaderLabels([h.upper() for h in headers])
    t.verticalHeader().setVisible(False)
    t.verticalHeader().setDefaultSectionSize(44)
    t.setEditTriggers(QAbstractItemView.NoEditTriggers)
    t.setSelectionBehavior(QAbstractItemView.SelectRows)
    t.setSelectionMode(QAbstractItemView.SingleSelection)
    t.setShowGrid(False)
    t.setFocusPolicy(Qt.NoFocus)
    t.setFrameShape(QFrame.NoFrame)
    t.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
    h = t.horizontalHeader()
    h.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    h.setHighlightSections(False)
    h.setSectionsClickable(False)
    h.setSectionResizeMode(QHeaderView.ResizeToContents)
    h.setSectionResizeMode(stretch_col, QHeaderView.Stretch)
    if progress_col is not None:
        h.setSectionResizeMode(progress_col, QHeaderView.Fixed)
        t.setColumnWidth(progress_col, 270)
    if status_col is not None:
        h.setSectionResizeMode(status_col, QHeaderView.Fixed)
        t.setColumnWidth(status_col, 136)
    return t


def set_cell(table, row, col, text):
    item = table.item(row, col)
    if item is None:
        item = QTableWidgetItem()
        table.setItem(row, col, item)
    if item.text() != str(text):
        item.setText(str(text))


class ProgressCell(QWidget):
    def __init__(self):
        super().__init__()
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.text = label(kind="muted")
        self.text.setMinimumWidth(104)
        self.text.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 0, 12, 0)
        lay.setSpacing(10)
        lay.addWidget(self.bar, 1)
        lay.addWidget(self.text)

    def set(self, done, total):
        self.bar.setMaximum(max(total, 1))
        self.bar.setValue(done)
        complete = "true" if total and done >= total else "false"
        if self.bar.property("complete") != complete:
            self.bar.setProperty("complete", complete)
            self.bar.style().unpolish(self.bar)
            self.bar.style().polish(self.bar)
        self.text.setText(f"{done:,} / {total:,}")


class Pill(QWidget):
    """Coloured status chip."""

    def __init__(self):
        super().__init__()
        self.lb = QLabel()
        self.lb.setFixedHeight(22)
        self.lb.setAlignment(Qt.AlignCenter)
        self.key = None
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 0, 12, 0)
        lay.addWidget(self.lb, 0, Qt.AlignVCenter)
        lay.addStretch()

    def set(self, status, tooltip=""):
        key = (status, T["name"])
        if key != self.key:
            self.key = key
            c = status_color(status)
            self.lb.setText(STATUS.get(status, status))
            self.lb.setStyleSheet(
                f"color: {c}; background: {rgba(c, 0.15)}; border-radius: 11px;"
                "padding: 0 10px; font-size: 12px; font-weight: 600;")
        self.setToolTip(tooltip)


def cell_widget(table, row, col, cls):
    w = table.cellWidget(row, col)
    if w is None:
        w = cls()
        table.setCellWidget(row, col, w)
    return w


# ---------------------------------------------------------------- dialogs --

class ReviewDialog(QDialog):
    """Shows what was found in the chosen files before scraping starts."""

    def __init__(self, parent, folder, valid, invalid):
        super().__init__(parent)
        self.setWindowTitle(APP_NAME)
        self.resize(780, 560)
        self.valid = valid
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 18)
        lay.setSpacing(12)
        lay.addWidget(label("New scrape", "section"))
        lay.addWidget(label(str(folder), "muted", wrap=True))

        self.summary = QLabel()
        all_btn = button("Select all")
        none_btn = button("Deselect all")
        all_btn.clicked.connect(lambda: self.set_all(Qt.Checked))
        none_btn.clicked.connect(lambda: self.set_all(Qt.Unchecked))
        head = QHBoxLayout()
        head.addWidget(self.summary)
        head.addStretch()
        head.addWidget(all_btn)
        head.addWidget(none_btn)
        lay.addLayout(head)

        t = self.files = make_table(["File", "Sitemap _id", "URLs", "Selectors"])
        t.setSelectionMode(QAbstractItemView.NoSelection)
        t.setRowCount(len(valid))
        for r, v in enumerate(valid):
            for c, val in enumerate((v["name"], v["id"], f"{v['total']:,}", v["selectors"])):
                set_cell(t, r, c, val)
            t.item(r, 0).setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            t.item(r, 0).setCheckState(Qt.Checked)
        t.itemChanged.connect(self.update_summary)
        t.cellClicked.connect(self.toggle_row)  # a click anywhere on the row toggles it
        lay.addWidget(card(t)[0], 3)

        if invalid:
            lay.addWidget(label(f"<b>{len(invalid)} files skipped</b> because they are not usable sitemaps"))
            t2 = make_table(["File", "Why it was skipped"], stretch_col=1)
            t2.setSelectionMode(QAbstractItemView.NoSelection)
            t2.setRowCount(len(invalid))
            for r, (name, why) in enumerate(invalid):
                set_cell(t2, r, 0, name)
                set_cell(t2, r, 1, why)
            lay.addWidget(card(t2)[0], 1)

        self.start = button("Start scraping", "primary")
        cancel = button("Cancel")
        self.start.setDefault(True)
        self.start.clicked.connect(self.accept)
        cancel.clicked.connect(self.reject)
        foot = QHBoxLayout()
        foot.addStretch()
        foot.addWidget(cancel)
        foot.addWidget(self.start)
        lay.addLayout(foot)
        self.update_summary()

    def selected(self):
        return [v for r, v in enumerate(self.valid)
                if self.files.item(r, 0).checkState() == Qt.Checked]

    def set_all(self, state):
        self.files.blockSignals(True)
        for r in range(self.files.rowCount()):
            self.files.item(r, 0).setCheckState(state)
        self.files.blockSignals(False)
        self.files.viewport().update()
        self.update_summary()

    def toggle_row(self, row, col):
        if col == 0:
            return  # the checkbox itself already handled the click
        item = self.files.item(row, 0)
        item.setCheckState(Qt.Unchecked if item.checkState() == Qt.Checked else Qt.Checked)

    def update_summary(self, *_):
        chosen = self.selected()
        urls = sum(v["total"] for v in chosen)
        self.summary.setText(
            f"<b>{len(chosen)} of {len(self.valid)} sitemap files selected</b>"
            f" &nbsp;·&nbsp; {urls:,} URLs")
        self.start.setEnabled(bool(chosen))


# ------------------------------------------------------------ main window --

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.resize(1080, 720)
        self.setMinimumSize(820, 520)
        self.store = engine.Store()
        self.runner = engine.Runner(self.store)
        self.scrapes = self.store.load_all()
        self.shown_id = None
        self.samples = {}

        # header
        self.overview = label(kind="muted")
        names = QVBoxLayout()
        names.setSpacing(2)
        names.addWidget(label(APP_NAME, "title"))
        names.addWidget(self.overview)
        self.new_btn = button("＋  New scrape", "primary")
        self.new_btn.setMinimumHeight(36)
        self.new_btn.clicked.connect(self.new_scrape)
        self.proxy_btn = button("Proxy")
        self.proxy_btn.setMinimumHeight(36)
        self.proxy_btn.clicked.connect(self.edit_proxy)
        self._show_proxy()
        logo = QLabel()
        pm = QPixmap(str(resource(LOGO)))
        if not pm.isNull():
            pm = pm.scaled(88, 88, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            pm.setDevicePixelRatio(2)
            logo.setPixmap(pm)
            logo.setFixedSize(44, 44)
        top = QHBoxLayout()
        top.setSpacing(12)
        if not pm.isNull():
            top.addWidget(logo)
        top.addLayout(names)
        top.addStretch()
        top.addWidget(self.proxy_btn, 0, Qt.AlignVCenter)
        top.addWidget(self.new_btn, 0, Qt.AlignVCenter)

        # list of scrapes
        self.table = make_table(["Scrape", "Created", "Sitemaps", "Progress", "Status"], progress_col=3, status_col=4)
        self.table.itemSelectionChanged.connect(self.refresh)
        list_card, _ = card(self.table)

        # details of the selected scrape
        self.detail_title = label(kind="section")
        self.detail_sub = label(kind="muted", wrap=True)
        self.detail = make_table(["Sitemap", "URLs", "Failed", "Progress", "Status"], progress_col=3, status_col=4)
        self.detail.setSelectionMode(QAbstractItemView.NoSelection)
        self.start_btn = button("Start scraping", "primary")
        self.stop_btn = button("Stop")
        self.csv_btn = button("Download CSV")
        self.xlsx_btn = button("Download Excel")
        self.log_btn = button("Download log")
        self.log_btn.setToolTip("Everything that happened while scraping: every page, retry, error and its reason")
        self.del_btn = button("Delete", "danger")
        self.start_btn.clicked.connect(self.start_selected)
        self.stop_btn.clicked.connect(lambda: self.selected() and self.runner.stop(self.selected()))
        self.csv_btn.clicked.connect(lambda: self.download("csv"))
        self.xlsx_btn.clicked.connect(lambda: self.download("xlsx"))
        self.log_btn.clicked.connect(self.download_log)
        self.del_btn.clicked.connect(self.delete_selected)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        titles.addWidget(self.detail_title)
        titles.addWidget(self.detail_sub)
        btns = QHBoxLayout()
        btns.setSpacing(8)
        for b in (self.start_btn, self.stop_btn, self.csv_btn, self.xlsx_btn, self.log_btn, self.del_btn):
            btns.addWidget(b)
        head = QHBoxLayout()
        head.addLayout(titles, 1)
        head.addLayout(btns)
        detail_card, _ = card(self.detail)
        lower = QWidget()
        ll = QVBoxLayout(lower)
        ll.setContentsMargins(0, 8, 0, 0)
        ll.setSpacing(12)
        ll.addLayout(head)
        ll.addWidget(detail_card)

        split = QSplitter(Qt.Vertical)
        split.setHandleWidth(10)
        split.setChildrenCollapsible(False)
        split.addWidget(list_card)
        split.addWidget(lower)
        split.setSizes([260, 400])

        # empty state
        empty = QWidget()
        el = QVBoxLayout(empty)
        el.setSpacing(8)
        el.addStretch()
        for w in (label("No scrapes yet", "emptyTitle"),
                  label("Click “New scrape” and choose your .txt or .json sitemap files.", "muted")):
            w.setAlignment(Qt.AlignCenter)
            el.addWidget(w)
        el.addStretch()
        empty_card, _ = card(empty)

        self.pages = QStackedWidget()
        self.pages.addWidget(empty_card)
        self.pages.addWidget(split)

        root = QWidget()
        lay = QVBoxLayout(root)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(16)
        lay.addLayout(top)
        lay.addWidget(self.pages)
        self.setCentralWidget(root)

        if self.scrapes:
            self.refresh()
            self.table.selectRow(0)
        self.refresh()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(500)
        # FlareSolverr watchdog: checked while scraping and right after a scrape ends
        self._fs_result = None      # result of the last background check, not yet used
        self._fs_checking = False
        self._fs_last = 0.0
        self._fs_down = 0           # failed checks in a row
        self._ended = set()         # scrapes that ended since the last check
        self._fs_dialog = False     # a FlareSolverr dialog is open
        self._fs_ignore = False     # user chose to go on without it (until next start)
        self._was_running = set()
        self.fs_timer = QTimer(self)
        self.fs_timer.timeout.connect(self.watch_flaresolverr)
        self.fs_timer.start(2_000)

    # ------------------------------------------------------------ helpers --

    def selected(self):
        row = self.table.currentRow()
        return self.scrapes[row] if 0 <= row < len(self.scrapes) else None

    def speed_text(self, s, done, total):
        """Pages per second over the last ~20 s and the time left, while running."""
        if not self.runner.is_running(s):
            self.samples.pop(s["id"], None)
            return ""
        now = time.time()
        q = self.samples.setdefault(s["id"], [])
        q.append((now, done))
        while len(q) > 2 and now - q[0][0] > 20:
            q.pop(0)
        span, got = now - q[0][0], done - q[0][1]
        if span < 3 or got <= 0:
            return ""
        rate = got / span
        left = (total - done) / rate
        if left >= 3600:
            eta = f"{int(left // 3600)} h {int(left % 3600 // 60)} min"
        elif left >= 60:
            eta = f"{int(left // 60)} min"
        else:
            eta = "less than a minute"
        return f"  ·  {rate:.0f} pages/s  ·  about {eta} left"

    def refresh(self):
        self.pages.setCurrentIndex(1 if self.scrapes else 0)
        active = sum(self.runner.is_running(s) for s in self.scrapes)
        wait = cooldown_left()
        self.overview.setText(
            f"{len(self.scrapes)} scrape{'' if len(self.scrapes) == 1 else 's'}"
            + (f"  ·  {active} running" if active else "")
            + (f"  ·  the site asked to slow down, continuing in {int(wait) + 1} s" if active and wait else "")
            if self.scrapes else "Sitemap scraper")
        if self.table.rowCount() != len(self.scrapes):
            self.table.setRowCount(len(self.scrapes))
        for r, s in enumerate(self.scrapes):
            total = sum(sm["total"] for sm in s["sitemaps"])
            done = sum(sm["done"] for sm in s["sitemaps"])
            ready = sum(sm["status"] == "done" for sm in s["sitemaps"])
            set_cell(self.table, r, 0, s["name"])
            set_cell(self.table, r, 1, s["created"])
            set_cell(self.table, r, 2, f"{ready} of {len(s['sitemaps'])} done")
            cell_widget(self.table, r, 3, ProgressCell).set(done, total)
            cell_widget(self.table, r, 4, Pill).set(s["status"])

        s = self.selected()
        if s is None:
            self.shown_id = None
            self.detail.setRowCount(0)
            self.detail_title.setText("Select a scrape")
            self.detail_sub.setText("")
        else:
            if self.shown_id != s["id"]:
                self.shown_id = s["id"]
                self.detail.setRowCount(0)
                self.detail.setRowCount(len(s["sitemaps"]))
            total = sum(sm["total"] for sm in s["sitemaps"])
            done = sum(sm["done"] for sm in s["sitemaps"])
            failed = sum(sm["failed"] for sm in s["sitemaps"])
            pct = f"{100 * done / total:.1f}%" if total else "0%"
            self.detail_title.setText(s["name"])
            self.detail_sub.setText(
                f"{done:,} of {total:,} URLs  ·  {pct}"
                + (f"  ·  {failed:,} failed" if failed else "") + self.speed_text(s, done, total))
            errs = [sm["last_error"] for sm in s["sitemaps"] if sm["failed"] and sm.get("last_error")]
            self.detail_sub.setToolTip(("Last error: " + errs[-1]) if errs else "")
            if errs and not self.runner.is_running(s):
                short = errs[-1].splitlines()[0]
                self.detail_sub.setText(self.detail_sub.text() + "  ·  last error: "
                                        + (short[:110] + "…" if len(short) > 110 else short))
            self.detail_title.setToolTip(f"Sitemaps came from: {s['source']}")
            for r, sm in enumerate(s["sitemaps"]):
                set_cell(self.detail, r, 0, sm["id"])
                set_cell(self.detail, r, 1, f"{sm['total']:,}")
                set_cell(self.detail, r, 2, f"{sm['failed']:,}" if sm["failed"] else "–")
                if sm["failed"] and sm.get("last_error"):
                    self.detail.item(r, 2).setToolTip("Last error:\n" + sm["last_error"])
                cell_widget(self.detail, r, 3, ProgressCell).set(sm["done"], sm["total"])
                cell_widget(self.detail, r, 4, Pill).set(sm["status"], sm.get("error", ""))

        running = bool(s) and self.runner.is_running(s)
        has_rows = bool(s) and any(sm["done"] for sm in s["sitemaps"])
        self.start_btn.setVisible(not running and (not s or s["status"] != "done"))
        self.start_btn.setEnabled(bool(s) and not running and s["status"] != "done")
        self.start_btn.setText("Start scraping" if not s or s["status"] == "ready" else "Resume")
        self.stop_btn.setVisible(running)
        can_export = bool(s) and not running and has_rows and s["status"] in ("done", "incomplete", "paused")
        self.csv_btn.setEnabled(can_export)
        self.xlsx_btn.setEnabled(can_export)
        self.log_btn.setEnabled(bool(s) and engine.log_path(self.store, s).exists())   # also while running
        self.del_btn.setEnabled(bool(s) and not running)

    # ------------------------------------------------------------ actions --

    def _show_proxy(self):
        proxy = engine.get_proxy()
        self.proxy_btn.setText("Proxy: on" if proxy else "Proxy")
        self.proxy_btn.setToolTip(proxy or "No proxy: requests go out from this computer's own IP address")

    def edit_proxy(self):
        from PySide6.QtWidgets import QInputDialog
        text, ok = QInputDialog.getText(
            self, "Proxy",
            "Send FlareSolverr and the browser through a proxy (leave empty for none).\n"
            "Cloudflare WARP in proxy mode: socks5://127.0.0.1:40000\n"
            "Other proxies: http://user:password@host:port\n\n"
            "Pages already loading finish without it; the browser picks it up after a restart.",
            text=engine.get_proxy())
        if not ok:
            return
        text = text.strip()
        if text and "://" not in text:
            QMessageBox.warning(self, "Proxy", "Start the address with socks5:// or http://")
            return
        engine.set_proxy(text)
        self._show_proxy()

    def new_scrape(self):
        files, _ = QFileDialog.getOpenFileNames(
            self, "Choose sitemap files", "", "Sitemap files (*.txt *.json);;All files (*)")
        if not files:
            return
        try:
            valid, invalid = engine.scan_files(files)
        except OSError as e:
            QMessageBox.warning(self, APP_NAME, f"Could not read the files:\n{e}")
            return
        if not valid:
            why = "\n".join(f"• {n}: {w}" for n, w in invalid[:15]) or "Choose .txt or .json files."
            QMessageBox.warning(self, APP_NAME, f"No usable sitemap files were chosen.\n\n{why}")
            return
        where = files[0] if len(files) == 1 else f"{len(files)} files from {Path(files[0]).parent}"
        dlg = ReviewDialog(self, where, valid, invalid)
        if dlg.exec() != QDialog.Accepted or not dlg.selected():
            return
        if not self.ensure_flaresolverr():
            return
        scrape = self.store.create(files, dlg.selected())
        self.scrapes.insert(0, scrape)
        self.table.setRowCount(0)
        self.refresh()
        self.table.selectRow(0)
        self.runner.start(scrape)
        self.refresh()

    def _wait(self, text, done, seconds, work=None):
        """Show a small busy dialog until done() is true (or time runs out).
        work, if given, runs in a thread first. Returns done()."""
        import threading
        dlg = QProgressDialog(text, "Cancel", 0, 0, self)
        dlg.setWindowTitle(APP_NAME)
        dlg.setWindowModality(Qt.WindowModal)
        dlg.setMinimumDuration(0)
        dlg.show()
        t = threading.Thread(target=work, daemon=True) if work else None
        if t:
            t.start()
        end = time.time() + seconds
        try:
            while time.time() < end and not dlg.wasCanceled():
                if (not t or not t.is_alive()) and done():
                    return True
                for _ in range(20):
                    QApplication.processEvents()
                    time.sleep(0.05)
            return done()
        finally:
            dlg.close()

    def install_docker(self):
        """Docker is missing: offer to install it or open the download page.
        Returns True once Docker is installed."""
        cmd = engine.docker_install_command()
        box = QMessageBox(self)
        box.setWindowTitle(APP_NAME)
        box.setIcon(QMessageBox.Question)
        box.setText("Docker is not installed. It is needed to run FlareSolverr, "
                    "which gets pages past Cloudflare.")
        box.setInformativeText(
            "“Install for me” opens a terminal window that installs Docker Desktop "
            f"({cmd.split()[0].strip(chr(34)).rsplit('/', 1)[-1]}). You may be asked for your password. "
            "Then open Docker once and accept its terms.\n\n"
            "Docker Desktop is free for personal use and small companies; larger companies need a paid plan."
            if cmd else
            "Download and install Docker Desktop, open it once and accept its terms, then start the scrape again.")
        install_btn = box.addButton("Install for me", QMessageBox.AcceptRole) if cmd else None
        page_btn = box.addButton("Open download page", QMessageBox.ActionRole)
        box.addButton(QMessageBox.Cancel)
        box.exec()
        clicked = box.clickedButton()
        if clicked is page_btn:
            QDesktopServices.openUrl(QUrl(engine.docker_download_url()))
            return False
        if install_btn is None or clicked is not install_btn:
            return False
        if not engine.run_install_in_terminal(cmd):
            QMessageBox.warning(self, APP_NAME, f"Could not open a terminal. Run this yourself:\n\n{cmd}")
            return False
        if not self._wait("Installing Docker Desktop… follow the terminal window.",
                          engine.docker_installed, 30 * 60):
            QMessageBox.information(self, APP_NAME,
                "Docker is not installed yet. When the install finishes, start the scrape again.")
            return False
        return True

    def watch_flaresolverr(self):
        """Every 2 s: pick up the last background check; every 10 s (while a scrape
        runs, or right after one ends) start a new one. If FlareSolverr went down,
        pause those scrapes, offer to start it again, and resume them."""
        running = {s["id"] for s in self.scrapes if self.runner.is_running(s)}
        self._ended |= self._was_running - running
        self._was_running = running
        if self._fs_result is not None:            # a check finished
            up, self._fs_result = self._fs_result, None
            self._fs_down = 0 if up else self._fs_down + 1
            if self._fs_down >= 2:          # two checks in a row, ~10 s apart
                self._fs_down = 0
                ended, self._ended = self._ended, set()
                self._after_fs_check(ended)
            elif up:
                self._ended.clear()
            return
        if self._fs_dialog or self._fs_checking:
            return
        if self._fs_ignore:
            self._ended.clear()
            return
        if not running and not self._ended:
            return
        if time.time() - self._fs_last < 10 and not (self._ended and self._fs_down):
            return
        self._fs_last = time.time()
        self._fs_checking = True
        import threading
        def check():
            self._fs_result = engine.flaresolverr_running()
            self._fs_checking = False
        threading.Thread(target=check, daemon=True).start()

    def _after_fs_check(self, just_ended):
        if self._fs_dialog or self._fs_ignore:
            return
        # running scrapes, plus ones that just ended unfinished (their pages likely failed)
        hit = [s for s in self.scrapes if self.runner.is_running(s)
               or (s["id"] in just_ended and s["status"] == "incomplete")]
        if not hit:
            return
        for s in hit:
            self.runner.stop(s)
        self._fs_dialog = True
        try:
            self._wait("Pausing…", lambda: not any(self.runner.is_running(s) for s in hit), 120)
            ok = self.ensure_flaresolverr(
                "FlareSolverr stopped while scraping, so the scrape was paused. "
                "Without it, pages protected by Cloudflare will fail.\n\n"
                "Start Docker and FlareSolverr again and resume?")
        finally:
            self._fs_dialog = False
        if ok:
            for s in hit:
                self.runner.start(s)
            self._was_running |= {s["id"] for s in hit}
        self.refresh()

    def ensure_flaresolverr(self, question=None):
        """FlareSolverr gets pages past Cloudflare. If it is not running, offer to
        start Docker and the FlareSolverr container. Returns True to go ahead."""
        if engine.flaresolverr_running():
            self._fs_ignore = False
            return True
        ask = QMessageBox.question(
            self, APP_NAME,
            question or "FlareSolverr is not running. Without it, pages protected by Cloudflare will fail.\n\n"
            "Start Docker and FlareSolverr now?",
            QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel, QMessageBox.Yes)
        if ask == QMessageBox.Cancel:
            return False
        if ask == QMessageBox.No:
            self._fs_ignore = True   # don't ask again until the next start
            return True
        # a native flaresolverr.exe is much lighter than Docker: use it when there is one
        if engine.launch_flaresolverr_exe():
            if self._wait("Starting FlareSolverr…", engine.flaresolverr_running, 120):
                self._fs_ignore = False
                return True
        if not engine.docker_installed() and not self.install_docker():
            return False
        if not engine.docker_running():
            if not engine.launch_docker():
                QMessageBox.warning(self, APP_NAME, "Could not start Docker Desktop. Start it yourself, then try again.")
                return False
            if not self._wait("Starting Docker… (the first time, accept its terms in the Docker window)", engine.docker_running, 600):
                QMessageBox.warning(self, APP_NAME, "Docker did not start in time. Start it yourself, then try again.")
                return False
        result = {}
        def work():
            result["ok"], result["msg"] = engine.start_flaresolverr()
        ok = self._wait("Starting FlareSolverr… (the first time it downloads it, this can take a few minutes)",
                        lambda: result.get("ok") is False or engine.flaresolverr_running(), 900, work)
        if ok and result.get("ok") is not False and engine.flaresolverr_running():
            self._fs_ignore = False
            return True
        QMessageBox.warning(self, APP_NAME, "FlareSolverr could not be started.\n\n" + result.get("msg", "It did not respond in time."))
        return False

    def start_selected(self):
        s = self.selected()
        if s and self.ensure_flaresolverr():
            self.runner.start(s)
            self.refresh()

    def download(self, fmt):
        s = self.selected()
        if not s:
            return
        dest = QFileDialog.getExistingDirectory(self, "Choose where to save the files")
        if not dest:
            return
        try:
            folder, n, truncated = engine.export(self.store, s, dest, fmt)
        except Exception as e:
            QMessageBox.critical(self, APP_NAME, f"Could not save the files:\n{e}")
            return
        msg = f"Saved {n} {'Excel' if fmt == 'xlsx' else 'CSV'} files to:\n{folder}"
        if s["status"] != "done":
            msg += "\n\nThis scrape is not finished, so the files are partial."
        if truncated:
            msg += f"\n\n{truncated} cells were longer than Excel allows and were cut. Use CSV for the full text."
        QMessageBox.information(self, APP_NAME, msg)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def download_log(self):
        s = self.selected()
        if not s:
            return
        src = engine.log_path(self.store, s)
        if not src.exists():
            QMessageBox.information(self, APP_NAME, "This scrape has no log yet: start it first.")
            return
        name = f"{s['name']}_{s['id']}_log.txt"
        dest, _ = QFileDialog.getSaveFileName(self, "Save the log", str(Path.home() / name), "Text files (*.txt *.log)")
        if not dest:
            return
        try:
            shutil.copyfile(src, dest)
        except Exception as e:
            QMessageBox.critical(self, APP_NAME, f"Could not save the log:\n{e}")
            return
        msg = f"Saved the log to:\n{dest}"
        if self.runner.is_running(s):
            msg += "\n\nThe scrape is still running: the log has everything up to now."
        QMessageBox.information(self, APP_NAME, msg)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(dest).parent)))

    def delete_selected(self):
        s = self.selected()
        if not s or self.runner.is_running(s):
            return
        ask = QMessageBox.question(
            self, APP_NAME,
            f"Delete the scrape “{s['name']}” ({s['created']}) and its results from this app?\n"
            "Files you already downloaded are not touched. This cannot be undone.",
        )
        if ask != QMessageBox.Yes:
            return
        self.store.delete(s)
        self.scrapes.remove(s)
        self.shown_id = None
        self.table.setRowCount(0)
        self.refresh()
        if self.scrapes:
            self.table.selectRow(0)

    def closeEvent(self, event):
        self.runner.stop_all()  # unfinished scrapes show as Paused next time
        event.accept()


def selftest(folder):
    """Headless check used after packaging: scrape a folder, print a summary."""
    engine.apply_settings()
    store = engine.Store()
    runner = engine.Runner(store)
    valid, invalid = engine.scan_folder(folder)
    scrape = store.create(folder, valid)
    runner.start(scrape)
    while runner.is_running(scrape):
        time.sleep(0.2)
    print(json.dumps({
        "status": scrape["status"], "skipped": invalid,
        "sitemaps": [(sm["id"], sm["done"], sm["total"], sm["status"]) for sm in scrape["sitemaps"]],
    }))
    return 0 if scrape["status"] == "done" else 1


def selfcheck():
    """Used by the build: start the packaged app once without anybody watching
    and confirm that the window, the HTML parser and Excel export all load.
    Every stage is written to selfcheck.log so a crash shows where it happened."""
    import faulthandler
    log = open(engine.data_dir() / "selfcheck.log", "w", encoding="utf-8", buffering=1)
    faulthandler.enable(log)

    def step(msg):
        log.write(msg + "\n")
        log.flush()

    code = 1
    try:
        from PySide6.QtCore import qInstallMessageHandler
        qInstallMessageHandler(lambda _type, _ctx, msg: step(f"qt: {msg}"))
        step(f"start on {sys.platform}")
        app = QApplication([])
        step("application created")
        app.setStyle("Fusion")
        apply_theme(app)
        step(f"theme applied ({T['name']})")
        app.setWindowIcon(QIcon(str(resource(LOGO))))
        win = MainWindow()
        step("window created")
        win.show()
        app.processEvents()
        step("window shown")
        from scrape_sitemaps import extract
        row = extract("<p><span class='pimTitle'> ok </span></p>",
                      [{"id": "T", "type": "SelectorText", "selector": "span.pimTitle"}])
        assert row["T"] == "ok", row
        step("html parser ok")
        import openpyxl  # noqa: F401
        step("excel library ok")
        assert resource(LOGO).exists(), "logo file is missing from the package"
        win.timer.stop()
        win.close()
        app.processEvents()
        step("ALL OK")
        code = 0
    except Exception:
        import traceback
        step(traceback.format_exc())
    log.close()
    os._exit(code)  # skip interpreter teardown; only the checks above matter here


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--selftest":
        sys.exit(selftest(sys.argv[2]))
    if len(sys.argv) == 2 and sys.argv[1] == "--selfcheck":
        sys.exit(selfcheck())
    app = QApplication(sys.argv)
    engine.apply_settings()
    app.setApplicationName(APP_NAME)
    from PySide6.QtCore import QLockFile
    lock = QLockFile(str(engine.data_dir() / "app.lock"))
    if not lock.tryLock(100):
        QMessageBox.information(None, APP_NAME, f"{APP_NAME} is already open.")
        os._exit(0)
    app.setStyle("Fusion")
    apply_theme(app)
    app.setWindowIcon(QIcon(str(resource(LOGO))))
    app.styleHints().colorSchemeChanged.connect(lambda *_: apply_theme(app))
    win = MainWindow()
    win.show()
    code = app.exec()
    win.timer.stop()
    # Leave without Python's teardown: on Windows it crashed while Qt objects
    # were being destroyed. Results are already on disk (rows are flushed as
    # they arrive), and unfinished scrapes are shown as Paused next time.
    os._exit(code)


if __name__ == "__main__":
    main()
