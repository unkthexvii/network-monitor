"""Logging handlers.

The application keeps exactly one log file per log type. When a file reaches
its size limit it is truncated and rewritten from the beginning instead of
creating numbered rotation backups (app.log.1, app.log.2, ...).
"""
from __future__ import annotations

import logging
import os


class RewritingFileHandler(logging.FileHandler):
    """Write to a single log file, truncating it in place when maxBytes is reached.

    The file is also truncated when the handler is created (startup), so each
    run starts with a fresh log. No backup/rotated files are ever created.
    """

    def __init__(self, filename, maxBytes: int = 10 * 1024 * 1024, encoding: str = "utf-8"):
        self.maxBytes = maxBytes
        super().__init__(filename, mode="w", encoding=encoding)

    def emit(self, record):
        try:
            msg = self.format(record)
            text = msg + self.terminator
            data_len = len(text.encode(self.encoding or "utf-8", errors="replace"))
            if self.stream is None:
                self.stream = self._open()
            try:
                current_size = os.fstat(self.stream.fileno()).st_size
            except Exception:
                current_size = self.stream.tell()
            # Rewrite the same file from the start once the next record would
            # exceed the cap. Always keep at least the newest record.
            if current_size > 0 and current_size + data_len > self.maxBytes:
                self.stream.close()
                self.stream = self._open()  # mode "w" truncates the same file
            self.stream.write(text)
            self.flush()
        except Exception:
            self.handleError(record)
