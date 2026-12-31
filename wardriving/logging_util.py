# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Logging setup + request logging.

The service logs to a rotating file under XDG state dir (default
~/.local/state/wardriving/wardriving.log, 5 MB x 5 backups) AND to stderr
(which systemd captures into the journal). `RequestLogMiddleware` wraps a WSGI
app to emit a per-request line:  METHOD path status duration_ms
"""
import logging
import logging.handlers
import os
import time
from pathlib import Path

log = logging.getLogger("wardriving")


def setup_logging(level: int = logging.INFO) -> None:
    """Configure the wardriving loggers: rotating file + stderr (journal)."""
    if getattr(log, "_wardriving_logging_configured", False):
        return
    log.setLevel(level)

    fmt = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )

    state_dir = os.environ.get("WARD_STATE_DIR", str(Path.home() / ".local" / "state" / "wardriving"))
    Path(state_dir).mkdir(parents=True, exist_ok=True)
    fh = logging.handlers.RotatingFileHandler(
        os.path.join(state_dir, "wardriving.log"),
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
    )
    fh.setFormatter(fmt)

    ch = logging.StreamHandler()
    ch.setFormatter(fmt)

    log.addHandler(fh)
    log.addHandler(ch)
    log._wardriving_logging_configured = True


class RequestLogMiddleware:
    """WSGI middleware that logs one line per request."""

    def __init__(self, app, logger: logging.Logger | None = None):
        self.app = app
        self.log = logger or log

    def __call__(self, environ, start_response):
        start = time.monotonic()
        method = environ.get("REQUEST_METHOD", "-")
        path = environ.get("PATH_INFO", "-")
        qs = environ.get("QUERY_STRING", "")
        path = f"{path}?{qs}" if qs else path
        status_holder = {}

        def _start_response(status, headers, exc_info=None):
            status_holder["status"] = status
            return start_response(status, headers, exc_info)

        try:
            return self.app(environ, _start_response)
        finally:
            code = (status_holder.get("status") or "???").split(" ", 1)[0]
            ms = int((time.monotonic() - start) * 1000)
            self.log.info("%s %s -> %s (%dms)", method, path, code, ms)
