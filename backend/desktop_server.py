"""Entry point used by the Tauri desktop host and its packaged sidecar."""
from __future__ import annotations

import sys


def _configure_console_encoding() -> None:
    """Keep Unicode model output from crashing the packaged Windows sidecar."""
    for output_stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(output_stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="backslashreplace")
            except (OSError, ValueError):
                pass


_configure_console_encoding()

import uvicorn

from app import app


if __name__ == "__main__":
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=8000,
        log_config=None,
        log_level=None,
        access_log=False,
        timeout_graceful_shutdown=10,
    )
    server = uvicorn.Server(config)
    app.state.uvicorn_server = server
    server.run()
