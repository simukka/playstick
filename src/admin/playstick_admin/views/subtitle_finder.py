"""Find subtitles...: search OpenSubtitles for one film and put a choice on it.

Opened from a film's menu in the Library tab. It searches the moment it opens
-- the question is never in doubt, only the answer -- and lists hash matches
first, ticked: those were timed against this exact release. Anything else is
the right film and maybe the wrong cut, and the list says so by not ticking it.

Downloads are metered (a free account gets a handful a day), so the choice is a
person's and one at a time. The count left is shown after each one.

What the film already has is listed above, so nobody downloads the English it
already carries. A download can be taken away again here; a subtitle that came
with the film cannot, because the next preparation would only put it back.

All network and share work runs through bridges.net_worker, whose signals
arrive on this thread -- see that module for why that matters.
"""

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QHBoxLayout,
                               QHeaderView, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QMessageBox, QPushButton,
                               QTableWidget, QTableWidgetItem, QVBoxLayout)

from ..bridges import net_worker
from ..core import credentials, pipeline, prepared
from ..core.device_client import DeviceClient
from ..core.opensubtitles import OpenSubtitles

RESULT_COLUMNS = ["", "Language", "Release", "Downloads", "HI"]


class SubtitleFinder(QDialog):
    # A subtitle was added or removed, so the Library tab should redraw.
    changed = Signal()

    def __init__(self, db, settings, monitor, movie, parent=None):
        super().__init__(parent)
        self._db = db
        self._settings = settings
        self._monitor = monitor
        self._movie = movie
        self._ident = movie["id"]
        self._rows = []
        self._busy = False
        title = movie.get("title") or self._ident
        self.setWindowTitle("Subtitles for %s" % title)
        self.resize(760, 560)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("<b>What it has</b>"))
        self._current = QListWidget()
        self._current.setMaximumHeight(110)
        self._current.currentItemChanged.connect(self._on_current)
        layout.addWidget(self._current)
        current_buttons = QHBoxLayout()
        current_buttons.addStretch(1)
        self._remove_btn = QPushButton("Remove download")
        self._remove_btn.setEnabled(False)
        self._remove_btn.clicked.connect(self._remove)
        current_buttons.addWidget(self._remove_btn)
        layout.addLayout(current_buttons)

        layout.addWidget(QLabel("<b>On OpenSubtitles</b>"))
        search_row = QHBoxLayout()
        search_row.addWidget(QLabel("Languages"))
        self._langs = QLineEdit(settings.subtitle_languages)
        self._langs.setMaximumWidth(140)
        self._langs.returnPressed.connect(self.search)
        search_row.addWidget(self._langs)
        search_row.addStretch(1)
        self._search_btn = QPushButton("Search")
        self._search_btn.clicked.connect(self.search)
        search_row.addWidget(self._search_btn)
        layout.addLayout(search_row)

        self._table = QTableWidget(0, len(RESULT_COLUMNS))
        self._table.setHorizontalHeaderLabels(RESULT_COLUMNS)
        self._table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SingleSelection)
        self._table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._table.verticalHeader().setVisible(False)
        self._table.setShowGrid(False)
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        for col, width in ((0, 28), (1, 80), (3, 90), (4, 40)):
            header.resizeSection(col, width)
        self._table.itemSelectionChanged.connect(self._update_buttons)
        self._table.doubleClicked.connect(self._download)
        layout.addWidget(self._table, 1)

        bottom = QHBoxLayout()
        self._status = QLabel("")
        self._status.setWordWrap(True)
        bottom.addWidget(self._status, 1)
        self._download_btn = QPushButton("Download")
        self._download_btn.setObjectName("primary")
        self._download_btn.setEnabled(False)
        self._download_btn.clicked.connect(self._download)
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        bottom.addWidget(self._download_btn)
        bottom.addWidget(close)
        layout.addLayout(bottom)

        self._load_current()

    # --- what the film has -------------------------------------------------

    def _load_current(self):
        self._current.clear()
        subs = prepared.children(self._db, self._ident)["subtitles"]
        if not subs:
            item = QListWidgetItem("No subtitles yet.")
            item.setFlags(Qt.NoItemFlags)
            self._current.addItem(item)
        for sub in subs:
            downloaded = sub["origin"] != "prep"
            text = "%s -- %s" % (sub["lang"], "found on OpenSubtitles"
                                 if downloaded else "came with the film")
            item = QListWidgetItem(text)
            item.setData(Qt.UserRole, sub)
            item.setToolTip(sub["rel"])
            self._current.addItem(item)
        self._on_current(self._current.currentItem(), None)

    def _on_current(self, item, _previous):
        sub = item.data(Qt.UserRole) if item is not None else None
        self._remove_btn.setEnabled(
            not self._busy and bool(sub) and sub["origin"] != "prep")

    # --- searching ---------------------------------------------------------

    def search(self):
        if self._busy:
            return
        key = self._settings.opensubtitles_key
        langs = self._langs.text().replace(" ", "").lower() or "en"
        db, settings, ident = self._db, self._settings, self._ident

        def work():
            query = pipeline.subtitle_query(db, ident, settings)
            rows = OpenSubtitles(key).search(languages=langs, **query)
            return query, rows

        self._set_busy(True, "Searching OpenSubtitles...")
        self._table.setRowCount(0)
        job, thread = net_worker.call(work, label="opensubtitles")
        job.done.connect(self._on_results)
        job.failed.connect(self._on_failed)
        thread.start()

    def _on_results(self, reply):
        query, rows = reply
        self._rows = rows
        self._table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            cells = ["✓" if row["hash_match"] else "", row["lang"],
                     row["release"], str(row["downloads"]),
                     "✓" if row["hearing_impaired"] else ""]
            for c, text in enumerate(cells):
                cell = QTableWidgetItem(text)
                if c == 0 and row["hash_match"]:
                    cell.setToolTip("Matches this exact file: timed for it.")
                if c == 2 and row["uploader"]:
                    cell.setToolTip("Uploaded by %s" % row["uploader"])
                self._table.setItem(r, c, cell)
        matched = sum(1 for row in rows if row["hash_match"])
        how = ("" if query["moviehash"] else
               " The original file was not found, so this searched by "
               "film rather than by file -- check the timing.")
        if not rows:
            text = "Nothing found." + how
        else:
            text = "%d found, %d matching this exact file.%s" % (
                len(rows), matched, how)
        self._set_busy(False, text)
        if rows:
            self._table.selectRow(0)

    # --- downloading -------------------------------------------------------

    def _download(self, _index=None):
        selected = self._table.selectionModel().selectedRows()
        if self._busy or not selected:
            return
        row = self._rows[selected[0].row()]
        key = self._settings.opensubtitles_key
        user = self._settings.opensubtitles_user
        # Read here, on the UI thread: the keyring may prompt.
        password = credentials.get_opensubtitles_password()
        db, settings, ident = self._db, self._settings, self._ident
        device = settings.device_url

        def work(say):
            client = OpenSubtitles(key)
            say("Logging in to OpenSubtitles...")
            client.login(user, password)
            say("Downloading...")
            data = client.download(row["file_id"])
            say("Putting it on the share and telling the stick...")
            result = pipeline.add_subtitle(
                db, ident, settings, data, row["lang"], row["file_id"],
                client=DeviceClient(device) if device else None)
            return dict(result, remaining=client.remaining)

        self._set_busy(True, "Downloading...")
        if device:
            self._monitor.sync_begin("adding a subtitle to %s"
                                     % (self._movie.get("title") or ident))
        job, thread = net_worker.call_with_progress(work, label="opensubtitles")
        job.progress.connect(self._status.setText)
        job.done.connect(self._on_added)
        job.failed.connect(self._on_change_failed)
        thread.start()

    def _on_added(self, result):
        left = result.get("remaining")
        tail = (" %s download(s) left today." % left) if left is not None else ""
        self._finish_change(result, "Added." + tail)

    # --- removing ------------------------------------------------------------

    def _remove(self):
        item = self._current.currentItem()
        sub = item.data(Qt.UserRole) if item is not None else None
        if self._busy or not sub or sub["origin"] == "prep":
            return
        answer = QMessageBox.question(
            self, "Remove this subtitle?",
            "Delete the %s subtitle that was found on OpenSubtitles from the "
            "share and take it off the stick?" % sub["lang"])
        if answer != QMessageBox.Yes:
            return
        db, settings, ident = self._db, self._settings, self._ident
        device = settings.device_url

        def work():
            return pipeline.remove_subtitle(
                db, ident, sub["rel"], settings,
                client=DeviceClient(device) if device else None)

        self._set_busy(True, "Removing...")
        if device:
            self._monitor.sync_begin("removing a subtitle from %s"
                                     % (self._movie.get("title") or ident))
        job, thread = net_worker.call(work, label="subtitle")
        # Bound methods, never lambdas, on every job here: the window is
        # deleted when closed, and Qt disconnects a bound method of a deleted
        # object where a lambda would be called into it.
        job.done.connect(self._on_removed)
        job.failed.connect(self._on_change_failed)
        thread.start()

    def _on_removed(self, result):
        self._finish_change(result, "Removed.")

    # --- shared -------------------------------------------------------------

    def _finish_change(self, result, text):
        if self._settings.device_url:
            if result.get("push_error"):
                self._monitor.sync_end(result["push_error"])
            else:
                self._monitor.sync_done()
        if result.get("push_error"):
            text += (" The stick did not answer (%s); it will be sent with "
                     "the next update." % result["push_error"])
        self._load_current()
        self._set_busy(False, text)
        self.changed.emit()

    def _on_change_failed(self, message):
        if self._settings.device_url:
            # Nothing reached the stick; the failure was before it.
            self._monitor.sync_end(None)
        self._on_failed(message)

    def _on_failed(self, message):
        self._set_busy(False, message)

    def _set_busy(self, busy, text):
        self._busy = busy
        self._status.setText(text)
        self._search_btn.setEnabled(not busy)
        self._update_buttons()
        self._on_current(self._current.currentItem(), None)

    def _update_buttons(self):
        self._download_btn.setEnabled(
            not self._busy
            and bool(self._table.selectionModel().selectedRows()))
