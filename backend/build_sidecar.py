"""Build the FastAPI service into the target-specific Tauri sidecar binary."""
from __future__ import annotations

import os
import platform
import shutil
import sys
from pathlib import Path

from PyInstaller.__main__ import run as pyinstaller_run


BACKEND_DIRECTORY = Path(__file__).resolve().parent
REPOSITORY_DIRECTORY = BACKEND_DIRECTORY.parent
FRONTEND_DIRECTORY = REPOSITORY_DIRECTORY / "frontend"
TAURI_DIRECTORY = FRONTEND_DIRECTORY / "src-tauri"
ENTRY_POINT = BACKEND_DIRECTORY / "desktop_server.py"


def normalize_architecture(value: str) -> str:
    machine = value.casefold().replace("-", "_")
    if machine in {"amd64", "x86_64", "x64"}:
        return "x86_64"
    if machine in {"arm64", "aarch64"}:
        return "aarch64"
    raise SystemExit(f"Unsupported desktop CPU architecture for PyInstaller: {value}")


def detect_host_triple() -> str:
    architecture = normalize_architecture(platform.machine())
    if sys.platform == "win32":
        return f"{architecture}-pc-windows-msvc"
    if sys.platform == "darwin":
        return f"{architecture}-apple-darwin"
    if sys.platform.startswith("linux"):
        return f"{architecture}-unknown-linux-gnu"
    raise SystemExit(f"Unsupported PyInstaller host platform: {sys.platform}")


def build() -> Path:
    requested_target = os.environ.get("TAURI_ENV_TARGET_TRIPLE", "").strip()
    host_target = detect_host_triple()
    target = requested_target or host_target
    if target != host_target:
        raise SystemExit(
            "PyInstaller sidecars must be built on their target OS and architecture. "
            f"Requested {target}; current build host is {host_target}."
        )

    if not ENTRY_POINT.is_file():
        raise SystemExit(f"Backend entry point is missing: {ENTRY_POINT}")

    build_root = BACKEND_DIRECTORY / ".desktop-build" / target
    distribution = build_root / "dist"
    work = build_root / "work"
    specs = build_root / "spec"
    for directory in (distribution, work, specs):
        directory.mkdir(parents=True, exist_ok=True)

    arguments = [
        str(ENTRY_POINT),
        "--name", "workspace-backend",
        "--onefile",
        "--noconsole",
        "--clean",
        "--noconfirm",
        "--log-level", "WARN",
        "--distpath", str(distribution),
        "--workpath", str(work),
        "--specpath", str(specs),
        "--paths", str(BACKEND_DIRECTORY),
        "--collect-all", "keyring",
        "--collect-all", "uvicorn",
        "--copy-metadata", "keyring",
    ]
    pyinstaller_run(arguments)

    extension = ".exe" if "windows" in target else ""
    built_binary = distribution / f"workspace-backend{extension}"
    if not built_binary.is_file():
        raise SystemExit(f"PyInstaller did not produce the expected sidecar: {built_binary}")

    sidecar_directory = TAURI_DIRECTORY / "binaries"
    sidecar_directory.mkdir(parents=True, exist_ok=True)
    destination = sidecar_directory / f"workspace-backend-{target}{extension}"
    pending = destination.with_name(destination.name + ".pending")
    shutil.copy2(built_binary, pending)
    os.replace(pending, destination)
    return destination


if __name__ == "__main__":
    result = build()
    print(f"Built Tauri backend sidecar: {result}")
