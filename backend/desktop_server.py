"""Entry point used by the Tauri desktop host and its packaged sidecar."""
from __future__ import annotations

import uvicorn

from app import app


if __name__ == "__main__":
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=8000,
        log_config=None,
        log_level=None,
        access_log=False,
    )
