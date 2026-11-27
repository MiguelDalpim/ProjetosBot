"""Logs no console e em arquivo com rotação diária (logs/bot.log)."""
from __future__ import annotations

import logging
import sys
from logging.handlers import TimedRotatingFileHandler

from . import paths

_FMT = "%(asctime)s | %(levelname)-7s | %(name)-22s | %(message)s"


def setup_logging(level: str = "INFO") -> None:
    paths.ensure_dirs()
    root = logging.getLogger()
    if getattr(root, "_cortes_configured", False):
        return
    root.setLevel(level)
    fmt = logging.Formatter(_FMT, "%Y-%m-%d %H:%M:%S")

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(console)

    fileh = TimedRotatingFileHandler(paths.LOGS / "bot.log", when="midnight",
                                     backupCount=14, encoding="utf-8")
    fileh.setFormatter(fmt)
    root.addHandler(fileh)

    errh = TimedRotatingFileHandler(paths.LOGS / "erros.log", when="midnight",
                                    backupCount=30, encoding="utf-8")
    errh.setLevel(logging.WARNING)
    errh.setFormatter(fmt)
    root.addHandler(errh)

    class _WinResetFilter(logging.Filter):
        def filter(self, rec: logging.LogRecord) -> bool:
            return not (rec.name == "asyncio" and "10054" in str(rec.exc_info[1] if rec.exc_info else ""))
    for h in root.handlers:
        h.addFilter(_WinResetFilter())

    for noisy in ("urllib3", "httpx", "httpx2", "faster_whisper", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    root._cortes_configured = True  # type: ignore[attr-defined]
