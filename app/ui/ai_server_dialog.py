"""Window to configure the user's own AI server (OpenAI-compatible: LM Studio, Ollama, a paid service)."""
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QPushButton, QComboBox, QLineEdit, QMessageBox, QSpinBox
)
from PyQt6.QtCore import QThread, pyqtSignal

from core import secrets_store
from core.ai_server import PRESETS, AIServerClient, clean_url, origin
from ui.i18n import tr
from ui.ui_theme import set_variant


class ServerTest(QThread):
    """Lists the models of the server and, with a model chosen, asks it for a word."""
    result = pyqtSignal(list, str)  # models, error message

    def __init__(self, url, key, model, timeout):
        super().__init__()
        self.url, self.key, self.model, self.timeout = url, key, model, timeout

    def run(self):
        models = []
        try:
            client = AIServerClient(self.url, self.key, self.timeout)
            try:
                models = client.list_models()
            except Exception:
                if not self.model:
                    raise  # (some services do not list their models, but do translate)
            if self.model:
                client.chat.completions.create(messages=[{"role": "user", "content": "Reply with: OK"}], model=self.model)
            self.result.emit(models, "")
        except Exception as e:
            self.result.emit(models, str(e)[:300] or type(e).__name__)


class AIServerDialog(QDialog):
    """After accept(), `url`, `model` and `timeout` hold what was chosen; the key is already in the Credential Manager."""
    def __init__(self, url, model, timeout, parent=None):
        super().__init__(parent)
        self.url, self.model, self.timeout = url, model, timeout
        self._test = None
        self.setObjectName("root")
        self.setWindowTitle(tr("AI server"))
        self.resize(560, 330)
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)
        hint = QLabel(tr("Any server that speaks the OpenAI protocol: a model on this computer (LM Studio, Ollama) or an online "
                         "service. The text is sent to this address. If the server does not answer, the free online "
                         "translators are used."))
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        root.addWidget(hint)

        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(10)
        self.combo_url = QComboBox()
        self.combo_url.setEditable(True)
        for name, address in PRESETS:
            self.combo_url.addItem(f"{name} — {address}", address)
        # The list shows the names; the field keeps only the address
        self.combo_url.activated.connect(lambda i: self.combo_url.setEditText(self.combo_url.itemData(i)))
        self.combo_url.setEditText(url or PRESETS[0][1])
        self.combo_url.editTextChanged.connect(lambda _: self._refresh_key_hint())
        self.combo_model = QComboBox()
        self.combo_model.setEditable(True)
        self.combo_model.setEditText(model)
        self.combo_model.lineEdit().setPlaceholderText(tr("Use “Test” to list the models of the server"))
        self.edit_key = QLineEdit()
        self.edit_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.btn_forget = QPushButton(tr("Remove"))
        self.btn_forget.clicked.connect(self._forget_key)
        self.spin_timeout = QSpinBox()
        self.spin_timeout.setRange(5, 120)
        self.spin_timeout.setSuffix(" s")
        self.spin_timeout.setValue(timeout)
        key_row = QHBoxLayout()
        key_row.addWidget(self.edit_key, 1)
        key_row.addWidget(self.btn_forget)
        for r, (label, field) in enumerate(((tr("Address"), self.combo_url), (tr("Model"), self.combo_model),
                                            (tr("Key"), key_row), (tr("Time limit"), self.spin_timeout))):
            lbl = QLabel(label)
            lbl.setObjectName("muted")
            grid.addWidget(lbl, r, 0)
            grid.addLayout(field, r, 1) if isinstance(field, QHBoxLayout) else grid.addWidget(field, r, 1)
        grid.setColumnStretch(1, 1)
        root.addLayout(grid)
        self.lbl_result = QLabel("")
        self.lbl_result.setObjectName("muted")
        self.lbl_result.setWordWrap(True)
        root.addWidget(self.lbl_result)
        root.addStretch()

        row = QHBoxLayout()
        row.setSpacing(8)
        self.btn_test = QPushButton(tr("Test"))
        self.btn_test.clicked.connect(self.test)
        cancel = QPushButton(tr("Cancel"))
        cancel.clicked.connect(self.reject)
        self.btn_save = QPushButton(tr("Save"))
        set_variant(self.btn_save, "primary")
        self.btn_save.clicked.connect(self._save)
        for b in (self.btn_test, self.btn_save):
            b.setAutoDefault(False)
        row.addWidget(self.btn_test)
        row.addStretch()
        row.addWidget(cancel)
        row.addWidget(self.btn_save)
        root.addLayout(row)
        self._refresh_key_hint()

    # ------------------------------------------------------------------
    def _saved_key(self):
        address = clean_url(self.combo_url.currentText())
        return secrets_store.ai_server_key(origin(address)) if address else ""

    def _refresh_key_hint(self):
        saved = bool(self._saved_key())
        self.edit_key.setPlaceholderText(tr("Saved in the Windows Credential Manager") if saved
                                         else tr("Only if the server asks for one"))
        self.btn_forget.setVisible(saved)

    def _forget_key(self):
        secrets_store.set_ai_server_key("", "")
        self._refresh_key_hint()

    def _address(self):
        """The address typed, or None after telling the user what is wrong with it."""
        address = clean_url(self.combo_url.currentText())
        if address is None:
            QMessageBox.information(self, tr("AI server"), tr(
                "This address cannot be used. It must start with https://, or with http:// for this computer and the local "
                "network, for example http://localhost:1234/v1."))
        return address

    def test(self):
        address = self._address()
        if address is None:
            return
        self.btn_test.setEnabled(False)
        self.lbl_result.setText(tr("Testing…"))
        self._test = ServerTest(address, self.edit_key.text().strip() or self._saved_key(),
                                self.combo_model.currentText().strip(), self.spin_timeout.value())
        self._test.result.connect(self._on_tested)
        self._test.start()

    def _on_tested(self, models, error):
        self.btn_test.setEnabled(True)
        model = self.combo_model.currentText().strip()
        if models:
            self.combo_model.clear()
            self.combo_model.addItems(models)
            self.combo_model.setEditText(model)
        if error:
            self.lbl_result.setText(tr("It did not work: {e}", e=error))
        elif model:
            self.lbl_result.setText(tr("It works: the model “{model}” answered.", model=model))
        else:
            self.lbl_result.setText(tr("Connected: {n} models. Choose one.", n=len(models)))

    def _save(self):
        address, model = self._address(), self.combo_model.currentText().strip()
        if address is None:
            return
        if not model:
            QMessageBox.information(self, tr("AI server"), tr("Choose the model."))
            return
        key = self.edit_key.text().strip()
        if key:
            saved, error = secrets_store.set_ai_server_key(origin(address), key)
            if not saved:
                QMessageBox.critical(self, tr("Error"), tr("Could not save the key:\n{e}", e=tr(error)))
                return
        self.url, self.model, self.timeout = address, model, self.spin_timeout.value()
        self.accept()

    def done(self, result):
        """A test still running is kept until it ends: a thread must not be destroyed while it works."""
        if self._test is not None:
            try:
                self._test.result.disconnect(self._on_tested)
            except TypeError:
                pass
            if self._test.isRunning():
                _abandoned.append(self._test)  # kept until it ends, without holding the window
                self._test.finished.connect(lambda t=self._test: _abandoned.remove(t))
        super().done(result)


_abandoned = []
