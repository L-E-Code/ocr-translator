"""Background threads of the launcher (model loading, OCR preload, update check)."""
from PyQt6.QtCore import QThread, pyqtSignal

from core import config_manager, updater
from core.logger_config import get_logger

logger = get_logger("Launcher")


class ModelInitWorker(QThread):
    """
    Background thread that initializes the OCR/Translation models
    without freezing the user interface.
    """
    finished_signal = pyqtSignal(object)
    error_signal = pyqtSignal(str)

    def __init__(self, source_lang, target_lang):
        super().__init__()
        self.source_lang = source_lang
        self.target_lang = target_lang

    def run(self):
        logger.info(f"ModelInitWorker: Loading OCR/Translation engines ({self.source_lang} -> {self.target_lang})...")
        try:
            from core.ocr import OCRTranslator  # heavy import: only here, outside the interface thread
            config = config_manager.load_config()
            engine = OCRTranslator(
                source_lang=self.source_lang,
                target_lang=self.target_lang,
                groq_models=config.get("groq_models"),
                context_lines=config.get("translation_context", 3),
                settings=config,
            )
            logger.info("ModelInitWorker: Engines initialized successfully.")
            self.finished_signal.emit(engine)
        except Exception as e:
            logger.error(f"ModelInitWorker: Failed to load engines: {e}", exc_info=True)
            self.error_signal.emit(str(e))


class OCRPreload(QThread):
    """
    Imports the OCR engine in the background right after the window opens, so it is usually loaded by the time the user
    clicks start.
    """
    def run(self):
        try:
            from core import ocr  # noqa: F401
        except Exception as e:
            logger.warning(f"OCR preload failed: {e}")


class UpdateCheck(QThread):
    """Asks GitHub for the latest release in the background (only reads the version)."""
    found = pyqtSignal(dict)

    def run(self):
        release = updater.check_for_update()
        if release:
            self.found.emit(release)
