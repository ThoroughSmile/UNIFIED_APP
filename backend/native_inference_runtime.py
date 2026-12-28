"""Workspace-managed lifecycle for the experimental native Qwen inference runtime.

Packages are imported from a locally selected, hash-manifested distribution.
The engine remains opt-in; llama.cpp continues to be the default provider.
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
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import psutil


MAX_NATIVE_CONTEXT_TOKENS = 32_768

NATIVE_Q4_SOURCE_REVISION = "940cb16c11ac15ccf7eda855ae82a24d7cdacf67"
NATIVE_Q4_LLAMA_CPP_REVISION = "d0a75b311e636c2aee571ba7ef0b555a60370523"
NATIVE_Q4_MODEL_REPOSITORY = "danmoreng/Qwen3.5-0.8B-H128-Q4-G32-DOT4"
NATIVE_Q4_MODEL_REVISION = "cf942cf357deac8ae012b5936edf9c25e007c0ee"
NATIVE_Q4_MODEL_SHA256 = "6553a4855f7344070e2a835cd30ff04212304e081c89658fe71b78e77164955a"
NATIVE_Q4_FILES = (
    "model.q35h",
    "config.json",
    "tokenizer.json",
    "tokenizer_config.json",
    "vocab.json",
    "merges.txt",
    "chat_template.jinja",
    "LICENSE",
    "NOTICE",
    "README.md",
    "quantization.json",
)
NATIVE_Q4_MAX_FILE_BYTES = 2 * 1024**3
NATIVE_Q4_MAX_TOTAL_BYTES = 4 * 1024**3
NATIVE_Q4_PACKAGE_LICENSE = "licenses/qwen35-cpu-MIT.txt"
NATIVE_Q4_MANIFEST_FIELDS = {
    "name": "qwen35-native-q4",
    "built": True,
    "source_revision": NATIVE_Q4_SOURCE_REVISION,
    "model_repository": NATIVE_Q4_MODEL_REPOSITORY,
    "model_revision": NATIVE_Q4_MODEL_REVISION,
    "model_sha256": NATIVE_Q4_MODEL_SHA256,
    "activation": "explicit --native-q4-model-dir and --native-q4-weights",
}


def _native_q4_manifest_state(manifest: dict[str, Any]) -> tuple[bool, bool]:
    """Return (usable, declared) for the one pinned optional Q4 engine."""
    engines = manifest.get("optional_cpu_engines", [])
    if not isinstance(engines, list):
        return False, engines is not None
    entries = [
        item for item in engines
        if isinstance(item, dict) and item.get("name") == NATIVE_Q4_MANIFEST_FIELDS["name"]
    ]
    if not entries:
        return False, False
    if len(entries) != 1:
        return False, True
    entry = entries[0]
    descriptor_matches = all(
        entry.get(key) == value for key, value in NATIVE_Q4_MANIFEST_FIELDS.items()
    )
    cpu_reference_matches = (
        manifest.get("cpu_engine") == "llama.cpp"
        and manifest.get("cpu_engine_revision") == NATIVE_Q4_LLAMA_CPP_REVISION
    )
    return descriptor_matches and cpu_reference_matches, True


def _expected_package_files(manifest: dict[str, Any]) -> tuple[set[str] | None, bool]:
    native_q4, declared = _native_q4_manifest_state(manifest)
    if declared and not native_q4:
        return None, False
    extension = ".exe" if os.name == "nt" else ""
    expected = {f"inference_daemon{extension}", f"inference_server{extension}"}
    if native_q4:
        expected.add(NATIVE_Q4_PACKAGE_LICENSE)
    return expected, native_q4


class NativeInferenceRuntimeError(RuntimeError):
    """A native inference package or managed process operation failed."""


def _platform_id() -> str:
    system = platform.system().casefold()
    machine = platform.machine().casefold().replace("-", "_")
    if machine in {"amd64", "x86_64", "x64"}:
        return f"{system}-x64"
    return f"{system}-{machine}"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_executable_for_host(path: Path) -> bool:
    try:
        with path.open("rb") as source:
            header = source.read(4)
    except OSError:
        return False
    if os.name == "nt":
        return header[:2] == b"MZ"
    return header == bytes((0x7F, 0x45, 0x4C, 0x46))


class NativeInferenceRuntimeManager:
    """Install, select, start, and stop a verified native inference package."""

    PROVIDERS = {"llama_cpp", "native_inference"}
    MAX_MANIFEST_BYTES = 64 * 1024
    MAX_BINARY_BYTES = 512 * 1024 * 1024

    def __init__(
        self,
        data_directory: str | Path,
        model_store: Any,
        *,
        process_factory: Any = subprocess.Popen,
        http_timeout: float = 1.5,
        startup_timeout: float = 300.0,
        sleep: Any = time.sleep,
    ):
        self.data_directory = Path(data_directory).expanduser().resolve()
        self.runtime_directory = self.data_directory / "runtime" / "native-inference"
        self.versions_directory = self.runtime_directory / "versions"
        self.current_config_path = self.runtime_directory / "current.json"
        self.provider_config_path = self.data_directory / "runtime-provider.json"
        self.process_state_path = self.runtime_directory / "managed-process.json"
        self.logs_directory = self.data_directory / "logs"
        self.model_store = model_store
        self.process_factory = process_factory
        self.http_timeout = max(0.1, float(http_timeout))
        self.startup_timeout = max(5.0, float(startup_timeout))
        self.sleep = sleep
        self._lock = threading.RLock()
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

        for directory in (self.runtime_directory, self.versions_directory, self.logs_directory):
            directory.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                directory.chmod(0o700)
        self._provider = self._read_provider()
        self._recover_owned_process()
        # Never strand the user on an optional engine whose package is missing or invalid.
        # Keep an actually running managed process untouched; otherwise restore llama.cpp.
        if (
            self._provider == "native_inference"
            and not self._is_process_running()
            and not self.installed
        ):
            self.select_provider("llama_cpp")

    def _read_provider(self) -> str:
        try:
            info = self.provider_config_path.lstat()
            if self.provider_config_path.is_symlink() or not self.provider_config_path.is_file() or info.st_size > 4096:
                return "llama_cpp"
            value = json.loads(self.provider_config_path.read_text(encoding="utf-8"))
            provider = value.get("provider") if isinstance(value, dict) else None
            return provider if provider in self.PROVIDERS else "llama_cpp"
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return "llama_cpp"

    @property
    def selected_provider(self) -> str:
        return self._provider

    def select_provider(self, provider: str) -> dict[str, Any]:
        if provider not in self.PROVIDERS:
            raise NativeInferenceRuntimeError("Choose a supported inference runtime.")
        with self._lock:
            if self._is_process_running():
                raise NativeInferenceRuntimeError("Unload the active model before changing inference runtimes.")
            if provider == "native_inference" and not self.installed:
                raise NativeInferenceRuntimeError("Import the native inference package before selecting it.")
            temporary = self.provider_config_path.with_name(self.provider_config_path.name + f".{uuid.uuid4().hex}.tmp")
            try:
                temporary.write_text(json.dumps({"provider": provider}, indent=2) + "\n", encoding="utf-8")
                if os.name != "nt":
                    temporary.chmod(0o600)
                os.replace(temporary, self.provider_config_path)
            except OSError as error:
                temporary.unlink(missing_ok=True)
                raise NativeInferenceRuntimeError(f"Could not save the inference runtime selection: {error}") from error
            self._provider = provider
            return {"provider": self._provider, "runtime": self.status()}

    def _current_directory(self) -> Path | None:
        try:
            info = self.current_config_path.lstat()
            if self.current_config_path.is_symlink() or not self.current_config_path.is_file() or info.st_size > 4096:
                return None
            value = json.loads(self.current_config_path.read_text(encoding="utf-8"))
            version = value.get("version") if isinstance(value, dict) else None
            if not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", version):
                return None
            root = (self.versions_directory / version).resolve()
            if not root.is_relative_to(self.versions_directory.resolve()) or not root.is_dir():
                return None
            return root
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None

    def _manifest(self) -> dict[str, Any] | None:
        root = self._current_directory()
        if root is None:
            return None
        path = root / "runtime-manifest.json"
        try:
            info = path.lstat()
            if path.is_symlink() or not path.is_file() or info.st_size > self.MAX_MANIFEST_BYTES:
                return None
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None
        if not isinstance(document, dict):
            return None
        if document.get("format_version") != 1 or document.get("engine") != "custom-inference-engine":
            return None
        if document.get("platform") != _platform_id() or document.get("backend") != "cpu":
            return None
        if document.get("model") != "qwen3.5-0.8b" or document.get("max_context") != MAX_NATIVE_CONTEXT_TOKENS:
            return None
        files = document.get("files")
        expected, _ = _expected_package_files(document)
        if not isinstance(files, dict) or expected is None or set(files) != expected:
            return None
        binary_root = root / "bin"
        try:
            if binary_root.is_symlink() or not binary_root.is_dir():
                return None
            resolved_binary_root = binary_root.resolve(strict=True)
            if not resolved_binary_root.is_relative_to(root.resolve(strict=True)):
                return None
        except OSError:
            return None

        executable_names = {
            "inference_daemon" + (".exe" if os.name == "nt" else ""),
            "inference_server" + (".exe" if os.name == "nt" else ""),
        }
        for filename, entry in files.items():
            candidate = binary_root.joinpath(*filename.split("/"))
            try:
                resolved_candidate = candidate.resolve(strict=True)
                expected_size = entry.get("size") if isinstance(entry, dict) else None
                expected_hash = entry.get("sha256") if isinstance(entry, dict) else None
                maximum_size = self.MAX_BINARY_BYTES if filename in executable_names else 4 * 1024 * 1024
                if (
                    not isinstance(entry, dict)
                    or isinstance(expected_size, bool)
                    or not isinstance(expected_size, int)
                    or not isinstance(expected_hash, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", expected_hash)
                    or candidate.is_symlink()
                    or not candidate.is_file()
                    or not resolved_candidate.is_relative_to(resolved_binary_root)
                    or candidate.stat().st_size != expected_size
                    or candidate.stat().st_size <= 0
                    or candidate.stat().st_size > maximum_size
                    or _sha256(candidate) != expected_hash
                    or (filename in executable_names and not _is_executable_for_host(candidate))
                ):
                    return None
            except OSError:
                return None
        return document

    @property
    def installed(self) -> bool:
        with self._lock:
            return self._manifest() is not None

    def install_package(self, source_directory: str | Path) -> dict[str, Any]:
        """Copy a locally extracted package after validating every declared file hash."""
        source = Path(source_directory).expanduser()
        if not source.is_absolute():
            raise NativeInferenceRuntimeError("Select an extracted runtime package folder.")
        try:
            source_root = source.resolve(strict=True)
            if not source_root.is_dir() or source.is_symlink():
                raise NativeInferenceRuntimeError("The selected runtime package must be a regular folder.")
            manifest_path = source_root / "runtime-manifest.json"
            info = manifest_path.lstat()
            if manifest_path.is_symlink() or not manifest_path.is_file() or info.st_size > self.MAX_MANIFEST_BYTES:
                raise NativeInferenceRuntimeError("The selected folder does not contain a valid runtime manifest.")
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except NativeInferenceRuntimeError:
            raise
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
            raise NativeInferenceRuntimeError(f"Could not read the runtime package manifest: {error}") from error

        if not isinstance(manifest, dict) or manifest.get("format_version") != 1:
            raise NativeInferenceRuntimeError("The runtime package manifest format is not supported.")
        if manifest.get("engine") != "custom-inference-engine":
            raise NativeInferenceRuntimeError("The selected folder is not a Custom Inference Engine package.")
        if manifest.get("platform") != _platform_id():
            raise NativeInferenceRuntimeError(f"This runtime package is for {manifest.get('platform')}, not {_platform_id()}.")
        version = manifest.get("version")
        if not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", version):
            raise NativeInferenceRuntimeError("The runtime package version is invalid.")
        if manifest.get("backend") != "cpu" or manifest.get("model") != "qwen3.5-0.8b" or manifest.get("max_context") != MAX_NATIVE_CONTEXT_TOKENS:
            raise NativeInferenceRuntimeError("The runtime package is not compatible with the supported first-release profile.")
        files = manifest.get("files")
        expected, _ = _expected_package_files(manifest)
        if not isinstance(files, dict) or expected is None or set(files) != expected:
            raise NativeInferenceRuntimeError(
                "The package manifest does not describe the supported executables and optional native-Q4 license."
            )

        with self._lock:
            if self._is_process_running():
                raise NativeInferenceRuntimeError("Unload the active model before updating the native inference package.")

            self.runtime_directory.mkdir(parents=True, exist_ok=True)
            staging = Path(tempfile.mkdtemp(prefix=".install-", dir=self.runtime_directory))
            try:
                binary_root = source_root / "bin"
                if binary_root.is_symlink() or not binary_root.is_dir():
                    raise NativeInferenceRuntimeError("The runtime package bin folder is invalid.")
                resolved_binary_root = binary_root.resolve(strict=True)
                if not resolved_binary_root.is_relative_to(source_root):
                    raise NativeInferenceRuntimeError("The runtime package bin folder escapes its package directory.")
                target_binary_root = staging / "bin"
                target_binary_root.mkdir()
                executable_names = {
                    "inference_daemon" + (".exe" if os.name == "nt" else ""),
                    "inference_server" + (".exe" if os.name == "nt" else ""),
                }
                for filename in sorted(expected):
                    entry = files.get(filename)
                    candidate = binary_root.joinpath(*filename.split("/"))
                    resolved_candidate = candidate.resolve(strict=True)
                    expected_size = entry.get("size") if isinstance(entry, dict) else None
                    expected_hash = entry.get("sha256") if isinstance(entry, dict) else None
                    maximum_size = self.MAX_BINARY_BYTES if filename in executable_names else 4 * 1024 * 1024
                    if (
                        candidate.is_symlink()
                        or not isinstance(expected_size, int)
                        or isinstance(expected_size, bool)
                        or not isinstance(expected_hash, str)
                        or not re.fullmatch(r"[0-9a-f]{64}", expected_hash)
                        or not resolved_candidate.is_relative_to(resolved_binary_root)
                        or not candidate.is_file()
                        or candidate.stat().st_size <= 0
                        or candidate.stat().st_size > maximum_size
                        or candidate.stat().st_size != expected_size
                        or _sha256(candidate) != expected_hash
                        or (filename in executable_names and not _is_executable_for_host(candidate))
                    ):
                        raise NativeInferenceRuntimeError(f"Runtime package file failed verification: {filename}")
                    target = target_binary_root.joinpath(*filename.split("/"))
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(candidate, target)
                    if filename in executable_names and os.name != "nt":
                        target.chmod(target.stat().st_mode | 0o111)
                shutil.copy2(manifest_path, staging / "runtime-manifest.json")
                final_directory = self.versions_directory / version
                if final_directory.exists():
                    raise NativeInferenceRuntimeError(f"Runtime version {version} is already installed.")
                os.replace(staging, final_directory)
                pointer = self.current_config_path.with_name(self.current_config_path.name + f".{uuid.uuid4().hex}.tmp")
                pointer.write_text(json.dumps({"version": version}, indent=2) + "\n", encoding="utf-8")
                if os.name != "nt":
                    pointer.chmod(0o600)
                os.replace(pointer, self.current_config_path)
            except NativeInferenceRuntimeError:
                raise
            except OSError as error:
                raise NativeInferenceRuntimeError(f"Could not install the native inference package: {error}") from error
            finally:
                shutil.rmtree(staging, ignore_errors=True)
            return self.status()

    def _native_q4_cache_path(self) -> Path:
        return self.runtime_directory / "model-assets" / f"qwen35-native-q4-{NATIVE_Q4_MODEL_REVISION}"

    @staticmethod
    def _read_native_q4_checksums(path: Path) -> dict[str, str]:
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 64 * 1024:
                raise NativeInferenceRuntimeError("The native Q4 checksum manifest is missing or invalid.")
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError) as error:
            raise NativeInferenceRuntimeError(f"Could not read native Q4 checksums: {error}") from error
        checksums: dict[str, str] = {}
        for line in lines:
            match = re.fullmatch(r"([0-9a-f]{64})  ([A-Za-z0-9_.-]+)", line)
            if not match or match.group(2) in checksums:
                raise NativeInferenceRuntimeError("The native Q4 checksum manifest has an invalid entry.")
            checksums[match.group(2)] = match.group(1)
        if set(checksums) != set(NATIVE_Q4_FILES):
            raise NativeInferenceRuntimeError("The native Q4 checksum manifest does not match the pinned file set.")
        if checksums.get("model.q35h") != NATIVE_Q4_MODEL_SHA256:
            raise NativeInferenceRuntimeError("The pinned native Q4 weight checksum does not match the approved revision.")
        return checksums

    def _validate_native_q4_directory(self, directory: Path) -> bool:
        try:
            if directory.is_symlink() or not directory.is_dir():
                return False
            checksums = self._read_native_q4_checksums(directory / "SHA256SUMS")
            total = 0
            for filename, expected_hash in checksums.items():
                path = directory / filename
                if path.is_symlink() or not path.is_file():
                    return False
                size = path.stat().st_size
                if size <= 0 or size > NATIVE_Q4_MAX_FILE_BYTES:
                    return False
                total += size
                if total > NATIVE_Q4_MAX_TOTAL_BYTES or _sha256(path) != expected_hash:
                    return False
            return True
        except (OSError, NativeInferenceRuntimeError):
            return False

    def _ensure_native_q4_model(self) -> Path:
        """Download and SHA-256 verify the pinned Q4 checkpoint on first use."""
        destination = self._native_q4_cache_path()
        asset_root = destination.parent
        if asset_root.is_symlink():
            raise NativeInferenceRuntimeError("The native Q4 model cache folder must not be a symbolic link.")
        asset_root.mkdir(parents=True, exist_ok=True)
        if destination.exists() or destination.is_symlink():
            if self._validate_native_q4_directory(destination):
                return destination
            raise NativeInferenceRuntimeError(
                "The cached native Q4 weights failed verification. Remove the incomplete cache folder "
                f"and retry: {destination}"
            )

        staging = Path(tempfile.mkdtemp(prefix=".native-q4-download-", dir=asset_root))
        base_url = (
            f"https://huggingface.co/{NATIVE_Q4_MODEL_REPOSITORY}/resolve/"
            f"{NATIVE_Q4_MODEL_REVISION}"
        )
        try:
            timeout = httpx.Timeout(120.0, connect=30.0)
            with httpx.Client(follow_redirects=True, timeout=timeout, trust_env=True) as client:
                checksums_response = client.get(f"{base_url}/SHA256SUMS")
                checksums_response.raise_for_status()
                if len(checksums_response.content) > 64 * 1024:
                    raise NativeInferenceRuntimeError("The native Q4 checksum manifest is unexpectedly large.")
                checksums_path = staging / "SHA256SUMS"
                checksums_path.write_bytes(checksums_response.content)
                checksums = self._read_native_q4_checksums(checksums_path)

                total_downloaded = 0
                for filename in NATIVE_Q4_FILES:
                    partial = staging / f"{filename}.part"
                    digest = hashlib.sha256()
                    file_size = 0
                    with client.stream("GET", f"{base_url}/{filename}") as response:
                        response.raise_for_status()
                        content_length = response.headers.get("content-length")
                        if content_length and int(content_length) > NATIVE_Q4_MAX_FILE_BYTES:
                            raise NativeInferenceRuntimeError(
                                f"The pinned native Q4 file is larger than the supported download limit: {filename}"
                            )
                        with partial.open("xb") as output:
                            for chunk in response.iter_bytes(chunk_size=1024 * 1024):
                                if not chunk:
                                    continue
                                file_size += len(chunk)
                                total_downloaded += len(chunk)
                                if file_size > NATIVE_Q4_MAX_FILE_BYTES or total_downloaded > NATIVE_Q4_MAX_TOTAL_BYTES:
                                    raise NativeInferenceRuntimeError("The native Q4 checkpoint exceeds the download size limit.")
                                digest.update(chunk)
                                output.write(chunk)
                    if file_size <= 0 or digest.hexdigest() != checksums[filename]:
                        raise NativeInferenceRuntimeError(f"SHA-256 verification failed for native Q4 file {filename}.")
                    partial.replace(staging / filename)

            if not self._validate_native_q4_directory(staging):
                raise NativeInferenceRuntimeError("The downloaded native Q4 checkpoint failed final verification.")
            if os.name != "nt":
                staging.chmod(0o700)
            os.replace(staging, destination)
            return destination
        except NativeInferenceRuntimeError:
            raise
        except (httpx.HTTPError, OSError, ValueError) as error:
            raise NativeInferenceRuntimeError(
                "Could not download the pinned native Q4 CPU weights. Check the network connection and retry. "
                f"Details: {error}"
            ) from error
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _binaries(self) -> tuple[Path, Path]:
        root = self._current_directory()
        if root is None or self._manifest() is None:
            raise NativeInferenceRuntimeError("Import a valid native inference package before loading a model.")
        extension = ".exe" if os.name == "nt" else ""
        return root / "bin" / f"inference_server{extension}", root / "bin" / f"inference_daemon{extension}"

    @staticmethod
    def _free_loopback_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            return int(listener.getsockname()[1])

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

    def _probe_health(self) -> bool:
        if not self._base_url or not self._model_id:
            return False
        try:
            health = httpx.get(
                f"{self._base_url}/health", timeout=self.http_timeout, trust_env=False
            )
            inventory = httpx.get(
                f"{self._base_url}/v1/models", timeout=self.http_timeout, trust_env=False
            )
            if health.status_code != 200 or inventory.status_code != 200:
                return False
            health_data = health.json()
            expected_mode = self._load_config.get("runtime_mode")
            if expected_mode and health_data.get("runtime_mode") != expected_mode:
                return False
            data = inventory.json().get("data", [])
            return any(isinstance(item, dict) and item.get("id") == self._model_id for item in data)
        except (httpx.HTTPError, ValueError, TypeError):
            return False

    def _write_process_record(self) -> None:
        pid = self._process_pid()
        if pid is None or self._model_path is None or self._base_url is None:
            raise NativeInferenceRuntimeError("The native inference process state could not be recorded.")
        try:
            created = psutil.Process(pid).create_time()
            port = int(self._base_url.rsplit(":", 1)[1])
            record = {
                "pid": pid,
                "create_time": created,
                "server": str(self._binaries()[0].resolve()),
                "model_id": self._model_id,
                "model_path": str(self._model_path.resolve()),
                "port": port,
                "load_config": self._load_config,
            }
            temporary = self.process_state_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(record, indent=2), encoding="utf-8")
            if os.name != "nt":
                temporary.chmod(0o600)
            os.replace(temporary, self.process_state_path)
        except (OSError, psutil.Error, ValueError) as error:
            raise NativeInferenceRuntimeError(f"Could not record native inference process ownership: {error}") from error

    def _recover_owned_process(self) -> None:
        try:
            if self.process_state_path.is_symlink() or not self.process_state_path.is_file():
                return
            if self.process_state_path.stat().st_size > 16 * 1024:
                self.process_state_path.unlink(missing_ok=True)
                return
            record = json.loads(self.process_state_path.read_text(encoding="utf-8"))
            pid = int(record["pid"])
            process = psutil.Process(pid)
            if abs(process.create_time() - float(record["create_time"])) > 0.05:
                raise NativeInferenceRuntimeError("The recorded native runtime PID has been reused.")
            expected_server = str(Path(record["server"]).resolve())
            if os.path.normcase(str(Path(process.exe()).resolve())) != os.path.normcase(expected_server):
                raise NativeInferenceRuntimeError("The recorded process is not the installed inference server.")
            command_line = process.cmdline()

            def has_argument(name: str, expected: str, *, path_value: bool = False) -> bool:
                try:
                    index = command_line.index(name)
                    actual = command_line[index + 1]
                except (ValueError, IndexError):
                    return False
                if path_value:
                    return os.path.normcase(str(Path(actual).resolve())) == os.path.normcase(str(Path(expected).resolve()))
                return actual == expected

            model_id = str(record["model_id"])
            model_path = Path(record["model_path"]).resolve(strict=True)
            model_root = self.model_store.models_directory.resolve(strict=True)
            if not model_path.is_file() or not model_path.is_relative_to(model_root):
                raise NativeInferenceRuntimeError("The recorded inference model is no longer in model storage.")
            port = int(record["port"])
            if not (1 <= port <= 65535):
                raise NativeInferenceRuntimeError("The recorded inference port is invalid.")
            _, daemon_binary = self._binaries()
            load_config = record.get("load_config") if isinstance(record.get("load_config"), dict) else {}
            command_matches = (
                has_argument("--daemon", str(daemon_binary), path_value=True)
                and has_argument("--model", str(model_path), path_value=True)
                and has_argument("--model-id", model_id)
                and has_argument("--host", "127.0.0.1")
                and has_argument("--port", str(port))
            )
            if load_config.get("active_cpu_engine") == "qwen35-native-q4":
                q4_directory = self._native_q4_cache_path()
                command_matches = command_matches and (
                    has_argument("--native-q4-model-dir", str(q4_directory), path_value=True)
                    and has_argument("--native-q4-weights", str(q4_directory / "model.q35h"), path_value=True)
                )
            else:
                command_matches = command_matches and "--native-q4-model-dir" not in command_line
            if not command_matches:
                raise NativeInferenceRuntimeError("The recorded server command no longer matches Workspace state.")
            if self.model_store.resolve_model(model_id) != model_path:
                raise NativeInferenceRuntimeError("The recorded model ID no longer resolves to the recorded model file.")
            self._process = process
            self._process_is_psutil = True
            self._model_id = model_id
            self._model_path = model_path
            self._base_url = f"http://127.0.0.1:{port}"
            self._load_config = load_config
            self._load_started_at = None
        except FileNotFoundError:
            return
        except (KeyError, TypeError, ValueError, OSError, psutil.Error, NativeInferenceRuntimeError, json.JSONDecodeError):
            self.process_state_path.unlink(missing_ok=True)

    @staticmethod
    def _read_log_tail(path: Path, maximum_lines: int = 30) -> str:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return "No native inference runtime log is available."
        return "\n".join(lines[-maximum_lines:])[-8_000:] or "The native inference server did not write diagnostic output."

    def start_model(self, model_id: str, *, context_length: int = 4096, reasoning_budget: int = -1) -> dict[str, Any]:
        with self._lock:
            if context_length < 256 or context_length > MAX_NATIVE_CONTEXT_TOKENS:
                raise NativeInferenceRuntimeError(f"The native inference runtime supports context lengths from 256 to {MAX_NATIVE_CONTEXT_TOKENS:,} tokens.")
            if reasoning_budget not in {-1, 0}:
                raise NativeInferenceRuntimeError("Reasoning-token budgets are not supported by this first native runtime.")
            server_binary, daemon_binary = self._binaries()
            manifest = self._manifest() or {}
            native_q4_available, _ = _native_q4_manifest_state(manifest)
            try:
                model_path = self.model_store.resolve_model(model_id)
            except Exception as error:
                raise NativeInferenceRuntimeError(str(error)) from error
            if self._is_process_running():
                if self._model_id == model_id:
                    return {
                        "model_id": model_id,
                        "load_time_seconds": 0.0,
                        "load_config": dict(self._load_config),
                        "already_loaded": True,
                    }
                raise NativeInferenceRuntimeError("Unload the currently loaded model before loading another model.")

            native_q4_directory = self._ensure_native_q4_model() if native_q4_available else None
            port = self._free_loopback_port()
            arguments = [
                str(server_binary),
                "--daemon", str(daemon_binary),
                "--model", str(model_path),
                "--model-id", model_id,
                "--host", "127.0.0.1",
                "--port", str(port),
                "--max-context", str(context_length),
            ]
            if native_q4_directory is not None:
                arguments.extend([
                    "--native-q4-model-dir", str(native_q4_directory),
                    "--native-q4-weights", str(native_q4_directory / "model.q35h"),
                    "--threads", "4",
                ])
            runtime_mode = "new1-native-q4-cpu" if native_q4_directory is not None else "new1-llama.cpp-cpu"
            self._load_config = {
                "context_length": context_length,
                "backend": "native-cpu",
                "active_cpu_engine": "qwen35-native-q4" if native_q4_directory is not None else "llama.cpp",
                "runtime_mode": runtime_mode,
                "native_q4_model_dir": str(native_q4_directory) if native_q4_directory is not None else None,
                "reasoning_budget": None,
            }
            safe_log_name = hashlib.sha256(model_id.encode("utf-8")).hexdigest()[:16]
            log_path = self.logs_directory / f"native-inference-{safe_log_name}.log"
            try:
                self._log_handle = log_path.open("a", encoding="utf-8", errors="replace")
                creationflags = 0
                if os.name == "nt":
                    creationflags = (
                        getattr(subprocess, "CREATE_NO_WINDOW", 0)
                        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    )
                self._process = self.process_factory(
                    arguments,
                    cwd=str(server_binary.parent),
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
                self._load_started_at = time.monotonic()
                self._last_error = None
                self._write_process_record()
                deadline = time.monotonic() + self.startup_timeout
                while time.monotonic() < deadline:
                    if not self._is_process_running():
                        raise NativeInferenceRuntimeError(
                            "The selected CPU engine exited while loading the model. Recent log output: "
                            + self._read_log_tail(log_path)
                        )
                    if self._probe_health():
                        elapsed = time.monotonic() - (self._load_started_at or time.monotonic())
                        self._last_model_load_time_ms = round(elapsed * 1000, 1)
                        return {
                            "model_id": model_id,
                            "load_time_seconds": round(elapsed, 3),
                            "load_config": dict(self._load_config),
                            "already_loaded": False,
                        }
                    self.sleep(0.5)
                raise NativeInferenceRuntimeError(
                    "The selected CPU engine did not become ready before the startup timeout. Recent log output: "
                    + self._read_log_tail(log_path)
                )
            except Exception as error:
                self._last_error = str(error)
                self.stop()
                if isinstance(error, NativeInferenceRuntimeError):
                    raise
                raise NativeInferenceRuntimeError(f"Could not start the native inference server: {error}") from error

    def _stop_owned_process(self) -> None:
        process = self._process
        if process is None:
            return
        pid = self._process_pid()
        try:
            if pid is not None:
                target = psutil.Process(pid)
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
            elif not self._process_is_psutil and process.poll() is None:
                process.terminate()
                process.wait(timeout=5.0)
        except (psutil.Error, OSError, subprocess.TimeoutExpired):
            try:
                if not self._process_is_psutil and process.poll() is None:
                    process.kill()
                    process.wait(timeout=5.0)
            except (OSError, subprocess.TimeoutExpired):
                pass
        finally:
            self._process = None
            self._process_is_psutil = False
            self._model_id = None
            self._model_path = None
            self._base_url = None
            self._load_config = {}
            self._load_started_at = None
            self.process_state_path.unlink(missing_ok=True)
            if self._log_handle is not None:
                try:
                    self._log_handle.close()
                except OSError:
                    pass
                self._log_handle = None

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._stop_owned_process()
            return self.status()

    def shutdown(self) -> None:
        with self._lock:
            self._stop_owned_process()

    def status(self) -> dict[str, Any]:
        with self._lock:
            manifest = self._manifest() or {}
            installed = bool(manifest)
            native_q4_available, _ = _native_q4_manifest_state(manifest)
            q4_directory = self._native_q4_cache_path()
            native_q4_model_ready = (
                native_q4_available
                and q4_directory.is_dir()
                and not q4_directory.is_symlink()
                and (q4_directory / "model.q35h").is_file()
                and not (q4_directory / "model.q35h").is_symlink()
            )
            running = self._is_process_running()
            ready = running and self._probe_health()
            if not running and self._process is not None:
                self._last_error = "The native inference server exited unexpectedly. Check the runtime log."
                self._process = None
                self._process_is_psutil = False
                self._model_id = None
                self._model_path = None
                self._base_url = None
                self._load_config = {}
                self._process_state_cleanup()
                if self._log_handle is not None:
                    try:
                        self._log_handle.close()
                    except OSError:
                        pass
                    self._log_handle = None
            root = self._current_directory()
            return {
                "provider": "Custom Inference Engine",
                "runtime_version": manifest.get("version"),
                "backend": manifest.get("backend", "cpu"),
                "gpu_supported": manifest.get("backend") not in {None, "cpu"},
                "native_q4_available": native_q4_available,
                "native_q4_model_ready": native_q4_model_ready,
                "active_cpu_engine": self._load_config.get("active_cpu_engine") if running else None,
                "runtime_mode": self._load_config.get("runtime_mode") if running else None,
                "runtime_source": "workspace" if installed else None,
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
                "models_directory": str(self.model_store.models_directory),
                "models_directory_free_bytes": (
                    shutil.disk_usage(self.model_store.models_directory).free
                    if self.model_store.models_directory.exists() else None
                ),
                "max_context_length": MAX_NATIVE_CONTEXT_TOKENS,
                "message": self._last_error,
                "install_directory": str(root) if root is not None else None,
            }

    def _process_state_cleanup(self) -> None:
        self.process_state_path.unlink(missing_ok=True)

    @property
    def base_url(self) -> str | None:
        return self._base_url if self._is_process_running() else None
