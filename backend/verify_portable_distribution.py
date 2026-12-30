from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
PORTABLE_DIR = ROOT / "portable"
MANIFEST_PATH = PORTABLE_DIR / "portable-manifest.json"
PINNED_SERVER_BUILD = "build 13382"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def inspect_executable(path: Path, label: str) -> None:
    with path.open("rb") as source:
        if source.read(2) != b"MZ":
            raise RuntimeError(f"{label} is not a valid Windows executable: {path}")


def inspect_llama_server(path: Path) -> str:
    inspect_executable(path, "llama-server.exe")
    result = subprocess.run(
        [str(path), "--version"],
        cwd=str(path.parent),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        check=False,
    )
    output = (result.stdout + "\n" + result.stderr).strip()
    if result.returncode != 0:
        raise RuntimeError(
            f"Portable llama-server.exe --version exited {result.returncode}: {output[:2000]}"
        )
    if PINNED_SERVER_BUILD not in output:
        raise RuntimeError(
            f"Portable llama-server is not the pinned CPU build: {output[:2000]}"
        )
    return output


def inventory() -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for path in sorted(PORTABLE_DIR.rglob("*")):
        if not path.is_file() or path == MANIFEST_PATH:
            continue
        entries.append(
            {
                "path": path.relative_to(PORTABLE_DIR).as_posix(),
                "size": path.stat().st_size,
                "sha256": sha256_file(path),
            }
        )
    return entries


def write_manifest() -> None:
    if not PORTABLE_DIR.is_dir():
        raise RuntimeError(f"Portable application directory is missing: {PORTABLE_DIR}")
    app = PORTABLE_DIR / "local-ai-workspace.exe"
    if not app.is_file():
        raise RuntimeError("Portable application is missing local-ai-workspace.exe at its root.")
    inspect_executable(app, "Local AI Workspace desktop")

    sidecars = sorted(PORTABLE_DIR.rglob("workspace-backend*.exe"))
    if len(sidecars) != 1:
        raise RuntimeError(
            f"Expected exactly one portable Workspace backend sidecar, found {len(sidecars)}."
        )
    inspect_executable(sidecars[0], "Workspace backend sidecar")

    llama_servers = sorted(PORTABLE_DIR.rglob("llama-server.exe"))
    if len(llama_servers) != 1:
        raise RuntimeError(
            f"Expected exactly one portable llama-server.exe, found {len(llama_servers)}."
        )
    version = inspect_llama_server(llama_servers[0])
    files = inventory()
    if not files:
        raise RuntimeError("Portable application folder has no files.")

    manifest = {
        "format_version": 1,
        "platform": "windows-x64",
        "application": "Local AI Workspace",
        "server_build": "b13382",
        "server_version": version,
        "app_executable": "local-ai-workspace.exe",
        "backend_sidecar": sidecars[0].relative_to(PORTABLE_DIR).as_posix(),
        "llama_server": llama_servers[0].relative_to(PORTABLE_DIR).as_posix(),
        "files": files,
    }
    MANIFEST_PATH.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def verify_manifest() -> None:
    if not MANIFEST_PATH.is_file():
        raise RuntimeError(
            f"Portable manifest is missing: {MANIFEST_PATH}. "
            "Download the current UNIFIED_APP main-branch Code ZIP."
        )
    try:
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    except Exception as error:
        raise RuntimeError(f"Could not parse portable manifest: {error}") from error
    if (
        manifest.get("format_version") != 1
        or manifest.get("platform") != "windows-x64"
        or manifest.get("application") != "Local AI Workspace"
        or manifest.get("server_build") != "b13382"
    ):
        raise RuntimeError("Portable manifest has an unsupported format, application, platform, or server build.")

    declared = manifest.get("files")
    if not isinstance(declared, list) or not declared:
        raise RuntimeError("Portable manifest has no file inventory.")

    expected: set[str] = set()
    for item in declared:
        if not isinstance(item, dict):
            raise RuntimeError("Portable manifest contains a malformed file entry.")
        relative = item.get("path")
        if not isinstance(relative, str) or not relative:
            raise RuntimeError("Portable manifest contains an empty file path.")
        posix = PurePosixPath(relative)
        if posix.is_absolute() or ".." in posix.parts or "\\" in relative:
            raise RuntimeError(f"Unsafe path in portable manifest: {relative!r}")
        normalized = posix.as_posix()
        if normalized in expected:
            raise RuntimeError(f"Duplicate portable manifest path: {normalized}")
        expected.add(normalized)

        path = PORTABLE_DIR.joinpath(*posix.parts)
        try:
            path.resolve().relative_to(PORTABLE_DIR.resolve())
        except ValueError as error:
            raise RuntimeError(f"Portable manifest path escapes its root: {relative}") from error
        if not path.is_file():
            raise RuntimeError(f"Portable application file is missing: {relative}")
        if path.stat().st_size != item.get("size"):
            raise RuntimeError(f"Portable application file has wrong size: {relative}")
        if sha256_file(path) != item.get("sha256"):
            raise RuntimeError(f"Portable application file failed SHA-256 verification: {relative}")

    actual = {
        path.relative_to(PORTABLE_DIR).as_posix()
        for path in PORTABLE_DIR.rglob("*")
        if path.is_file() and path != MANIFEST_PATH
    }
    if actual != expected:
        raise RuntimeError(
            "Portable manifest inventory mismatch. "
            f"Missing={sorted(expected - actual)}; unexpected={sorted(actual - expected)}"
        )

    app_path = PORTABLE_DIR / manifest.get("app_executable", "")
    sidecar_path = PORTABLE_DIR.joinpath(*PurePosixPath(manifest.get("backend_sidecar", "")).parts)
    server_path = PORTABLE_DIR.joinpath(*PurePosixPath(manifest.get("llama_server", "")).parts)
    for label, path in (
        ("desktop executable", app_path),
        ("backend sidecar", sidecar_path),
        ("llama.cpp server", server_path),
    ):
        if not path.is_file():
            raise RuntimeError(f"Portable manifest points to a missing {label}: {path}")
        inspect_executable(path, label)

    server_version = inspect_llama_server(server_path)
    if server_version != manifest.get("server_version"):
        raise RuntimeError("Portable llama.cpp server version differs from its manifest.")

    print(
        f"PASS: portable Workspace archive; {len(expected)} files SHA-256 verified; "
        f"desktop, backend sidecar and {server_version}",
        flush=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify the runnable Windows desktop distribution committed inside the UNIFIED_APP Code ZIP."
    )
    parser.add_argument("--write-manifest", action="store_true")
    args = parser.parse_args()
    if args.write_manifest:
        write_manifest()
    verify_manifest()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f"Portable Workspace verification failed: {error}", file=sys.stderr, flush=True)
        raise SystemExit(1) from error
