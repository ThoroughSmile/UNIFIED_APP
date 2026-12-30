"""Workspace-owned llama.cpp runtime and GGUF model storage.

The first supported local runtime targets Windows x64 and Linux x64 CPU builds.
Runtime archives are pinned to an upstream release and SHA-256 verified before
extraction. Models are imported into the Workspace-owned model directory.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit
from typing import Any, BinaryIO

import httpx
import psutil


RUNTIME_RELEASE = "b13382"
RUNTIME_ASSETS = {
    ("Windows", "x86_64"): {
        "filename": "llama-b13382-bin-win-cpu-x64.zip",
        "url": "https://github.com/ggml-org/llama.cpp/releases/download/b13382/llama-b13382-bin-win-cpu-x64.zip",
        "sha256": "20aab477f9245f1924a4daf1f3743b02332351a661ac26da0a2d2ae12c908f68",
        "size": 27_541_830,
        "format": "zip",
        "binary": "llama-server.exe",
    },
    ("Linux", "x86_64"): {
        "filename": "llama-b13382-bin-ubuntu-x64.tar.gz",
        "url": "https://github.com/ggml-org/llama.cpp/releases/download/b13382/llama-b13382-bin-ubuntu-x64.tar.gz",
        "sha256": "71c79b3b7123e4be81fa3e3751309b64e9c758c710f29dc834ee70991f33d578",
        "size": 24_610_151,
        "format": "tar.gz",
        "binary": "llama-server",
    },
}
MAX_RUNTIME_ARCHIVE_BYTES = 100 * 1024 * 1024
MAX_RUNTIME_EXPANDED_BYTES = 700 * 1024 * 1024
MAX_RUNTIME_ARCHIVE_ENTRIES = 5_000
MAX_MODEL_BYTES = 100 * 1024**3
CHUNK_BYTES = 1024 * 1024


class LlamaRuntimeError(RuntimeError):
    """A managed llama.cpp runtime or model operation failed."""


def normalize_huggingface_model_url(value: str, *, require_gguf: bool = True) -> str:
    """Validate Hugging Face URLs and normalize model-page blob links to direct resolve links."""
    if not isinstance(value, str) or not value.strip() or len(value) > 4_096:
        raise LlamaRuntimeError("Enter a valid Hugging Face GGUF file link.")
    try:
        parsed = urlsplit(value.strip())
        host = (parsed.hostname or "").casefold()
        allowed_host = (
            host == "huggingface.co" or host.endswith(".huggingface.co")
            or host == "hf.co" or host.endswith(".hf.co")
        )
        if (
            parsed.scheme.casefold() != "https"
            or not allowed_host
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or (require_gguf and not parsed.path.casefold().endswith(".gguf"))
        ):
            raise LlamaRuntimeError(
                "Use a public HTTPS link to a .gguf file hosted on Hugging Face."
            )
        path = re.sub(r"/blob/", "/resolve/", parsed.path, count=1, flags=re.IGNORECASE)
        return urlunsplit(("https", host, path, parsed.query, ""))
    except ValueError as error:
        raise LlamaRuntimeError("The Hugging Face model link is invalid.") from error


def _platform_key() -> tuple[str, str]:
    system = platform.system()
    machine = platform.machine().casefold().replace("-", "_")
    if machine in {"amd64", "x64", "x86_64"}:
        machine = "x86_64"
    return system, machine


def _safe_archive_path(root: Path, archive_name: str) -> Path:
    """Resolve a POSIX archive member and reject traversal/absolute paths."""
    normalized = archive_name.replace("\\", "/")
    member = PurePosixPath(normalized)
    if member.is_absolute() or not member.parts or any(part in {"", ".", ".."} for part in member.parts):
        raise LlamaRuntimeError("The llama.cpp runtime archive contains an unsafe path.")
    destination = root.joinpath(*member.parts).resolve()
    if not destination.is_relative_to(root.resolve()):
        raise LlamaRuntimeError("The llama.cpp runtime archive contains an unsafe path.")
    return destination


def _safe_extract_zip(archive: Path, destination: Path) -> None:
    expanded = 0
    with zipfile.ZipFile(archive) as bundle:
        entries = bundle.infolist()
        if len(entries) > MAX_RUNTIME_ARCHIVE_ENTRIES:
            raise LlamaRuntimeError("The llama.cpp runtime archive contains too many files.")
        for entry in entries:
            target = _safe_archive_path(destination, entry.filename)
            mode = (entry.external_attr >> 16) & 0xFFFF
            if mode and (mode & 0o170000) == 0o120000:
                raise LlamaRuntimeError("The llama.cpp runtime archive contains a symbolic link.")
            expanded += entry.file_size
            if expanded > MAX_RUNTIME_EXPANDED_BYTES:
                raise LlamaRuntimeError("The llama.cpp runtime archive expands beyond the safety limit.")
            if entry.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(entry, "r") as source, target.open("xb") as output:
                shutil.copyfileobj(source, output, CHUNK_BYTES)


def _safe_tar_symlink_target(root: Path, link_path: Path, link_name: str) -> Path:
    """Resolve a relative tar symlink target and keep it inside the extraction root."""
    raw = str(link_name or "")
    relative = PurePosixPath(raw.replace("\\", "/"))
    if not raw or relative.is_absolute() or "\x00" in raw or (relative.parts and ":" in relative.parts[0]):
        raise LlamaRuntimeError("The llama.cpp runtime archive contains an unsafe symbolic link.")
    resolved = (link_path.parent / Path(*relative.parts)).resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise LlamaRuntimeError("The llama.cpp runtime archive contains an unsafe symbolic link.")
    return resolved


def _safe_extract_tar(archive: Path, destination: Path) -> None:
    expanded = 0
    pending_hardlinks: list[tuple[tarfile.TarInfo, Path]] = []
    root = destination.resolve()
    with tarfile.open(archive, "r:gz") as bundle:
        entries = bundle.getmembers()
        if len(entries) > MAX_RUNTIME_ARCHIVE_ENTRIES:
            raise LlamaRuntimeError("The llama.cpp runtime archive contains too many files.")
        for entry in entries:
            target = _safe_archive_path(destination, entry.name)
            expanded += entry.size
            if expanded > MAX_RUNTIME_EXPANDED_BYTES:
                raise LlamaRuntimeError("The llama.cpp runtime archive expands beyond the safety limit.")
            if entry.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            if entry.issym():
                _safe_tar_symlink_target(root, target, entry.linkname)
                if target.exists() or target.is_symlink():
                    raise LlamaRuntimeError("The llama.cpp runtime archive contains duplicate paths.")
                try:
                    target.symlink_to(entry.linkname)
                except (OSError, NotImplementedError) as error:
                    raise LlamaRuntimeError(
                        f"Could not create an internal llama.cpp runtime link '{entry.name}': {error}"
                    ) from error
                continue
            if entry.islnk():
                pending_hardlinks.append((entry, target))
                continue
            if not entry.isfile():
                raise LlamaRuntimeError(
                    f"The llama.cpp runtime archive contains an unsupported file type at '{entry.name}'."
                )
            source = bundle.extractfile(entry)
            if source is None:
                raise LlamaRuntimeError(
                    f"A file in the llama.cpp runtime archive could not be read: '{entry.name}'."
                )
            with source, target.open("xb") as output:
                shutil.copyfileobj(source, output, CHUNK_BYTES)
            if os.name != "nt":
                target.chmod(entry.mode & 0o755)

    # Resolve hardlinks after ordinary files so archive member ordering is irrelevant.
    unresolved = pending_hardlinks
    while unresolved:
        remaining: list[tuple[tarfile.TarInfo, Path]] = []
        created = 0
        for entry, target in unresolved:
            link_target = _safe_archive_path(destination, entry.linkname)
            if link_target.is_symlink():
                raise LlamaRuntimeError("The llama.cpp runtime archive contains an unsafe hard link.")
            if link_target.is_file():
                if target.exists() or target.is_symlink():
                    raise LlamaRuntimeError("The llama.cpp runtime archive contains duplicate paths.")
                try:
                    os.link(link_target, target)
                except OSError as error:
                    raise LlamaRuntimeError(
                        f"Could not create an internal llama.cpp runtime hard link '{entry.name}': {error}"
                    ) from error
                created += 1
            else:
                remaining.append((entry, target))
        if not remaining:
            break
        if not created:
            raise LlamaRuntimeError("The llama.cpp runtime archive contains an unresolved hard link.")
        unresolved = remaining


def _validate_server_binary(binary: Path, *, system: str | None = None) -> None:
    """Check that the extracted llama-server is a regular PE or ELF executable."""
    current_system = system or platform.system()
    if binary.is_symlink() or not binary.is_file() or binary.stat().st_size < 4:
        raise LlamaRuntimeError("The downloaded llama-server path is not a regular executable file.")
    with binary.open("rb") as executable_file:
        signature = executable_file.read(4)
    expected_signature = (
        b"MZ"
        if current_system == "Windows"
        else bytes((0x7F, 0x45, 0x4C, 0x46))
    )
    if not signature.startswith(expected_signature):
        raise LlamaRuntimeError(
            "The downloaded llama-server executable has an unexpected file signature."
        )


def _find_server_binary(
    extraction_root: Path,
    binary_name: str,
    *,
    system: str | None = None,
) -> Path:
    """Find the real PE/ELF server binary, ignoring non-binary launch wrappers."""
    root = extraction_root.resolve()
    rejected: list[str] = []
    candidates = sorted(
        extraction_root.rglob(binary_name),
        key=lambda item: (len(item.parts), str(item)),
    )
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
            if not resolved.is_relative_to(root) or not resolved.is_file():
                rejected.append(f"{candidate.relative_to(extraction_root)}: not an internal file")
                continue
            _validate_server_binary(resolved, system=system)
            return resolved
        except (OSError, RuntimeError, ValueError) as error:
            try:
                relative = candidate.relative_to(extraction_root)
            except ValueError:
                relative = candidate
            try:
                header = candidate.read_bytes()[:4].hex()
            except OSError:
                header = "unreadable"
            rejected.append(f"{relative}: header={header} ({error})")

    detail = "; ".join(rejected[:12]) or "no matching file was present"
    raise LlamaRuntimeError(
        f"The llama.cpp archive contains no valid {binary_name} executable. Candidates: {detail}"
    )


class LlamaCppRuntimeManager:
    """Own runtime installation, GGUF model files, and one llama-server process."""

    def __init__(
        self,
        data_directory: str | Path,
        *,
        startup_timeout: float = 240.0,
        http_timeout: float = 1.5,
        http_client_factory: Any = httpx.Client,
        process_factory: Any = subprocess.Popen,
        sleep: Any = time.sleep,
    ):
        self.data_directory = Path(data_directory).expanduser().resolve()
        self.runtime_directory = self.data_directory / "runtime" / "llama.cpp"
        bundled_runtime = os.environ.get("WORKSPACE_BUNDLED_LLAMA_DIR", "").strip()
        self.bundled_runtime_directory = (
            Path(bundled_runtime).expanduser()
            if bundled_runtime else None
        )
        self.default_models_directory = self.data_directory / "models"
        self.models_directory_config_path = self.data_directory / "models-directory.json"
        self.model_display_names_path = self.data_directory / "model-display-names.json"
        self.hidden_models_path = self.data_directory / "hidden-models.json"
        self.models_directory = self.default_models_directory
        self.logs_directory = self.data_directory / "logs"
        self.process_state_path = self.runtime_directory / "managed-process.json"
        self.startup_timeout = max(1.0, float(startup_timeout))
        self.http_timeout = max(0.1, float(http_timeout))
        self.http_client_factory = http_client_factory
        self.process_factory = process_factory
        self.sleep = sleep
        self._lock = threading.RLock()
        self._load_progress_lock = threading.Lock()
        self._load_progress_state: dict[str, Any] = {
            "active": False,
            "stage": "idle",
            "message": "No model load is in progress.",
        }
        self._process: Any = None
        self._process_is_psutil = False
        self._log_handle: Any = None
        self._model_id: str | None = None
        self._model_path: Path | None = None
        self._base_url: str | None = None
        self._load_config: dict[str, Any] = {}
        self._load_started_at: float | None = None
        self._last_model_load_time_ms: float | None = None
        self._last_error: str | None = None
        self._startup_cancel_event: threading.Event | None = None

        for directory in (self.runtime_directory, self.default_models_directory, self.logs_directory):
            directory.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                directory.chmod(0o700)
        self.models_directory = self._load_models_directory()
        self.models_directory.mkdir(parents=True, exist_ok=True)
        self._recover_owned_process()

    def _load_models_directory(self) -> Path:
        """Restore the user's chosen GGUF folder, falling back safely to the default."""
        try:
            info = self.models_directory_config_path.lstat()
            if self.models_directory_config_path.is_symlink() or not self.models_directory_config_path.is_file():
                return self.default_models_directory.resolve()
            if info.st_size > 16 * 1024:
                return self.default_models_directory.resolve()
            settings = json.loads(self.models_directory_config_path.read_text(encoding="utf-8"))
            value = settings.get("path") if isinstance(settings, dict) else None
            if not isinstance(value, str) or not value.strip():
                return self.default_models_directory.resolve()
            candidate = Path(value).expanduser()
            if not candidate.is_absolute():
                return self.default_models_directory.resolve()
            candidate.mkdir(parents=True, exist_ok=True)
            target_info = candidate.lstat()
            if candidate.is_symlink() or not candidate.is_dir():
                return self.default_models_directory.resolve()
            return candidate.resolve()
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return self.default_models_directory.resolve()

    def set_models_directory(self, value: str | Path) -> dict[str, Any]:
        """Select an existing local model folder without moving or deleting its files."""
        if not isinstance(value, (str, Path)) or not str(value).strip():
            raise LlamaRuntimeError("Choose a model folder.")
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            raise LlamaRuntimeError("The model folder must be an absolute path.")
        with self._lock:
            if self._is_process_running():
                raise LlamaRuntimeError("Unload the active model before changing the model folder.")
            try:
                info = candidate.lstat()
                if candidate.is_symlink() or not candidate.is_dir():
                    raise LlamaRuntimeError("The selected model folder must be a real directory.")
                resolved = candidate.resolve(strict=True)
                if not resolved.is_dir():
                    raise LlamaRuntimeError("The selected model folder is not a directory.")
                temporary = self.models_directory_config_path.with_name(
                    self.models_directory_config_path.name + f".{uuid.uuid4().hex}.tmp"
                )
                temporary.write_text(json.dumps({"path": str(resolved)}, indent=2), encoding="utf-8")
                if os.name != "nt":
                    temporary.chmod(0o600)
                os.replace(temporary, self.models_directory_config_path)
            except LlamaRuntimeError:
                raise
            except OSError as error:
                raise LlamaRuntimeError(f"Could not save the model folder: {error}") from error
            self.models_directory = resolved
            free_bytes = shutil.disk_usage(self.models_directory).free
            return {
                "models_directory": str(self.models_directory),
                "free_bytes": free_bytes,
            }

    @property
    def runtime_manifest(self) -> dict[str, Any] | None:
        path = self.runtime_directory / RUNTIME_RELEASE / "workspace-runtime.json"
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return value if isinstance(value, dict) else None

    @property
    def managed_binary_path(self) -> Path | None:
        manifest = self.runtime_manifest
        if not manifest or manifest.get("release") != RUNTIME_RELEASE:
            return None
        relative = manifest.get("binary")
        if not isinstance(relative, str):
            return None
        release_root = (self.runtime_directory / RUNTIME_RELEASE).resolve()
        candidate = (release_root / relative).resolve()
        if not candidate.is_relative_to(release_root):
            return None
        if candidate.is_file() and candidate.name in {"llama-server", "llama-server.exe"}:
            return candidate
        return None

    @property
    def bundled_binary_path(self) -> Path | None:
        """Return the validated llama-server shipped inside the desktop application."""
        root = self.bundled_runtime_directory
        if root is None or root.is_symlink() or not root.is_dir():
            return None
        filename = "llama-server.exe" if os.name == "nt" else "llama-server"
        try:
            return _find_server_binary(root, filename, system=platform.system())
        except LlamaRuntimeError:
            return None

    def detect_existing_binary(self) -> Path | None:
        """Find a pre-existing llama-server executable without a manual path setting."""
        filename = "llama-server.exe" if os.name == "nt" else "llama-server"
        candidates: list[Path] = []
        for name in ("llama-server.exe", "llama-server"):
            located = shutil.which(name)
            if located:
                candidates.append(Path(located))

        configured = os.environ.get("LLAMA_SERVER_PATH") or os.environ.get("LLAMA_CPP_DIR")
        if configured:
            configured_path = Path(configured).expanduser()
            candidates.extend((
                configured_path, configured_path / filename,
                configured_path / "bin" / filename,
                configured_path / "build" / "bin" / filename,
            ))

        roots = [Path.home() / "llama.cpp", Path.home() / ".local" / "bin"]
        if os.name == "nt":
            roots.extend((
                Path("C:/llama.cpp"),
                Path("D:/llama.cpp"),
                Path("D:/AI/llama.cpp"),
                Path("D:/AI/llama"),
            ))
        for variable in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"):
            value = os.environ.get(variable)
            if value:
                base = Path(value)
                roots.extend((
                    base / "llama.cpp", base / "Programs" / "llama.cpp",
                    base / "llama.cpp" / "bin", base / "Programs" / "llama.cpp" / "bin",
                ))
        for root in roots:
            candidates.extend((
                root / filename,
                root / "bin" / filename,
                root / "build" / "bin" / filename,
                root / "build" / "bin" / "Release" / filename,
                root / "build" / "bin" / "RelWithDebInfo" / filename,
            ))

        seen: set[str] = set()
        for candidate in candidates:
            try:
                resolved = candidate.expanduser().resolve(strict=True)
                key = os.path.normcase(str(resolved))
                if key in seen or not resolved.is_file():
                    continue
                seen.add(key)
                _validate_server_binary(resolved)
                return resolved
            except (OSError, LlamaRuntimeError, RuntimeError, ValueError):
                continue
        return None

    @property
    def binary_path(self) -> Path | None:
        return (
            self.bundled_binary_path
            or self.managed_binary_path
            or self.detect_existing_binary()
        )

    def install_runtime(self) -> dict[str, Any]:
        """Download, checksum-verify, and atomically install the pinned runtime."""
        with self._lock:
            if self._is_process_running():
                raise LlamaRuntimeError("Stop the loaded model before updating the llama.cpp runtime.")
            asset = RUNTIME_ASSETS.get(_platform_key())
            if asset is None:
                system, machine = _platform_key()
                raise LlamaRuntimeError(
                    f"Managed llama.cpp downloads are not yet available for {system} {machine}."
                )
            existing = self.binary_path
            if existing is not None:
                return self.status()

            self.runtime_directory.mkdir(parents=True, exist_ok=True)
            archive_path = self.runtime_directory / f".{uuid.uuid4().hex}.{asset['format'].replace('.', '-')}"
            staging = Path(tempfile.mkdtemp(prefix=".install-", dir=self.runtime_directory))
            try:
                digest = hashlib.sha256()
                downloaded = 0
                timeout = httpx.Timeout(connect=20.0, read=120.0, write=30.0, pool=20.0)
                with self.http_client_factory(timeout=timeout, follow_redirects=True) as client:
                    with client.stream("GET", asset["url"]) as response:
                        response.raise_for_status()
                        header_size = response.headers.get("content-length")
                        if header_size and int(header_size) > MAX_RUNTIME_ARCHIVE_BYTES:
                            raise LlamaRuntimeError("The llama.cpp runtime download exceeds the size limit.")
                        with archive_path.open("xb") as output:
                            for chunk in response.iter_bytes(CHUNK_BYTES):
                                if not chunk:
                                    continue
                                downloaded += len(chunk)
                                if downloaded > MAX_RUNTIME_ARCHIVE_BYTES:
                                    raise LlamaRuntimeError("The llama.cpp runtime download exceeds the size limit.")
                                digest.update(chunk)
                                output.write(chunk)
                if downloaded != asset["size"]:
                    raise LlamaRuntimeError(
                        f"The llama.cpp runtime download was incomplete ({downloaded} of {asset['size']} bytes)."
                    )
                if digest.hexdigest() != asset["sha256"]:
                    raise LlamaRuntimeError("The llama.cpp runtime checksum did not match the official release digest.")

                extracted = Path(staging) / "files"
                extracted.mkdir()
                if asset["format"] == "zip":
                    _safe_extract_zip(archive_path, extracted)
                else:
                    _safe_extract_tar(archive_path, extracted)

                binary = _find_server_binary(
                    extracted,
                    asset["binary"],
                    system=platform.system(),
                )
                if os.name != "nt":
                    binary.chmod(binary.stat().st_mode | 0o100)

                final_directory = self.runtime_directory / RUNTIME_RELEASE
                staged_directory = Path(staging) / "release"
                os.replace(extracted, staged_directory)
                relative_binary = binary.relative_to(extracted).as_posix()
                metadata = {
                    "release": RUNTIME_RELEASE,
                    "asset": asset["filename"],
                    "sha256": asset["sha256"],
                    "size": downloaded,
                    "binary": relative_binary,
                    "installed_at": time.time(),
                }
                (staged_directory / "workspace-runtime.json").write_text(
                    json.dumps(metadata, indent=2), encoding="utf-8"
                )
                backup = self.runtime_directory / f".old-{uuid.uuid4().hex}"
                if final_directory.exists():
                    os.replace(final_directory, backup)
                try:
                    os.replace(staged_directory, final_directory)
                except Exception:
                    if backup.exists() and not final_directory.exists():
                        os.replace(backup, final_directory)
                    raise
                if backup.exists():
                    shutil.rmtree(backup, ignore_errors=True)
                installed_binary = self.binary_path
                if installed_binary is None:
                    raise LlamaRuntimeError("The installed llama.cpp executable could not be verified.")
                return self.status()
            except LlamaRuntimeError:
                raise
            except (httpx.HTTPError, OSError, ValueError, tarfile.TarError, zipfile.BadZipFile) as error:
                raise LlamaRuntimeError(f"Could not install llama.cpp: {error}") from error
            finally:
                archive_path.unlink(missing_ok=True)
                shutil.rmtree(staging, ignore_errors=True)

    @staticmethod
    def _safe_model_name(filename: str) -> str:
        raw_name = str(filename or "").replace("\\", "/").split("/")[-1]
        if not raw_name.casefold().endswith(".gguf"):
            raise LlamaRuntimeError("Only GGUF model files can be imported.")
        stem = raw_name[:-5]
        stem = re.sub(r"[^A-Za-z0-9._ ()-]", "_", stem).strip(" ._")
        if not stem or stem.upper() in {"CON", "PRN", "AUX", "NUL"} or re.fullmatch(r"(COM|LPT)[1-9]", stem.upper()):
            stem = "imported-model"
        return stem[:150] + ".gguf"

    def import_model(self, source: BinaryIO, filename: str) -> dict[str, Any]:
        """Copy an uploaded GGUF into managed storage and validate its file header."""
        safe_name = self._safe_model_name(filename)
        with self._lock:
            if self._is_process_running():
                # Importing is safe while a model is loaded, but avoid writing large
                # files while the runtime is allocating constrained system memory.
                pass
            stem = Path(safe_name).stem
            destination = self.models_directory / safe_name
            if destination.exists():
                destination = self.models_directory / f"{stem}-{uuid.uuid4().hex[:8]}.gguf"
            temporary = destination.with_name(destination.name + f".{uuid.uuid4().hex}.partial")
            total = 0
            try:
                source.seek(0)
                first = source.read(4)
                if first != b"GGUF":
                    raise LlamaRuntimeError("The selected file does not have a valid GGUF header.")
                free_bytes = shutil.disk_usage(self.models_directory).free
                with temporary.open("xb") as output:
                    output.write(first)
                    total = len(first)
                    while True:
                        chunk = source.read(CHUNK_BYTES)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_MODEL_BYTES:
                            raise LlamaRuntimeError("The model exceeds the 100 GiB import limit.")
                        if total > free_bytes:
                            raise LlamaRuntimeError("There is not enough free storage space to import this model.")
                        output.write(chunk)
                    output.flush()
                    os.fsync(output.fileno())
                if total < 32:
                    raise LlamaRuntimeError("The selected GGUF file is too small to be a valid model.")
                if os.name != "nt":
                    temporary.chmod(0o600)
                os.replace(temporary, destination)
            except LlamaRuntimeError:
                temporary.unlink(missing_ok=True)
                raise
            except OSError as error:
                temporary.unlink(missing_ok=True)
                raise LlamaRuntimeError(f"Could not import the model: {error}") from error
            return self._model_entry(destination)

    def download_model(self, url: str) -> dict[str, Any]:
        """Download a public Hugging Face GGUF into Workspace-owned model storage."""
        current_url = normalize_huggingface_model_url(url)
        requested_filename = unquote(PurePosixPath(urlsplit(current_url).path).name)
        safe_name = self._safe_model_name(requested_filename)
        temporary: Path | None = None
        timeout = httpx.Timeout(connect=20.0, read=120.0, write=30.0, pool=20.0)
        try:
            free_bytes = shutil.disk_usage(self.models_directory).free
            with self.http_client_factory(timeout=timeout, follow_redirects=False) as client:
                for _ in range(6):
                    with client.stream("GET", current_url) as response:
                        if response.status_code in {301, 302, 303, 307, 308}:
                            location = response.headers.get("location")
                            if not location:
                                raise LlamaRuntimeError("The model download redirected without a destination.")
                            current_url = normalize_huggingface_model_url(
                                urljoin(current_url, location), require_gguf=False
                            )
                            continue
                        response.raise_for_status()
                        header_size = response.headers.get("content-length")
                        if header_size:
                            try:
                                declared_size = int(header_size)
                            except ValueError as error:
                                raise LlamaRuntimeError("The model download returned an invalid file size.") from error
                            if declared_size > MAX_MODEL_BYTES or declared_size > free_bytes:
                                raise LlamaRuntimeError("The model is larger than the available storage space.")

                        destination = self.models_directory / safe_name
                        if destination.exists():
                            destination = self.models_directory / (
                                Path(safe_name).stem + "-" + uuid.uuid4().hex[:8] + ".gguf"
                            )
                        temporary = destination.with_name(destination.name + f".{uuid.uuid4().hex}.partial")
                        total = 0
                        prefix = bytearray()
                        with temporary.open("xb") as output:
                            for chunk in response.iter_bytes(CHUNK_BYTES):
                                if not chunk:
                                    continue
                                if len(prefix) < 4:
                                    prefix.extend(chunk[: 4 - len(prefix)])
                                    if len(prefix) == 4 and bytes(prefix) != b"GGUF":
                                        raise LlamaRuntimeError("The downloaded file is not a valid GGUF model.")
                                total += len(chunk)
                                if total > MAX_MODEL_BYTES or total > free_bytes:
                                    raise LlamaRuntimeError("The model exceeds the available storage limit.")
                                output.write(chunk)
                            output.flush()
                            os.fsync(output.fileno())
                        if bytes(prefix) != b"GGUF" or total < 32:
                            raise LlamaRuntimeError("The downloaded file is not a complete GGUF model.")
                        if os.name != "nt":
                            temporary.chmod(0o600)
                        os.replace(temporary, destination)
                        temporary = None
                        return self._model_entry(destination)
                raise LlamaRuntimeError("The model download redirected too many times.")
        except LlamaRuntimeError:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            raise
        except (httpx.HTTPError, OSError, ValueError) as error:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            raise LlamaRuntimeError(f"Could not download the model: {error}") from error

    def _read_model_display_names_document(self) -> dict[str, Any]:
        """Read Workspace-owned aliases without following links or trusting malformed data."""
        path = self.model_display_names_path
        try:
            info = path.lstat()
        except FileNotFoundError:
            return {"version": 1, "folders": {}}
        except OSError as error:
            raise LlamaRuntimeError(f"Could not read model display names: {error}") from error
        if path.is_symlink() or not path.is_file() or info.st_size > 128 * 1024:
            raise LlamaRuntimeError("The model display-name settings file is invalid.")
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise LlamaRuntimeError("The model display-name settings file is unreadable.") from error
        if not isinstance(document, dict) or document.get("version") != 1 or not isinstance(document.get("folders"), dict):
            raise LlamaRuntimeError("The model display-name settings file has an unsupported format.")
        return document

    @staticmethod
    def _friendly_model_name(filename: str) -> str:
        """Create a concise display name from a GGUF filename, not its repository path."""
        stem = Path(filename).stem
        quantization_match = re.search(
            r"(?:[-_. ]+)(Q[0-9]+(?:_[A-Z0-9]+)+)$", stem, re.IGNORECASE
        )
        quantization = quantization_match.group(1).upper() if quantization_match else None
        base = stem[:quantization_match.start()].strip(" -_.") if quantization_match else stem
        base = re.sub(r"(?i)\bqwen(?=\d)", "Qwen ", base)
        base = re.sub(r"(?i)(\d+(?:\.\d+)?)[b]\b", r"\1B", base)
        # A period between digits is part of decimal model versions (for example Qwen3.5).
        base = re.sub(r"(?<!\d)\.(?!\d)", " ", base)
        base = re.sub(r"[-_]+", " ", base)
        base = re.sub(r"\s+", " ", base).strip()
        acronyms = {
            "gpt": "GPT", "llama": "LLaMA", "oss": "OSS", "gguf": "GGUF",
            "bf16": "BF16", "f16": "F16", "fp16": "FP16", "glm": "GLM",
            "yi": "Yi", "qwen": "Qwen",
        }
        words = []
        for token in base.split():
            folded = token.casefold()
            if folded in acronyms:
                token = acronyms[folded]
            elif re.fullmatch(r"\d+(?:\.\d+)?b", token, re.IGNORECASE):
                token = token[:-1] + "B"
            elif token.isalpha():
                token = token.capitalize()
            words.append(token)
        label = " ".join(words).strip() or stem
        return f"{label} {quantization}" if quantization else label

    def _model_display_names_for_folder(self) -> dict[str, str]:
        document = self._read_model_display_names_document()
        raw = document["folders"].get(str(self.models_directory.resolve()), {})
        if not isinstance(raw, dict):
            return {}
        return {
            model_id: name for model_id, name in raw.items()
            if isinstance(model_id, str) and isinstance(name, str) and name.strip() and len(name) <= 120
        }

    def _write_model_display_names(self, names: dict[str, str]) -> None:
        document = self._read_model_display_names_document()
        document["folders"][str(self.models_directory.resolve())] = names
        path = self.model_display_names_path
        if path.exists() and (path.is_symlink() or not path.is_file()):
            raise LlamaRuntimeError("The model display-name settings file is not a regular file.")
        temporary = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            if os.name != "nt":
                temporary.chmod(0o600)
            os.replace(temporary, path)
        except OSError as error:
            raise LlamaRuntimeError(f"Could not save the model display name: {error}") from error
        finally:
            temporary.unlink(missing_ok=True)

    def rename_model(self, model_id: str, display_name: str) -> dict[str, Any]:
        """Set or clear a friendly label while retaining the original GGUF path and ID."""
        if not isinstance(display_name, str):
            raise LlamaRuntimeError("Enter a valid model display name.")
        name = display_name.strip()
        if len(name) > 120 or any(ord(character) < 32 or ord(character) == 127 for character in name):
            raise LlamaRuntimeError("Model display names must be 120 characters or fewer and contain no control characters.")
        with self._lock:
            self.resolve_model(model_id)
            names = self._model_display_names_for_folder()
            if name:
                names[model_id] = name
            else:
                names.pop(model_id, None)
            self._write_model_display_names(names)
            default_name = self._friendly_model_name(Path(model_id).name)
            return {"id": model_id, "name": name or default_name, "path": model_id, "is_renamed": bool(name)}

    def _read_hidden_models_document(self) -> dict[str, Any]:
        """Read the per-folder list of GGUF files hidden from the Workspace library."""
        path = self.hidden_models_path
        try:
            info = path.lstat()
        except FileNotFoundError:
            return {"version": 1, "folders": {}}
        except OSError as error:
            raise LlamaRuntimeError(f"Could not read hidden models: {error}") from error
        if path.is_symlink() or not path.is_file() or info.st_size > 128 * 1024:
            raise LlamaRuntimeError("The hidden-model settings file is invalid.")
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise LlamaRuntimeError("The hidden-model settings file is unreadable.") from error
        if (
            not isinstance(document, dict)
            or document.get("version") != 1
            or not isinstance(document.get("folders"), dict)
        ):
            raise LlamaRuntimeError("The hidden-model settings file has an unsupported format.")
        return document

    def _hidden_models_for_folder(self) -> set[str]:
        document = self._read_hidden_models_document()
        raw = document["folders"].get(str(self.models_directory.resolve()), [])
        if not isinstance(raw, list):
            return set()
        return {
            item for item in raw
            if isinstance(item, str)
            and item
            and "\\" not in item
            and not item.startswith("/")
            and all(part not in {"", ".", ".."} for part in item.split("/"))
        }

    def _write_hidden_models(self, hidden: set[str]) -> None:
        document = self._read_hidden_models_document()
        document["folders"][str(self.models_directory.resolve())] = sorted(hidden)
        path = self.hidden_models_path
        if path.exists() and (path.is_symlink() or not path.is_file()):
            raise LlamaRuntimeError("The hidden-model settings file is not a regular file.")
        temporary = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
        try:
            temporary.write_text(
                json.dumps(document, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            if os.name != "nt":
                temporary.chmod(0o600)
            os.replace(temporary, path)
        except OSError as error:
            raise LlamaRuntimeError(f"Could not save hidden models: {error}") from error
        finally:
            temporary.unlink(missing_ok=True)

    def hide_model(self, model_id: str) -> None:
        """Remove a model from the Workspace library without touching its GGUF file."""
        with self._lock:
            if self._is_process_running() and self._model_id == model_id:
                raise LlamaRuntimeError("Unload this model before removing it from Workspace.")
            self.resolve_model(model_id)
            hidden = self._hidden_models_for_folder()
            hidden.add(model_id)
            self._write_hidden_models(hidden)

    def restore_model(self, model_id: str) -> None:
        """Restore a previously hidden GGUF file to the Workspace library."""
        with self._lock:
            self.resolve_model(model_id)
            hidden = self._hidden_models_for_folder()
            if model_id in hidden:
                hidden.remove(model_id)
                self._write_hidden_models(hidden)

    def list_hidden_models(self) -> list[dict[str, Any]]:
        """Return hidden model files that still exist in the selected storage folder."""
        with self._lock:
            hidden = self._hidden_models_for_folder()
            display_names = self._model_display_names_for_folder()
            models = []
            for model_id in sorted(hidden, key=str.casefold):
                try:
                    path = self.resolve_model(model_id)
                    entry = self._model_entry(path, loaded=False, model_id=model_id)
                    if model_id in display_names:
                        entry["name"] = display_names[model_id]
                        entry["is_renamed"] = True
                    entry["is_hidden"] = True
                    models.append(entry)
                except LlamaRuntimeError:
                    continue
            return models

    def delete_model_file(self, model_id: str) -> None:
        """Permanently delete a validated GGUF file after an explicit user choice."""
        with self._lock:
            if self._is_process_running() and self._model_id == model_id:
                raise LlamaRuntimeError("Unload this model before deleting its file.")
            path = self.resolve_model(model_id)
            try:
                path.unlink()
            except OSError as error:
                raise LlamaRuntimeError(f"Could not delete the model file: {error}") from error
            hidden = self._hidden_models_for_folder()
            if model_id in hidden:
                hidden.remove(model_id)
                self._write_hidden_models(hidden)
            names = self._model_display_names_for_folder()
            if model_id in names:
                names.pop(model_id, None)
                self._write_model_display_names(names)

    def remove_model(self, model_id: str) -> None:
        """Backward-compatible safe removal: hide from Workspace, never delete the GGUF."""
        self.hide_model(model_id)

    def list_models(self) -> list[dict[str, Any]]:
        """Discover every safe, loadable GGUF file without hiding similar copies."""
        models: list[dict[str, Any]] = []
        display_names = self._model_display_names_for_folder()
        hidden_models = self._hidden_models_for_folder()
        root = self.models_directory.resolve()
        active = self._model_id if self._is_process_running() else None
        try:
            for path in sorted(root.rglob("*.gguf"), key=lambda item: item.as_posix().casefold()):
                try:
                    if path.is_symlink() or not path.is_file():
                        continue
                    # mmproj files are companion vision projectors, not standalone language models.
                    if path.stem.casefold().startswith("mmproj"):
                        continue
                    relative = path.relative_to(root)
                    cursor = root
                    unsafe_parent = False
                    for part in relative.parts[:-1]:
                        cursor = cursor / part
                        if cursor.is_symlink():
                            unsafe_parent = True
                            break
                    if unsafe_parent:
                        continue
                    resolved = path.resolve(strict=True)
                    if not resolved.is_relative_to(root):
                        continue

                    # The relative path is the stable identity. Never collapse files based
                    # on approximate names or sizes: separate copies can be different models.
                    model_id = relative.as_posix()
                    if model_id in hidden_models:
                        continue
                    entry = self._model_entry(
                        resolved,
                        loaded=(model_id == active),
                        model_id=model_id,
                    )
                    if model_id in display_names:
                        entry["name"] = display_names[model_id]
                        entry["is_renamed"] = True
                    models.append(entry)
                except (OSError, ValueError):
                    continue
        except OSError:
            return []
        return sorted(
            models,
            key=lambda item: (
                str(item.get("name", "")).casefold(),
                str(item.get("id", "")).casefold(),
            ),
        )

    @staticmethod
    def _model_entry(
        path: Path,
        *,
        loaded: bool = False,
        model_id: str | None = None,
    ) -> dict[str, Any]:
        stable_id = model_id or path.name
        display_name = LlamaCppRuntimeManager._friendly_model_name(path.name)
        match = re.search(r"(Q[0-9]+(?:_[A-Z0-9]+)+)", path.stem, re.IGNORECASE)
        quantization = match.group(1).upper() if match else None
        return {
            "id": stable_id,
            "key": stable_id,
            "name": display_name,
            "path": stable_id,
            "is_renamed": False,
            "publisher": "Local model",
            "type": "llm",
            "size_bytes": path.stat().st_size,
            "quantization": quantization,
            "is_loaded": loaded,
            "loaded_instances": (
                [{"id": stable_id, "config": {}}] if loaded else []
            ),
            "capabilities": {},
            "capabilities_reported": False,
            "reasoning": {},
        }

    def resolve_model(self, model_id: str) -> Path:
        if (
            not isinstance(model_id, str)
            or not model_id
            or "\\" in model_id
            or model_id.startswith("/")
            or any(part in {"", ".", ".."} for part in model_id.split("/"))
        ):
            raise LlamaRuntimeError("The selected model ID is invalid.")
        if not model_id.casefold().endswith(".gguf"):
            raise LlamaRuntimeError("The selected model is not a GGUF file.")
        root = self.models_directory.resolve(strict=True)
        candidate = root.joinpath(*model_id.split("/"))
        cursor = root
        for part in model_id.split("/"):
            cursor = cursor / part
            if cursor.is_symlink():
                raise LlamaRuntimeError("The selected model is not present in Workspace storage.")
        try:
            path = candidate.resolve(strict=True)
        except OSError as error:
            raise LlamaRuntimeError("The selected model is not present in Workspace storage.") from error
        if not path.is_relative_to(root) or not path.is_file() or path.is_symlink():
            raise LlamaRuntimeError("The selected model is not present in Workspace storage.")
        return path

    def reveal_model_in_file_manager(self, model_id: str) -> dict[str, Any]:
        """Reveal a validated model file in the host file manager."""
        path = self.resolve_model(model_id)
        try:
            if os.name == "nt":
                subprocess.Popen(["explorer.exe", f"/select,{path}"], close_fds=True)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-R", str(path)], close_fds=True)
            else:
                subprocess.Popen(["xdg-open", str(path.parent)], close_fds=True)
        except OSError as error:
            raise LlamaRuntimeError(f"Could not open the model in the file manager: {error}") from error
        return {"path": str(path)}

    @staticmethod
    def _free_loopback_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            return int(listener.getsockname()[1])

    @staticmethod
    def _startup_timeout_for_size(model_size_bytes: int, base_timeout: float) -> float:
        """Give large GGUFs a realistic warm-up window without an arbitrary short cutoff."""
        size_gib = max(0.0, float(model_size_bytes)) / (1024 ** 3)
        size_based_timeout = 180.0 + (size_gib * 90.0)
        return max(float(base_timeout), min(1_200.0, size_based_timeout))

    @staticmethod
    def _default_cpu_threads() -> int:
        """Prefer physical cores; using every SMT thread can slow loading on memory-bound PCs."""
        try:
            physical_cores = psutil.cpu_count(logical=False)
        except (AttributeError, OSError, RuntimeError):
            physical_cores = None
        if isinstance(physical_cores, int) and physical_cores > 0:
            return physical_cores
        return max(1, (os.cpu_count() or 2) - 1)

    @staticmethod
    def _available_memory_bytes() -> int | None:
        try:
            return int(psutil.virtual_memory().available)
        except (AttributeError, OSError, RuntimeError, ValueError):
            return None

    @staticmethod
    def build_launch_arguments(
        binary: str | Path,
        model_path: str | Path,
        port: int,
        *,
        context_length: int,
        threads: int,
        reasoning_budget: int = -1,
        concurrent_predictions: int = 1,
        batch_size: int = 512,
        ubatch_size: int = 128,
    ) -> list[str]:
        arguments = [
            str(binary),
            "--model", str(model_path),
            "--host", "127.0.0.1",
            "--port", str(port),
            "--ctx-size", str(context_length),
            "--threads", str(threads),
            "--n-gpu-layers", "0",
            "--alias", Path(model_path).name,
            "--parallel", str(concurrent_predictions),
            "--batch-size", str(batch_size),
            "--ubatch-size", str(ubatch_size),
            # Quantized KV cache halves cache memory versus the llama.cpp f16 default.
            "--cache-type-k", "q8_0",
            "--cache-type-v", "q8_0",
            "--jinja",
        ]
        if reasoning_budget >= 0:
            arguments.extend(["--reasoning-budget", str(reasoning_budget)])
        return arguments

    def _set_load_progress(self, **changes: Any) -> None:
        with self._load_progress_lock:
            if changes.get("active") is True and not self._load_progress_state.get("_started_at"):
                self._load_progress_state["_started_at"] = time.monotonic()
            self._load_progress_state.update(changes)
            if changes.get("active") is False:
                self._load_progress_state.pop("_started_at", None)

    def load_progress(self) -> dict[str, Any]:
        with self._load_progress_lock:
            result = dict(self._load_progress_state)
        started_at = result.pop("_started_at", None)
        if result.get("active") and isinstance(started_at, (int, float)):
            result["elapsed_seconds"] = round(max(0.0, time.monotonic() - started_at), 1)
        else:
            result.setdefault("elapsed_seconds", 0.0)
        return result

    def start_model(
        self,
        model_id: str,
        *,
        context_length: int = 8_192,
        threads: int | None = None,
        reasoning_budget: int = -1,
        concurrent_predictions: int = 1,
        batch_size: int = 512,
        ubatch_size: int = 128,
    ) -> dict[str, Any]:
        with self._lock:
            if context_length < 256 or context_length > 1_048_576:
                raise LlamaRuntimeError("Context length must be between 256 and 1,048,576 tokens.")
            selected_threads = max(1, min(256, int(threads if threads is not None else self._default_cpu_threads())))
            if reasoning_budget < -1 or reasoning_budget > 32768:
                raise LlamaRuntimeError("Reasoning token budget must be -1 or between 0 and 32,768.")
            if concurrent_predictions < 1 or concurrent_predictions > 16:
                raise LlamaRuntimeError("Concurrent predictions must be between 1 and 16.")
            if batch_size < 32 or batch_size > 8192:
                raise LlamaRuntimeError("Batch size must be between 32 and 8,192.")
            if ubatch_size < 32 or ubatch_size > batch_size:
                raise LlamaRuntimeError("Micro-batch size must be between 32 and the batch size.")
            if self.binary_path is None:
                raise LlamaRuntimeError("The llama.cpp runtime is not installed. Set it up before loading a model.")
            model_path = self.resolve_model(model_id)
            if self._is_process_running():
                if self._model_id == model_id:
                    return {
                        "model_id": model_id,
                        "load_time_seconds": 0.0,
                        "load_config": dict(self._load_config),
                        "already_loaded": True,
                    }
                raise LlamaRuntimeError("Unload the currently loaded model before loading another model.")
            port = self._free_loopback_port()
            binary = self.binary_path
            arguments = self.build_launch_arguments(
                binary,
                model_path,
                port,
                context_length=context_length,
                threads=selected_threads,
                reasoning_budget=reasoning_budget,
                concurrent_predictions=concurrent_predictions,
                batch_size=batch_size,
                ubatch_size=ubatch_size,
            )
            safe_log_name = hashlib.sha256(model_id.encode("utf-8")).hexdigest()[:16]
            # Keep attempts separate so an old timeout cannot masquerade as the current log.
            log_path = self.logs_directory / (
                f"llama-server-{safe_log_name}-{time.time_ns()}.log"
            )
            model_size_bytes = model_path.stat().st_size
            model_size_gib = model_size_bytes / (1024 ** 3)
            effective_startup_timeout = self._startup_timeout_for_size(
                model_size_bytes, self.startup_timeout
            )
            startup_cancel_event = threading.Event()
            self._startup_cancel_event = startup_cancel_event
            self._set_load_progress(
                active=True,
                stage="starting_engine",
                message="Starting llama.cpp CPU engine and loading model…",
                model_id=model_id,
            )
            try:
                self._log_handle = log_path.open("w", encoding="utf-8", errors="replace")
                self._log_handle.write(
                    f"Workspace load attempt: model={model_id}; "
                    f"file_size={model_size_gib:.2f} GiB; "
                    f"startup_timeout={effective_startup_timeout:.0f}s; "
                    f"ctx={context_length}; threads={selected_threads}; backend=cpu; "
                    f"batch={batch_size}; ubatch={ubatch_size}; "
                    "KV cache=Q8_0/Q8_0\n"
                )
                self._log_handle.flush()
                creationflags = 0
                if os.name == "nt":
                    creationflags = (
                        getattr(subprocess, "CREATE_NO_WINDOW", 0)
                        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    )
                self._process = self.process_factory(
                    arguments,
                    cwd=str(binary.parent),
                    stdin=subprocess.DEVNULL,
                    stdout=self._log_handle,
                    stderr=subprocess.STDOUT,
                    shell=False,
                    creationflags=creationflags,
                    start_new_session=(os.name != "nt"),
                )
                self._process_is_psutil = False
                self._model_id = model_id
                self._model_path = model_path
                self._base_url = f"http://127.0.0.1:{port}"
                self._load_config = {
                    "context_length": context_length,
                    "threads": selected_threads,
                    "reasoning_budget": reasoning_budget,
                    "concurrent_predictions": concurrent_predictions,
                    "batch_size": batch_size,
                    "ubatch_size": ubatch_size,
                    "backend": "cpu",
                }
                self._load_started_at = time.monotonic()
                self._last_error = None
                self._write_process_record()
                deadline = time.monotonic() + effective_startup_timeout
                memory_pressure_since: float | None = None
                available_memory_bytes: int | None = None
                memory_pressure_threshold = 384 * 1024 * 1024
                memory_pressure_grace = 20.0
                while time.monotonic() < deadline:
                    if startup_cancel_event.is_set():
                        raise LlamaRuntimeError("Model loading was cancelled.")
                    if not self._is_process_running():
                        raise LlamaRuntimeError(
                            "llama-server exited while loading the model. Recent log output: "
                            + self._read_log_tail(log_path)
                        )
                    available_memory_bytes = self._available_memory_bytes()
                    now = time.monotonic()
                    if (
                        available_memory_bytes is not None
                        and available_memory_bytes < memory_pressure_threshold
                    ):
                        if memory_pressure_since is None:
                            memory_pressure_since = now
                        elif now - memory_pressure_since >= memory_pressure_grace:
                            raise LlamaRuntimeError(
                                "Model loading was stopped to protect the system: available system "
                                f"RAM stayed below {memory_pressure_threshold // (1024 * 1024)} MiB "
                                f"for {memory_pressure_grace:.0f} seconds. This GGUF is "
                                f"{model_size_gib:.2f} GiB. Close memory-heavy apps or retry with "
                                "a smaller context (2,048), batch (128), and micro-batch (32), "
                                "or use a smaller model quantization."
                            )
                    else:
                        memory_pressure_since = None

                    if self._probe_health():
                        if startup_cancel_event.is_set():
                            raise LlamaRuntimeError("Model loading was cancelled.")
                        elapsed = time.monotonic() - (self._load_started_at or time.monotonic())
                        self._last_model_load_time_ms = round(elapsed * 1000, 1)
                        self._set_load_progress(active=False, stage="ready", message="llama.cpp model is ready.", load_time_seconds=round(elapsed, 3))
                        return {
                            "model_id": model_id,
                            "load_time_seconds": round(elapsed, 3),
                            "load_config": dict(self._load_config),
                            "already_loaded": False,
                        }
                    self.sleep(0.5)
                available_gib = (
                    available_memory_bytes / (1024 ** 3)
                    if available_memory_bytes is not None else None
                )
                memory_detail = (
                    f" Available system RAM at timeout: {available_gib:.2f} GiB."
                    if available_gib is not None else ""
                )
                raise LlamaRuntimeError(
                    f"llama-server did not become ready after "
                    f"{effective_startup_timeout / 60:.1f} minutes. "
                    f"The model file is {model_size_gib:.2f} GiB.{memory_detail} "
                    "If system RAM is limited, try context 2,048, batch 128, "
                    "and micro-batch 32. "
                    "Recent log output: " + self._read_log_tail(log_path)
                )
            except Exception as error:
                self._last_error = str(error)
                elapsed = (
                    time.monotonic() - self._load_started_at
                    if self._load_started_at is not None else 0.0
                )
                self._set_load_progress(
                    active=False,
                    stage="failed",
                    message=str(error),
                    load_time_seconds=round(max(0.0, elapsed), 3),
                )
                self._stop_owned_process()
                if isinstance(error, LlamaRuntimeError):
                    raise
                raise LlamaRuntimeError(f"Could not start llama-server: {error}") from error
            finally:
                if self._startup_cancel_event is startup_cancel_event:
                    self._startup_cancel_event = None

    def _probe_health(self) -> bool:
        """Use llama-server readiness; its API alias is a filename, not the storage ID."""
        if not self._base_url:
            return False
        try:
            response = httpx.get(
                f"{self._base_url}/health", timeout=self.http_timeout, trust_env=False
            )
            if response.status_code != 200:
                return False
            models_response = httpx.get(
                f"{self._base_url}/v1/models",
                timeout=self.http_timeout,
                trust_env=False,
            )
            if models_response.status_code != 200:
                return False
            payload = models_response.json()
            available = payload.get("data") if isinstance(payload, dict) else None
            expected_alias = Path(self._model_id or "").name
            return (
                isinstance(available, list)
                and any(
                    isinstance(item, dict) and item.get("id") == expected_alias
                    for item in available
                )
            )
        except (httpx.HTTPError, ValueError, TypeError):
            return False

    def _process_pid(self) -> int | None:
        return getattr(self._process, "pid", None) if self._process is not None else None

    def _is_process_running(self) -> bool:
        process = self._process
        if process is None:
            return False
        try:
            if self._process_is_psutil:
                return bool(process.is_running() and process.status() != psutil.STATUS_ZOMBIE)
            return process.poll() is None
        except (psutil.Error, OSError):
            return False

    def _write_process_record(self) -> None:
        pid = self._process_pid()
        if pid is None or self._model_path is None or self._base_url is None or self.binary_path is None:
            raise LlamaRuntimeError("The managed runtime process state could not be recorded.")
        try:
            created = psutil.Process(pid).create_time()
            port = int(self._base_url.rsplit(":", 1)[1])
            record = {
                "pid": pid,
                "create_time": created,
                "binary": str(self.binary_path),
                "model_id": self._model_id,
                "model_path": str(self._model_path),
                "port": port,
                "load_config": self._load_config,
            }
            temporary = self.process_state_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(record, indent=2), encoding="utf-8")
            os.replace(temporary, self.process_state_path)
        except (OSError, psutil.Error, ValueError) as error:
            raise LlamaRuntimeError(f"Could not record ownership of llama-server: {error}") from error

    def _recover_owned_process(self) -> None:
        try:
            record = json.loads(self.process_state_path.read_text(encoding="utf-8"))
            pid = int(record["pid"])
            process = psutil.Process(pid)
            if abs(process.create_time() - float(record["create_time"])) > 0.05:
                raise LlamaRuntimeError("The recorded process ID has been reused.")
            expected_binary = str(Path(record["binary"]).resolve())
            if os.path.normcase(str(Path(process.exe()).resolve())) != os.path.normcase(expected_binary):
                raise LlamaRuntimeError("The recorded process is not the Workspace llama-server binary.")
            command_line = process.cmdline()
            expected_values = [
                str(Path(record["model_path"]).resolve()),
                str(int(record["port"])),
            ]
            if any(value not in command_line for value in expected_values):
                raise LlamaRuntimeError("The recorded llama-server command no longer matches Workspace state.")
            model_path = self.resolve_model(str(record["model_id"]))
            if str(model_path) != str(Path(record["model_path"]).resolve()):
                raise LlamaRuntimeError("The recorded model path no longer matches Workspace storage.")
            self._process = process
            self._process_is_psutil = True
            self._model_id = str(record["model_id"])
            self._model_path = model_path
            self._base_url = f"http://127.0.0.1:{int(record['port'])}"
            self._load_config = record.get("load_config") if isinstance(record.get("load_config"), dict) else {}
            self._load_started_at = None
        except FileNotFoundError:
            return
        except (KeyError, TypeError, ValueError, OSError, psutil.Error, LlamaRuntimeError, json.JSONDecodeError):
            self.process_state_path.unlink(missing_ok=True)

    @staticmethod
    def _read_log_tail(path: Path, maximum_lines: int = 30) -> str:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return "No runtime log is available."
        return "\n".join(lines[-maximum_lines:])[-8_000:] or "The runtime did not write diagnostic output."

    def _stop_owned_process(self) -> None:
        process = self._process
        if process is None:
            return
        pid = getattr(process, "pid", None)
        try:
            if self._process_is_psutil:
                target = process
                descendants = target.children(recursive=True)
                for child in descendants:
                    try:
                        child.terminate()
                    except psutil.Error:
                        pass
                try:
                    target.terminate()
                except psutil.Error:
                    pass
                _, alive = psutil.wait_procs([*descendants, target], timeout=6.0)
                for child in alive:
                    try:
                        child.kill()
                    except psutil.Error:
                        pass
                if alive:
                    psutil.wait_procs(alive, timeout=4.0)
            elif process.poll() is None:
                try:
                    if os.name == "nt":
                        process.terminate()
                    else:
                        process.terminate()
                    process.wait(timeout=6.0)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=4.0)
        finally:
            if self._log_handle is not None:
                try:
                    self._log_handle.close()
                except OSError:
                    pass
                self._log_handle = None
            self._process = None
            self._process_is_psutil = False
            self._model_id = None
            self._model_path = None
            self._base_url = None
            self._load_config = {}
            self._load_started_at = None
            self.process_state_path.unlink(missing_ok=True)

    def cancel_startup(self) -> dict[str, Any]:
        """Request cancellation without waiting for the startup lock held by start_model."""
        event = self._startup_cancel_event
        if event is None:
            return {"cancelling": False, "message": "No model load is currently starting."}
        event.set()
        return {"cancelling": True, "message": "Stopping the model load."}

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._stop_owned_process()
            return self.status()

    def shutdown(self) -> None:
        with self._lock:
            self._stop_owned_process()

    def status(self) -> dict[str, Any]:
        with self._lock:
            installed = self.binary_path is not None
            running = self._is_process_running()
            ready = running and self._probe_health()
            if not running and self._process is not None:
                self._last_error = "llama-server exited unexpectedly. Check the runtime log."
                self._process = None
                self._process_is_psutil = False
                self._model_id = None
                self._model_path = None
                self._base_url = None
                self._process_state_cleanup()
            manifest = self.runtime_manifest or {}
            managed_binary = self.managed_binary_path
            bundled_binary = self.bundled_binary_path
            return {
                "provider": "llama.cpp",
                "runtime_version": (
                    RUNTIME_RELEASE if bundled_binary
                    else manifest.get("release") if managed_binary
                    else None
                ),
                "runtime_source": (
                    "bundled" if bundled_binary
                    else "workspace" if managed_binary
                    else "existing" if installed else None
                ),
                "installed": installed,
                "running": running,
                "ready": ready,
                "managed_by_workspace": running,
                "can_start": installed and not running,
                "can_stop": running,
                "active_model": self._model_id if running else None,
                "base_url": self._base_url if running else None,
                "pid": self._process_pid() if running else None,
                "load_config": dict(self._load_config) if running else {},
                "model_load_time_ms": self._last_model_load_time_ms,
                "models_directory": str(self.models_directory),
                "models_directory_free_bytes": (
                    shutil.disk_usage(self.models_directory).free
                    if self.models_directory.exists() else None
                ),
                "message": self._last_error,
            }

    def _process_state_cleanup(self) -> None:
        self.process_state_path.unlink(missing_ok=True)

    @property
    def base_url(self) -> str | None:
        return self._base_url if self._is_process_running() else None
