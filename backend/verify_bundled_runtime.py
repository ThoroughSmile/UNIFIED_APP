from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = ROOT / "frontend" / "src-tauri" / "resources" / "llama.cpp"
MANIFEST_PATH = RUNTIME_DIR / "bundle-manifest.json"

PINNED_RELEASE = "b13382"
PINNED_ARCHIVE_NAME = "llama-b13382-bin-win-cpu-x64.zip"
PINNED_ARCHIVE_SIZE = 27_541_830
PINNED_ARCHIVE_SHA256 = "20aab477f9245f1924a4daf1f3743b02332351a661ac26da0a2d2ae12c908f68"
PINNED_SERVER_BUILD = "build 13382"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def relative_files() -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    for path in sorted(RUNTIME_DIR.rglob("*")):
        if not path.is_file() or path == MANIFEST_PATH:
            continue
        files.append(
            {
                "path": path.relative_to(RUNTIME_DIR).as_posix(),
                "size": path.stat().st_size,
                "sha256": sha256_file(path),
            }
        )
    return files


def inspect_server(server_path: Path) -> str:
    try:
        result = subprocess.run(
            [str(server_path), "--version"],
            cwd=str(server_path.parent),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
    except Exception as error:
        raise RuntimeError(f"Could not execute bundled llama-server.exe --version: {error}") from error

    output = (result.stdout + "\n" + result.stderr).strip()
    if result.returncode != 0:
        raise RuntimeError(
            f"Bundled llama-server.exe --version exited {result.returncode}: {output[:2000]}"
        )
    if PINNED_SERVER_BUILD not in output:
        raise RuntimeError(
            f"Bundled llama-server is not the pinned {PINNED_RELEASE} build: {output[:2000]}"
        )
    return output


def write_manifest(archive_sha256: str, archive_size: int) -> None:
    if archive_sha256.lower() != PINNED_ARCHIVE_SHA256 or archive_size != PINNED_ARCHIVE_SIZE:
        raise RuntimeError("The source archive metadata does not match the pinned llama.cpp release.")
    if not RUNTIME_DIR.is_dir():
        raise RuntimeError(f"Bundled llama.cpp directory is missing: {RUNTIME_DIR}")

    servers = sorted(RUNTIME_DIR.rglob("llama-server.exe"))
    if len(servers) != 1:
        raise RuntimeError(f"Expected exactly one llama-server.exe; found {len(servers)}.")
    server_path = servers[0]
    server_version = inspect_server(server_path)
    files = relative_files()
    if not files:
        raise RuntimeError("The bundled llama.cpp runtime directory contains no files.")

    manifest = {
        "format_version": 1,
        "release": PINNED_RELEASE,
        "archive": {
            "name": PINNED_ARCHIVE_NAME,
            "size": PINNED_ARCHIVE_SIZE,
            "sha256": PINNED_ARCHIVE_SHA256,
        },
        "server_path": server_path.relative_to(RUNTIME_DIR).as_posix(),
        "server_version": server_version,
        "files": files,
    }
    MANIFEST_PATH.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def verify_manifest() -> None:
    if not MANIFEST_PATH.is_file():
        raise RuntimeError(
            f"Bundled runtime manifest is missing: {MANIFEST_PATH}. "
            "Download the current UNIFIED_APP main-branch Code ZIP."
        )
    try:
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    except Exception as error:
        raise RuntimeError(f"Could not parse bundled runtime manifest: {error}") from error

    if manifest.get("format_version") != 1 or manifest.get("release") != PINNED_RELEASE:
        raise RuntimeError("The bundled llama.cpp manifest has an unsupported format or release.")
    archive = manifest.get("archive")
    if not isinstance(archive, dict):
        raise RuntimeError("The bundled llama.cpp manifest has no archive identity.")
    if (
        archive.get("name") != PINNED_ARCHIVE_NAME
        or archive.get("size") != PINNED_ARCHIVE_SIZE
        or archive.get("sha256") != PINNED_ARCHIVE_SHA256
    ):
        raise RuntimeError("The bundled llama.cpp archive identity differs from the pinned release.")

    declared = manifest.get("files")
    if not isinstance(declared, list) or not declared:
        raise RuntimeError("The bundled llama.cpp manifest has no file inventory.")

    expected_paths: set[str] = set()
    for entry in declared:
        if not isinstance(entry, dict):
            raise RuntimeError("The bundled llama.cpp manifest contains an invalid file entry.")
        relative = entry.get("path")
        if not isinstance(relative, str) or not relative:
            raise RuntimeError("A bundled llama.cpp manifest path is empty.")
        posix = PurePosixPath(relative)
        if posix.is_absolute() or ".." in posix.parts or "\\" in relative:
            raise RuntimeError(f"Unsafe path in bundled llama.cpp manifest: {relative!r}")
        normalized = posix.as_posix()
        if normalized in expected_paths:
            raise RuntimeError(f"Duplicate path in bundled llama.cpp manifest: {normalized}")
        expected_paths.add(normalized)

        target = RUNTIME_DIR.joinpath(*posix.parts)
        try:
            target.resolve().relative_to(RUNTIME_DIR.resolve())
        except ValueError as error:
            raise RuntimeError(f"Bundled runtime path escapes its directory: {relative}") from error
        if not target.is_file():
            raise RuntimeError(f"Bundled llama.cpp file is missing: {relative}")
        actual_size = target.stat().st_size
        if actual_size != entry.get("size"):
            raise RuntimeError(
                f"Bundled llama.cpp file has the wrong size: {relative} "
                f"(expected {entry.get('size')}, got {actual_size})"
            )
        actual_hash = sha256_file(target)
        if actual_hash != entry.get("sha256"):
            raise RuntimeError(f"Bundled llama.cpp file failed SHA-256 verification: {relative}")

    actual_paths = {
        path.relative_to(RUNTIME_DIR).as_posix()
        for path in RUNTIME_DIR.rglob("*")
        if path.is_file() and path != MANIFEST_PATH
    }
    if actual_paths != expected_paths:
        missing = sorted(expected_paths - actual_paths)
        unexpected = sorted(actual_paths - expected_paths)
        raise RuntimeError(
            f"Bundled llama.cpp file inventory differs from its manifest. "
            f"Missing={missing}; unexpected={unexpected}"
        )

    server_relative = manifest.get("server_path")
    if server_relative not in expected_paths or PurePosixPath(server_relative).name != "llama-server.exe":
        raise RuntimeError("The bundled llama.cpp manifest points to an invalid server executable.")
    server_path = RUNTIME_DIR.joinpath(*PurePosixPath(server_relative).parts)
    server_version = inspect_server(server_path)
    if server_version != manifest.get("server_version"):
        raise RuntimeError("The bundled llama.cpp server version output differs from its manifest.")

    print(
        f"PASS: repository-bundled llama.cpp {PINNED_RELEASE}; "
        f"{len(expected_paths)} files SHA-256 verified; {server_version}",
        flush=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify the pinned llama.cpp runtime committed into the UNIFIED_APP repository ZIP."
    )
    parser.add_argument("--write-manifest", action="store_true")
    parser.add_argument("--archive-sha256", default="")
    parser.add_argument("--archive-size", type=int, default=0)
    args = parser.parse_args()

    if args.write_manifest:
        write_manifest(args.archive_sha256, args.archive_size)
    verify_manifest()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f"Bundled llama.cpp verification failed: {error}", file=sys.stderr, flush=True)
        raise SystemExit(1) from error
