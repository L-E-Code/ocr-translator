import multiprocessing
import sys


if __name__ == "__main__":
    multiprocessing.freeze_support()  # in the packaged build, the process of Whisper starts here and goes no further
    from core.logger_config import setup_logger
    logger = setup_logger()
    if "--selftest" in sys.argv:
        from core.selftest import run
        sys.exit(run())
    from ui.launcher import run_gui
    run_gui()
