"""Entry point used by the Tauri desktop host and its packaged sidecar."""
from __future__ import annotations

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
