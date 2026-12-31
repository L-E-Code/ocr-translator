"""Windows to correct translations: the lines of one card, and the list of the saved translations of a language pair."""
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QTableWidget, QTableWidgetItem, QHeaderView,
    QAbstractItemView, QLineEdit, QPlainTextEdit, QMessageBox, QScrollArea, QFrame, QWidget
)
from PyQt6.QtCore import Qt, QTimer

from core.languages import language
from ui.i18n import tr
from ui.ui_theme import set_variant


def _dialog_layout(dialog, title, hint):
    dialog.setObjectName("root")
    dialog.setWindowTitle(title)
    root = QVBoxLayout(dialog)
    root.setContentsMargins(18, 16, 18, 16)
    root.setSpacing(10)
    label = QLabel(hint)
    label.setObjectName("hint")
    label.setWordWrap(True)
    root.addWidget(label)
    return root


def _save_failed(parent):
    QMessageBox.critical(parent, tr("Error"), tr("The correction could not be saved. See the log for details."))


class CorrectionDialog(QDialog):
    """Corrects the lines of one card. `save(original, translation)` stores one and returns True if it worked."""
    def __init__(self, parts, save, parent=None):
        super().__init__(parent)
        self.save = save
        self.changes = {}  # what was saved: {original: translation}
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)  # the panel it opens from is on top too
        self.resize(520, 340)
        root = _dialog_layout(self, tr("Correct the translation"),
                              tr("Your translation is used from now on whenever this text appears."))
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        column = QVBoxLayout(content)
        column.setContentsMargins(0, 0, 4, 0)
        self.fields = []
        for original, translation in parts:
            label = QLabel(original)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setObjectName("original")
            label.setWordWrap(True)
            column.addWidget(label)
            edit = QPlainTextEdit(translation)
            edit.setTabChangesFocus(True)
            edit.setMinimumHeight(70)
            column.addWidget(edit)
            self.fields.append((original, translation, edit))
        column.addStretch()
        area.setWidget(content)
        root.addWidget(area, 1)

        row = QHBoxLayout()
        row.addStretch()
        cancel = QPushButton(tr("Cancel"))
        cancel.clicked.connect(self.reject)
        self.btn_save = QPushButton(tr("Save"))
        set_variant(self.btn_save, "primary")
        self.btn_save.clicked.connect(self._save)
        row.addWidget(cancel)
        row.addWidget(self.btn_save)
        root.addLayout(row)

    def _save(self):
        for original, translation, edit in self.fields:
            new = " ".join(edit.toPlainText().split())
            if not new or new == translation or self.changes.get(original) == new:
                continue
            if not self.save(original, new):
                _save_failed(self)
                return
            self.changes[original] = new
        self.accept()


class TranslationEditor(QDialog):
    """
    The saved translations of a language pair, the user's corrections first. `store` is the translation cache and
    `save(original, translation)` stores a correction (an empty translation removes it).
    """
    LIMIT = 300

    def __init__(self, store, source, target, save, parent=None):
        super().__init__(parent)
        self.store, self.source, self.target, self.save = store, source, target, save
        self.changes = {}  # not saved yet: {original: translation}, '' for a correction to remove
        self.resize(760, 520)
        pair = f"{tr(language(source).label)} → {tr(language(target).label)}"
        root = _dialog_layout(self, tr("Saved translations — {pair}", pair=pair), tr(
            "Change the translation of a line and it is used from now on whenever that text appears. "
            "Lines you corrected come first, marked with ✓."))

        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("Search the original or the translation…"))
        self.search.setClearButtonEnabled(True)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self.reload)
        self.search.textChanged.connect(lambda _: self._search_timer.start())
        root.addWidget(self.search)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["", tr("Original"), tr("Translation")])
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(0, 32)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.itemChanged.connect(self._on_edited)
        self.table.itemSelectionChanged.connect(self._refresh_buttons)
        root.addWidget(self.table, 1)
        self.lbl_note = QLabel("")
        self.lbl_note.setObjectName("hint")
        root.addWidget(self.lbl_note)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.btn_remove = QPushButton(tr("Remove correction"))
        self.btn_remove.clicked.connect(self._remove_selected)
        row.addWidget(self.btn_remove)
        row.addStretch()
        cancel = QPushButton(tr("Cancel"))
        cancel.clicked.connect(self.reject)
        self.btn_save = QPushButton(tr("Save"))
        set_variant(self.btn_save, "primary")
        self.btn_save.clicked.connect(self._save)
        row.addWidget(cancel)
        row.addWidget(self.btn_save)
        root.addLayout(row)
        self.reload()

    def reload(self):
        lines = self.store.saved_lines(self.source, self.target, self.search.text(), self.LIMIT)
        self.table.blockSignals(True)
        self.table.setRowCount(len(lines))
        for r, (original, translation, corrected) in enumerate(lines):
            mark = QTableWidgetItem("✓" if corrected else "")
            mark.setData(Qt.ItemDataRole.UserRole, corrected)
            first = QTableWidgetItem(original)
            for item in (mark, first):
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.table.setItem(r, 0, mark)
            self.table.setItem(r, 1, first)
            self.table.setItem(r, 2, QTableWidgetItem(self.changes.get(original, translation)))
        self.table.blockSignals(False)
        if not lines:
            note = tr("Nothing found.") if self.search.text().strip() else tr("No translation saved yet for these languages.")
        elif len(lines) == self.LIMIT:
            note = tr("Showing the {n} most recent lines; search to find the others.", n=self.LIMIT)
        else:
            note = tr("1 line") if len(lines) == 1 else tr("{n} lines", n=len(lines))
        self.lbl_note.setText(note)
        self._refresh_buttons()

    def _on_edited(self, item):
        if item.column() == 2:
            text = " ".join(item.text().split())
            original = self.table.item(item.row(), 1).text()
            if text or self.table.item(item.row(), 0).data(Qt.ItemDataRole.UserRole):
                self.changes[original] = text
            else:
                self.changes.pop(original, None)  # an empty translation of a line that was not corrected: nothing to do

    def _selected_corrections(self):
        rows = {i.row() for i in self.table.selectedIndexes()}
        return [r for r in rows if self.table.item(r, 0).data(Qt.ItemDataRole.UserRole)]

    def _refresh_buttons(self):
        self.btn_remove.setEnabled(bool(self._selected_corrections()))

    def _remove_selected(self):
        for r in self._selected_corrections():
            self.table.item(r, 2).setText("")  # removed when the user saves

    def _save(self):
        self.table.setFocus()  # closes the cell being edited, so its text counts
        for original, translation in list(self.changes.items()):
            if not self.save(original, translation):
                _save_failed(self)
                return
            del self.changes[original]
        self.accept()
