"""Reading, applying and saving the preferences; interface language and API key."""
import copy

from PyQt6.QtWidgets import QMessageBox, QColorDialog
from PyQt6.QtGui import QKeySequence, QColor
from PyQt6.QtCore import QTimer

from core.capture import get_roi_region
from ui.sidebar import SidebarWindow
from ui.ai_server_dialog import AIServerDialog
from ui.key_manager import KeyManagerDialog, prompt_new_key
from core import config_manager, secrets_store
from ui.i18n import tr, ui_language, set_ui_language
from core.logger_config import get_logger
from ui.ui_theme import color_swatch

logger = get_logger("Launcher")


class SettingsMixin:
    """Reading, applying and saving the preferences; interface language and API key."""

    def _connect_autosave(self):
        """Saves the preferences whenever the user changes something (with a short delay for sliders)."""
        for combo in (self.combo_monitors, self.combo_source, self.combo_target):
            combo.currentIndexChanged.connect(self.schedule_save)
        for group in (self.roi_group, self.mode_group, self.input_group):
            group.idClicked.connect(self.schedule_save)
        for slider in (self.slider_opacity, self.slider_padding, self.slider_debounce):
            slider.valueChanged.connect(self.schedule_save)
        self.chk_minimize.toggled.connect(self.schedule_save)
        self.chk_context.toggled.connect(self.schedule_save)
        self.chk_auto_profile.toggled.connect(self.schedule_save)
        self.chk_updates.toggled.connect(self.schedule_save)
        self.chk_check.toggled.connect(self.schedule_save)
        self.chk_reuse.toggled.connect(self.schedule_save)
        self.edit_window.editingFinished.connect(self.on_window_settings_changed)
        self.chk_track.toggled.connect(self.on_window_settings_changed)
        for edit in self.hotkey_edits.values():
            edit.keySequenceChanged.connect(self.schedule_save)

    def show_text_color(self):
        self.btn_text_color.setIcon(color_swatch(self.text_color_hex, 14))
        self.btn_text_color.setText(f"  {self.text_color_hex.upper()}")
        self.btn_text_color_reset.setEnabled(
            self.text_color_hex != config_manager.DEFAULT_CONFIG["overlay_text_color"])

    def on_pick_text_color(self):
        color = QColorDialog.getColor(QColor(self.text_color_hex), self, tr("Text color"))
        if color.isValid():
            self.text_color_hex = color.name()
            self.show_text_color()
            self.schedule_save()

    def on_reset_text_color(self):
        self.text_color_hex = config_manager.DEFAULT_CONFIG["overlay_text_color"]
        self.show_text_color()
        self.schedule_save()

    def schedule_save(self, *_):
        if not self._loading_settings:
            self._save_timer.start()

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    def apply_saved_config(self):
        """Loads and applies the preferences saved in config.json."""
        self._loading_settings = True
        try:
            self._apply_saved_config()
        finally:
            self._loading_settings = False

    def _apply_saved_config(self):
        # Profiles, target window, regions and hotkeys
        self.profiles = self.config.setdefault("profiles", {})
        self.glossary_file = self.config.get("glossary_file")
        self.refresh_glossary_combo()
        active = self.config.get("active_profile")
        self.active_profile = active if active in self.profiles else None
        self.chk_auto_profile.setChecked(self.config.get("auto_profile", True))
        self.refresh_profile_combo()
        hotkeys = self.config.get("hotkeys", {})
        for action, edit in self.hotkey_edits.items():
            edit.setKeySequence(QKeySequence(hotkeys.get(action, "")))
        self.edit_window.setText(self.config.get("window_title", ""))
        self.chk_track.setChecked(self.config.get("track_window", False))
        self.extra_regions = copy.deepcopy(self.config.get("extra_regions", []))

        # Monitor
        mon_idx = self.config.get("monitor_index", 0)
        if 0 <= mon_idx < self.combo_monitors.count():
            self.combo_monitors.setCurrentIndex(mon_idx)

        # Languages
        src = self.config.get("source_lang", "ja")
        tgt = self.config.get("target_lang", "en")
        self.combo_source.setCurrentIndex(max(0, self.combo_source.findData(src)))
        self.combo_target.setCurrentIndex(max(0, self.combo_target.findData(tgt)))

        # Display mode
        mode = self.config.get("display_mode", "sidebar")
        (self.radio_overlay if mode == "overlay" else self.radio_sidebar).setChecked(True)
        try:
            opacity = int(round(float(self.config.get("overlay_opacity", 1.0)) * 100))
        except (TypeError, ValueError):
            opacity = 100
        self.slider_opacity.setValue(min(100, max(30, opacity)))
        self.lbl_opacity.setText(f"{self.slider_opacity.value()}%")
        try:
            padding = int(self.config.get("overlay_padding", 20))
        except (TypeError, ValueError):
            padding = 20
        self.slider_padding.setValue(min(40, max(0, padding)))
        self.lbl_padding.setText(f"{self.slider_padding.value()} px")
        saved_color = config_manager.validate_config({"overlay_text_color": self.config.get("overlay_text_color")})[0]
        self.text_color_hex = saved_color["overlay_text_color"]
        self.show_text_color()
        self.update_overlay_options_visibility()

        self.preload_ocr()

        # Text wait and window
        try:
            debounce = int(self.config.get("debounce_ms", 200))
        except (TypeError, ValueError):
            debounce = 200
        self.slider_debounce.setValue(min(400, max(50, debounce)))
        self.lbl_debounce.setText(f"{self.slider_debounce.value()} ms")
        self.chk_minimize.setChecked(self.config.get("minimize_on_start", True))
        self.chk_updates.setChecked(self.config.get("check_updates", True))
        self.chk_context.setChecked(self.config.get("translation_context", 3) > 0)

        # Input, cleaning rules and AI
        (self.radio_clipboard if self.config.get("input_source") == "clipboard" else self.radio_screen).setChecked(True)
        self.update_input_source()
        self.text_rules = copy.deepcopy(self.config.get("text_rules", []))
        self.show_rules_count()
        self.combo_ai.setCurrentIndex(max(0, self.combo_ai.findData(self.config.get("ai_provider", "groq"))))
        self.chk_check.setChecked(self.config.get("check_translations", True))
        self.chk_reuse.setChecked(self.config.get("reuse_similar_lines", True))
        self.refresh_key_status()

        # ROI Mode
        roi_mode = self.config.get("roi_mode", "bottom_third")
        custom_roi = self.config.get("last_custom_roi")
        current_mon = self.get_current_monitor()

        self.custom_roi = copy.deepcopy(custom_roi)
        is_custom_valid = False
        if custom_roi and custom_roi.get("rel"):
            is_custom_valid = True  # attached to the target window: the position is recomputed on every capture
        elif custom_roi and current_mon:
            mon_left = current_mon['left']
            mon_top = current_mon['top']
            mon_right = mon_left + current_mon['width']
            mon_bottom = mon_top + current_mon['height']
            roi_left = custom_roi.get('left', 0)
            roi_top = custom_roi.get('top', 0)
            if mon_left <= roi_left < mon_right and mon_top <= roi_top < mon_bottom:
                is_custom_valid = True

        if roi_mode == "custom" and is_custom_valid:
            self.radio_custom.setChecked(True)
            self.selected_roi = self.custom_roi
        elif roi_mode == "bottom_half":
            self.radio_half.setChecked(True)
            self.selected_roi = get_roi_region(current_mon, "bottom_half") if current_mon else None
        elif roi_mode == "full":
            self.radio_full.setChecked(True)
            self.selected_roi = get_roi_region(current_mon, "full") if current_mon else None
        else:
            self.radio_third.setChecked(True)
            self.selected_roi = get_roi_region(current_mon, "bottom_third") if current_mon else None

        self.update_roi_info_label()

    def selected_langs(self):
        """(source language, target language) chosen in the selectors."""
        return self.combo_source.currentData(), self.combo_target.currentData()

    def collect_settings(self):
        """All the current choices in the interface, in the config.json format."""
        source_lang, target_lang = self.selected_langs()
        display_mode = "overlay" if self.radio_overlay.isChecked() else "sidebar"

        roi_mode = "bottom_third"
        if self.radio_custom.isChecked():
            roi_mode = "custom"
        elif self.radio_half.isChecked():
            roi_mode = "bottom_half"
        elif self.radio_full.isChecked():
            roi_mode = "full"

        settings = {
            "monitor_index": self.combo_monitors.currentIndex(),
            "source_lang": source_lang,
            "target_lang": target_lang,
            "display_mode": display_mode,
            "roi_mode": roi_mode,
            "minimize_on_start": self.chk_minimize.isChecked(),
            "overlay_opacity": round(self.slider_opacity.value() / 100, 2),
            "overlay_padding": self.slider_padding.value(),
            "overlay_text_color": self.text_color_hex,
            "debounce_ms": self.slider_debounce.value(),
            "last_custom_roi": self.custom_roi,
            "extra_regions": self.extra_regions,
            "window_title": self.edit_window.text().strip(),
            "track_window": self.chk_track.isChecked(),
            "glossary_file": self.glossary_file,
            "text_rules": self.text_rules,
            "input_source": "clipboard" if self.radio_clipboard.isChecked() else "screen",
            "ai_provider": self.combo_ai.currentData(),
            "check_translations": self.chk_check.isChecked(),
            "reuse_similar_lines": self.chk_reuse.isChecked(),
            "auto_profile": self.chk_auto_profile.isChecked(),
            "check_updates": self.chk_updates.isChecked(),
            "translation_context": 3 if self.chk_context.isChecked() else 0,
            "hotkeys": {a: e.keySequence().toString(QKeySequence.SequenceFormat.PortableText)
                        for a, e in self.hotkey_edits.items()},
        }
        return settings

    def save_current_settings(self):
        """Persists the current choices in config.json (and in the active profile, if any)."""
        settings = self.collect_settings()
        if self.active_profile in self.profiles:
            self.profiles[self.active_profile] = self.profile_snapshot(settings)
        settings["profiles"] = self.profiles
        settings["active_profile"] = self.active_profile
        self.config.update(copy.deepcopy(settings))
        config_manager.save_config(settings)

    def set_inputs_enabled(self, enabled):
        """Locks the settings fields while running."""
        for w in (
            self.combo_monitors, self.combo_source, self.combo_target,
            self.radio_third, self.radio_half, self.radio_full, self.radio_custom,
            self.radio_sidebar, self.radio_overlay,
            self.slider_opacity,
            self.slider_padding, self.btn_text_color, self.btn_text_color_reset, self.slider_debounce, self.btn_select_roi, self.btn_restore, self.chk_context,
            self.combo_profile, self.btn_profile_new, self.btn_profile_more, self.chk_auto_profile,
            self.combo_glossary, self.btn_glossary_new, self.btn_rules, self.radio_screen, self.radio_clipboard,
            self.combo_ai, self.btn_ai_server, self.chk_check, self.chk_reuse,
            self.edit_window, self.btn_pick_window, self.chk_track, self.btn_add_region, self.btn_remove_region,
            *self.hotkey_edits.values(),
        ):
            w.setEnabled(enabled)
        if enabled:
            self.update_roi_info_label()  # reapplies what only applies to the custom area

    def restore_defaults(self):
        """Resets every preference to its default, after confirming."""
        answer = QMessageBox.question(
            self, tr("Restore defaults"),
            tr("All preferences (monitor, areas, languages, display mode, speed settings "
            "and hotkeys) will go back to their default values. Your saved profiles are kept. Continue?"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._save_timer.stop()
        self.config = config_manager.reset_config()
        self.apply_saved_config()
        self.set_status(tr("Settings restored"), "idle")
        logger.info("Preferences restored to their default values.")

    def on_theme_changed(self, _index):
        """The colors are read when the program starts, so the new theme shows from the next start."""
        code = self.combo_theme.currentData()
        if code == self.config.get("theme", "system"):
            return
        self.config["theme"] = code
        config_manager.save_config({"theme": code})
        QMessageBox.information(self, tr("Theme"), tr("The theme changes the next time the program starts."))

    def on_ui_language_changed(self, _index):
        """Saves the interface language and rebuilds the window in it (deferred: the combo being used is replaced)."""
        code = self.combo_ui_language.currentData()
        if code == ui_language():
            return
        QTimer.singleShot(0, lambda: self.apply_ui_language(code))

    def apply_ui_language(self, code):
        """Switches the interface language without restarting. The reading panel and the history, if open, change
        the next time they are created."""
        if code == ui_language():
            return
        self._save_timer.stop()
        self.save_current_settings()
        set_ui_language(code)
        self.config["ui_language"] = code
        config_manager.save_config({"ui_language": code})

        size = self.size()
        self.initUI()  # replaces the central widget; every control is created again in the new language
        self.resize(size)
        self._fitted = True  # keeps the position and size the user already has
        self.apply_saved_config()
        self._connect_autosave()

        if self.is_running:
            self.set_inputs_enabled(False)
            self._set_start_button(True)
            self._set_pause_button(self.is_paused)
            self.btn_pause.setEnabled(True)
            self.btn_reload.setEnabled(True)
            self.set_status(tr("Capture paused") if self.is_paused else self.running_text(),
                            "paused" if self.is_paused else "running")
        elif self.init_worker is not None and self.init_worker.isRunning():
            self.set_inputs_enabled(False)
            self.btn_toggle_start.setEnabled(False)
            self.progress_bar.setVisible(True)
            self.set_status(tr("Loading AI engines…"), "loading")
        elif self.batch_window is not None and self.batch_window.busy:
            self.btn_toggle_start.setEnabled(False)  # the batch is using the engine

        if self.tray:
            self.tray.hide()
            self.tray.deleteLater()
            self._setup_tray()
        # Windows that are already open follow the new language too
        if isinstance(self.ui_window, SidebarWindow):
            self.ui_window.retranslate()
            if self._problems:
                self.ui_window.set_problem(self._problem_message())
        if self.history_window:
            self.history_window.retranslate()
        logger.info(f"Interface language changed to '{code}'.")

    # ------------------------------------------------------------------
    # Groq key and updates
    # ------------------------------------------------------------------
    def refresh_key_status(self):
        server = self.config.get("ai_provider") == "server"
        url, model = self.config.get("ai_server_url", ""), self.config.get("ai_server_model", "")
        if hasattr(self, "lbl_ai_server"):  # (this row is built before the settings page)
            self.lbl_ai_server.setText(f"{model} · {url}" if url and model else tr("No AI server configured yet."))
        self.lbl_key.setText(tr("AI server") if server else tr("AI key (Groq)"))
        self.btn_key_set.setVisible(not server)
        self.btn_key_manage.setVisible(not server)
        if server:
            self.lbl_key_status.setText(tr("{model} at {url} (changed in Settings)", model=model, url=url) if url and model
                                        else tr("Not configured: using the free translators (lower quality)"))
            return
        source = secrets_store.groq_key_source()
        count = len(secrets_store.groq_keys())
        if source == secrets_store.SOURCE_STORE:
            text = (tr("Saved in the Windows Credential Manager") if count == 1
                    else tr("{n} keys saved in the Windows Credential Manager, used in order", n=count))
        elif source == secrets_store.SOURCE_ENV:
            text = (tr("From the .env file (plain text). Use “Add key…” to store it safely.") if count == 1
                    else tr("{n} keys from the .env file (plain text). Use “Add key…” to store them safely.", n=count))
        else:
            text = tr("No key: using the free translators (lower quality)")
        self.lbl_key_status.setText(text)
        self.btn_key_manage.setEnabled(source == secrets_store.SOURCE_STORE)

    def _apply_key_to_engine(self):
        """A key changed: the translation engine already loaded picks it up without restarting."""
        engine = self.ocr_engine
        if engine is not None:
            engine.translator.refresh_groq_client()

    def on_ai_provider_chosen(self, _index):
        provider = self.combo_ai.currentData()
        if provider == "server" and not (self.config.get("ai_server_url") and self.config.get("ai_server_model")):
            if not self.on_configure_ai_server():
                provider = "groq"
        self.config["ai_provider"] = provider
        self.combo_ai.setCurrentIndex(self.combo_ai.findData(provider))
        self.refresh_key_status()
        self.save_current_settings()

    def on_configure_ai_server(self):
        """Opens the window of the AI server; True if it was saved."""
        dialog = AIServerDialog(self.config.get("ai_server_url", ""), self.config.get("ai_server_model", ""),
                                self.config.get("ai_server_timeout", 30), self)
        if not dialog.exec():
            return False
        chosen = {"ai_server_url": dialog.url, "ai_server_model": dialog.model, "ai_server_timeout": dialog.timeout}
        self.config.update(chosen)
        config_manager.save_config(chosen)
        self.refresh_key_status()
        self._apply_key_to_engine()  # (the address and the model are applied when the translation starts)
        return True

    def update_input_source(self, *_):
        self.lbl_clipboard.setVisible(self.radio_clipboard.isChecked())

    def on_set_key(self):
        if not prompt_new_key(self):
            return
        self.refresh_key_status()
        self._apply_key_to_engine()
        self.set_status(tr("Key saved"), "idle")

    def on_manage_keys(self):
        dialog = KeyManagerDialog(self)
        dialog.changed.connect(self._on_keys_changed)
        dialog.exec()

    def _on_keys_changed(self):
        self.refresh_key_status()
        self._apply_key_to_engine()
        self.set_status(tr("Keys updated"), "idle")

    def update_overlay_options_visibility(self, *_):
        self.overlay_options.setVisible(self.radio_overlay.isChecked())
