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

    PROVIDERS = {"llama_cpp", "native_inference", "external_runtime"}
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
        self.external_config_path = self.data_directory / "runtime" / "external-runtime.json"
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
        elif (
            self._provider == "external_runtime"
            and (
                self.external_config_path.is_symlink()
                or not self.external_config_path.is_file()
            )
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
            if provider == "external_runtime" and (
                self.external_config_path.is_symlink() or not self.external_config_path.is_file()
            ):
                raise NativeInferenceRuntimeError("Connect and verify a local custom inference server before selecting it.")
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
        if not isinstance(files, dict):
            return None
        extension = ".exe" if os.name == "nt" else ""
        required = {f"inference_daemon{extension}", f"inference_server{extension}"}
        if set(files) != required:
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
        for filename in required:
            entry = files.get(filename)
            binary = binary_root / filename
            try:
                resolved_binary = binary.resolve(strict=True)
                expected_size = entry.get("size") if isinstance(entry, dict) else None
                expected_hash = entry.get("sha256") if isinstance(entry, dict) else None
                if (
                    not isinstance(entry, dict)
                    or isinstance(expected_size, bool)
                    or not isinstance(expected_size, int)
                    or not isinstance(expected_hash, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", expected_hash)
                    or binary.is_symlink()
                    or not binary.is_file()
                    or not resolved_binary.is_relative_to(resolved_binary_root)
                    or binary.stat().st_size != expected_size
                    or binary.stat().st_size <= 0
                    or binary.stat().st_size > self.MAX_BINARY_BYTES
                    or _sha256(binary) != expected_hash
                    or not _is_executable_for_host(binary)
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
        """Copy a locally extracted package after validating its platform and hashes."""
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
        extension = ".exe" if os.name == "nt" else ""
        required = {f"inference_daemon{extension}", f"inference_server{extension}"}
        if not isinstance(files, dict) or set(files) != required:
            raise NativeInferenceRuntimeError("The runtime package manifest does not list the expected executable files.")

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
                for filename in sorted(required):
                    entry = files.get(filename)
                    candidate = binary_root / filename
                    resolved_candidate = candidate.resolve(strict=True)
                    expected_size = entry.get("size") if isinstance(entry, dict) else None
                    expected_hash = entry.get("sha256") if isinstance(entry, dict) else None
                    if (
                        candidate.is_symlink()
                        or not isinstance(expected_size, int)
                        or isinstance(expected_size, bool)
                        or not isinstance(expected_hash, str)
                        or not re.fullmatch(r"[0-9a-f]{64}", expected_hash)
                        or not resolved_candidate.is_relative_to(resolved_binary_root)
                        or not candidate.is_file()
                        or candidate.stat().st_size <= 0
                        or candidate.stat().st_size > self.MAX_BINARY_BYTES
                        or candidate.stat().st_size != expected_size
                        or _sha256(candidate) != expected_hash
                        or not _is_executable_for_host(candidate)
                    ):
                        raise NativeInferenceRuntimeError(f"Runtime package file failed verification: {filename}")
                    target = target_binary_root / filename
                    shutil.copy2(candidate, target)
                    if os.name != "nt":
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
            if not (
                has_argument("--daemon", str(daemon_binary), path_value=True)
                and has_argument("--model", str(model_path), path_value=True)
                and has_argument("--model-id", model_id)
                and has_argument("--host", "127.0.0.1")
                and has_argument("--port", str(port))
            ):
                raise NativeInferenceRuntimeError("The recorded server command no longer matches Workspace state.")
            if self.model_store.resolve_model(model_id) != model_path:
                raise NativeInferenceRuntimeError("The recorded model ID no longer resolves to the recorded model file.")
            self._process = process
            self._process_is_psutil = True
            self._model_id = model_id
            self._model_path = model_path
            self._base_url = f"http://127.0.0.1:{port}"
            self._load_config = record.get("load_config") if isinstance(record.get("load_config"), dict) else {}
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
                self._load_config = {
                    "context_length": context_length,
                    "backend": "native-cpu",
                    "reasoning_budget": None,
                }
                self._load_started_at = time.monotonic()
                self._last_error = None
                self._write_process_record()
                deadline = time.monotonic() + self.startup_timeout
                while time.monotonic() < deadline:
                    if not self._is_process_running():
                        raise NativeInferenceRuntimeError(
                            "The native inference server exited while loading the model. Recent log output: "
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
                    "The native inference server did not become ready before the startup timeout. Recent log output: "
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
            installed = self._manifest() is not None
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
            manifest = self._manifest() or {}
            return {
                "provider": "Custom Inference Engine",
                "runtime_version": manifest.get("version"),
                "backend": manifest.get("backend", "cpu"),
                "gpu_supported": manifest.get("backend") not in {None, "cpu"},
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
