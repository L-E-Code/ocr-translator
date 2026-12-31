"""Window to edit the cleaning rules of the profile: regular expressions applied to the text read, before translating."""
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QTableWidget, QTableWidgetItem, QHeaderView,
    QAbstractItemView, QLineEdit, QMessageBox
)

from core.text_rules import MAX_LENGTH, MAX_RULES, TextRules, check_rule
from ui.i18n import tr
from ui.ui_theme import set_variant


class RulesEditor(QDialog):
    """`rules` is [{'find', 'replace'}]; after accept(), the edited list is in `self.rules`."""
    def __init__(self, rules, parent=None):
        super().__init__(parent)
        self.rules = list(rules)
        self.setObjectName("root")
        self.setWindowTitle(tr("Cleaning rules"))
        self.resize(620, 460)
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)
        hint = QLabel(tr("Fix recurring problems in the captured text before it is translated: a letter that is always misread, "
                         "a watermark, repeated symbols. Each rule is a regular expression, applied in this order; "
                         "leave “Replace with” empty to remove the text. The rules are stored in the profile."))
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        root.addWidget(hint)

        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels([tr("Find (regular expression)"), tr("Replace with")])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.itemChanged.connect(lambda _: self._show_test())
        root.addWidget(self.table, 1)

        self.edit_test = QLineEdit()
        self.edit_test.setPlaceholderText(tr("Paste a text here to test the rules"))
        self.edit_test.textChanged.connect(lambda _: self._show_test())
        root.addWidget(self.edit_test)
        self.lbl_test = QLabel("")
        self.lbl_test.setObjectName("muted")
        self.lbl_test.setWordWrap(True)
        root.addWidget(self.lbl_test)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.btn_add = QPushButton(tr("Add rule"))
        self.btn_add.clicked.connect(lambda: self._add_row("", "", edit=True))
        remove = QPushButton(tr("Remove"))
        remove.clicked.connect(self._remove_selected)
        cancel = QPushButton(tr("Cancel"))
        cancel.clicked.connect(self.reject)
        save = QPushButton(tr("Save"))
        set_variant(save, "primary")
        save.clicked.connect(self._save)
        row.addWidget(self.btn_add)
        row.addWidget(remove)
        row.addStretch()
        row.addWidget(cancel)
        row.addWidget(save)
        root.addLayout(row)
        for rule in self.rules:
            self._add_row(rule["find"], rule["replace"])

    def _add_row(self, find, replace, edit=False):
        r = self.table.rowCount()
        if r >= MAX_RULES:
            return
        self.table.insertRow(r)
        self.table.setItem(r, 0, QTableWidgetItem(find))
        self.table.setItem(r, 1, QTableWidgetItem(replace))
        if edit:
            self.table.setCurrentCell(r, 0)
            self.table.editItem(self.table.item(r, 0))

    def _remove_selected(self):
        for r in sorted({i.row() for i in self.table.selectedIndexes()}, reverse=True):
            self.table.removeRow(r)
        self._show_test()

    def _rows(self):
        """[(row, find, replace)] of the rows with an expression."""
        def text(r, c):
            item = self.table.item(r, c)
            return item.text() if item else ""
        return [(r, text(r, 0), text(r, 1)) for r in range(self.table.rowCount()) if text(r, 0)]

    def _show_test(self):
        sample = self.edit_test.text()
        rules = [{"find": find, "replace": replace} for _, find, replace in self._rows()]
        self.lbl_test.setText(tr("Result: {result}", result=TextRules(rules).apply(sample)) if sample else "")

    def _save(self):
        self.table.setFocus()  # closes the cell being edited, so its text counts
        rules = []
        for r, find, replace in self._rows():
            error = check_rule(find, replace)
            if not error and max(len(find), len(replace)) > MAX_LENGTH:
                error = tr("at most {n} characters", n=MAX_LENGTH)
            if error:
                self.table.setCurrentCell(r, 0)
                QMessageBox.information(self, tr("Cleaning rules"), tr("Rule {n} is not valid: {e}", n=r + 1, e=error))
                return
            rules.append({"find": find, "replace": replace})
        self.rules = rules
        self.accept()
