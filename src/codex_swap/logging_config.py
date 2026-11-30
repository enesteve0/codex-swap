"""The ``codex-swap`` logger: a rotating file in the data root, plus stderr with ``--debug``.

Ported from Claude Swap's logging_config.py (realiti4/claude-swap, MIT): 1 MB per file, three
backups, INFO by default, DEBUG with ``--debug``. The file and its directory are created on the
first record actually written, so a command that logs nothing leaves no trace. Records carry
account slots, states and error kinds, never tokens, request headers or response bodies.
"""
from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import data_paths
from .fsutil import make_private_dirs

LOGGER_NAME = "codex-swap"
MAX_BYTES = 1024 * 1024
BACKUP_COUNT = 3


class _LazyDirRotatingFileHandler(RotatingFileHandler):
    """Creates the data root (0700) and the log (0600) on the first emit. A log that cannot be
    written is dropped silently: logging must never print a traceback over the command's output."""

    def _open(self):  # type: ignore[override]
        make_private_dirs(Path(self.baseFilename).parent)
        descriptor = os.open(self.baseFilename, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        return os.fdopen(descriptor, "a", encoding=self.encoding, errors=self.errors)

    def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802
        pass


class _StderrHandler(logging.StreamHandler):
    """Writes to whatever ``sys.stderr`` is at the time, so records emitted while the dashboard
    owns the terminal go to Textual's capture instead of drawing over the screen."""

    def emit(self, record: logging.LogRecord) -> None:
        self.stream = sys.stderr
        super().emit(record)


def setup_logging(debug: bool = False, log_path: Path | None = None) -> logging.Logger:
    """Attach the file handler (and the stderr one with ``debug``), replacing earlier ones."""
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.DEBUG if debug else logging.INFO)
    for handler in list(logger.handlers):
        handler.close()
        logger.removeHandler(handler)
    file_handler = _LazyDirRotatingFileHandler(log_path or data_paths.log_path(), maxBytes=MAX_BYTES,
                                               backupCount=BACKUP_COUNT, delay=True, encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
    logger.addHandler(file_handler)
    if debug:
        console = _StderrHandler()
        console.setLevel(logging.DEBUG)
        console.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        logger.addHandler(console)
    return logger


def log_switch(before: int | None, after: int) -> None:
    """Record a switch of the selected account by slot (Claude Swap's ``_perform_switch`` lines):
    "Switched from account 1 to 2", or "Activated account 2 (no prior live account)" when nothing was
    selected. A pin of the account already selected is not a switch and logs nothing. Every manual
    switch (``LocalBackend.change``) and every engine switch (``PoolSource.switch_to``) logs here; the
    menu bar's Switch history reads these lines (``menubar.parse_switch_history``)."""
    logger = logging.getLogger(LOGGER_NAME)
    if before is None:
        logger.info("Activated account %d (no prior live account)", after)
    elif before != after:
        logger.info("Switched from account %d to %d", before, after)
