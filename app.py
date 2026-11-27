from __future__ import annotations

import logging
import os
import sys
import tempfile
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tkinter import messagebox
import tkinter as tk

from cinema_watcher.config import data_dir
from cinema_watcher.performance import (
    SingleInstanceGuard,
    apply_low_impact_to_current_process,
    enable_dpi_awareness,
)
from cinema_watcher.ui import CinemaWatcherApp


def _configure_logging(root_dir: Path) -> None:
    log_path = root_dir / "cinema_watcher.log"
    handler = RotatingFileHandler(log_path, maxBytes=1_048_576, backupCount=2, encoding="utf-8")
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    handler.setFormatter(formatter)
    root_logger = logging.getLogger("cinema_watcher")
    root_logger.setLevel(logging.INFO)
    if not root_logger.handlers:
        root_logger.addHandler(handler)

    def _thread_excepthook(args: threading.ExceptHookArgs) -> None:
        root_logger.error(
            "Uncaught thread exception in %s",
            getattr(args.thread, "name", "unknown"),
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    threading.excepthook = _thread_excepthook


def main() -> int:
    enable_dpi_awareness()
    apply_low_impact_to_current_process()
    if "--smoke-test" in sys.argv:
        marker_index = sys.argv.index("--smoke-test") + 1
        marker = Path(sys.argv[marker_index]) if marker_index < len(sys.argv) else None
        with tempfile.TemporaryDirectory(
            prefix="cinema-exe-smoke-", ignore_cleanup_errors=True
        ) as temporary:
            os.environ["CINEMA_WATCHER_DATA_DIR"] = temporary
            _configure_logging(Path(temporary))
            app = CinemaWatcherApp()
            app.update_idletasks()
            valid = len(app.notebook.tabs()) == 4 and len(app.cinema_tree.get_children()) == 0
            if marker:
                marker.write_text("EXE_SMOKE_OK" if valid else "EXE_SMOKE_FAILED", encoding="utf-8")
            app._on_close()
            logging.shutdown()
            return 0 if valid else 1

    root_dir = data_dir()
    _configure_logging(root_dir)
    guard = SingleInstanceGuard(str(root_dir.resolve()))
    if not guard.acquire():
        root = tk.Tk()
        root.withdraw()
        messagebox.showwarning("已在运行", "影院排片监测已经在运行中，请勿同时打开多个实例。")
        root.destroy()
        return 0
    try:
        CinemaWatcherApp().mainloop()
        return 0
    finally:
        guard.release()


if __name__ == "__main__":
    raise SystemExit(main())
