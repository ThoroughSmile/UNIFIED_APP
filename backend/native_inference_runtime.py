"""Workspace-managed generic runtime package lifecycle.

The desktop UI selects a package ZIP. This module validates, installs and
launches the package locally. Engine-specific filenames, arguments, assets,
and protocol details live in the package manifest rather than the frontend.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

import httpx
import psutil


MAX_NATIVE_CONTEXT_TOKENS = 1_048_576
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_PACKAGE_FILES = 4096
MAX_GGUF_METADATA_ENTRIES = 100_000
MAX_GGUF_STRING_BYTES = 16 * 1024 * 1024
MAX_GGUF_ARRAY_ELEMENTS = 2_000_000
MAX_ASSET_FILE_BYTES = 1024 * 1024 * 1024
MAX_ASSET_TOTAL_BYTES = 4 * 1024 * 1024 * 1024
ASSET_CACHE_MARKER = ".workspace-asset-cache.json"
ASSET_CACHE_MARKER_MAX_BYTES = 1024 * 1024
PACKAGE_FREE_SPACE_RESERVE_BYTES = 256 * 1024 * 1024
SUPPORTED_PROTOCOLS = {"workspace_runtime_v1", "openai_compatible"}


class NativeInferenceRuntimeError(RuntimeError):
    """A custom inference package or managed process operation failed."""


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


def _asset_stat_record(path: Path) -> dict[str, int]:
    info = path.stat()
    return {
        "size": int(info.st_size),
        "mtime_ns": int(getattr(info, "st_mtime_ns", int(info.st_mtime * 1_000_000_000))),
        "inode": int(getattr(info, "st_ino", 0)),
    }


def _write_asset_cache_marker(
    folder: Path,
    *,
    asset_id: str,
    revision: str,
    checksum_sha256: str,
    checksums: dict[str, str],
) -> None:
    """Persist hashes already verified at download/rehash time with file identity stamps."""
    records: dict[str, dict[str, int | str]] = {}
    for filename, digest in checksums.items():
        path = folder / filename
        if path.is_symlink() or not path.is_file():
            raise OSError(f"Verified asset file is missing or unsafe: {filename}")
        records[filename] = {"sha256": digest, **_asset_stat_record(path)}
    marker = folder / ASSET_CACHE_MARKER
    if marker.is_symlink():
        raise OSError("The asset integrity marker cannot be a symbolic link.")
    temporary = folder / f"{ASSET_CACHE_MARKER}.{uuid.uuid4().hex}.tmp"
    try:
        temporary.write_text(
            json.dumps({
                "format_version": 1,
                "asset_id": asset_id,
                "revision": revision,
                "checksum_sha256": checksum_sha256,
                "files": records,
            }, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
        if os.name != "nt":
            temporary.chmod(0o600)
        os.replace(temporary, marker)
    finally:
        temporary.unlink(missing_ok=True)


def _validate_asset_cache_directory(
    folder: Path,
    *,
    asset_id: str,
    revision: str,
    checksum_name: str,
    expected_files: set[str],
    required_hashes: dict[str, str],
    max_file_bytes: int,
    max_total_bytes: int,
) -> bool:
    """Validate a pinned snapshot; reuse SHA-256 only while every file identity stamp matches."""
    try:
        if folder.is_symlink() or not folder.is_dir():
            return False
        checksum_path = folder / checksum_name
        if checksum_path.is_symlink() or not checksum_path.is_file():
            return False
        if checksum_path.stat().st_size > 64 * 1024:
            return False
        checksum_bytes = checksum_path.read_bytes()
        checksum_sha256 = hashlib.sha256(checksum_bytes).hexdigest()
        checksums: dict[str, str] = {}
        for line in checksum_bytes.decode("utf-8").splitlines():
            match = re.fullmatch(r"([0-9a-f]{64})  ([A-Za-z0-9_.-]+)", line)
            if not match or match.group(2) in checksums:
                return False
            checksums[match.group(2)] = match.group(1)
        if set(checksums) != expected_files:
            return False
        if any(checksums.get(name) != digest for name, digest in required_hashes.items()):
            return False

        stat_records: dict[str, dict[str, int]] = {}
        total = 0
        for filename in sorted(expected_files):
            file_path = folder / filename
            if file_path.is_symlink() or not file_path.is_file():
                return False
            record = _asset_stat_record(file_path)
            size = record["size"]
            total += size
            if size <= 0 or size > max_file_bytes or total > max_total_bytes:
                return False
            stat_records[filename] = record

        marker_path = folder / ASSET_CACHE_MARKER
        if not marker_path.is_symlink() and marker_path.is_file() and marker_path.stat().st_size <= ASSET_CACHE_MARKER_MAX_BYTES:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
            if isinstance(marker, dict):
                marker_files = marker.get("files")
                if (
                    marker.get("format_version") == 1
                    and marker.get("asset_id") == asset_id
                    and marker.get("revision") == revision
                    and marker.get("checksum_sha256") == checksum_sha256
                    and isinstance(marker_files, dict)
                    and set(marker_files) == expected_files
                ):
                    unchanged = True
                    for filename, stat_record in stat_records.items():
                        cached = marker_files.get(filename)
                        if (
                            not isinstance(cached, dict)
                            or cached.get("sha256") != checksums[filename]
                            or any(cached.get(key) != value for key, value in stat_record.items())
                        ):
                            unchanged = False
                            break
                    if unchanged:
                        return True

        # No valid stamp, or a file changed. Re-hash the complete snapshot before
        # re-establishing the fast cache record.
        for filename, digest in checksums.items():
            if _sha256(folder / filename) != digest:
                return False
        _write_asset_cache_marker(
            folder,
            asset_id=asset_id,
            revision=revision,
            checksum_sha256=checksum_sha256,
            checksums=checksums,
        )
        return True
    except (OSError, UnicodeError, ValueError, TypeError, json.JSONDecodeError):
        return False


def _package_extraction_budget(free_bytes: int) -> int:
    """Allow packages up to available disk space, retaining a small free-space reserve."""
    reserve = min(PACKAGE_FREE_SPACE_RESERVE_BYTES, max(0, free_bytes // 20))
    return max(0, free_bytes - reserve)



_GGUF_SCALAR_FORMATS = {
    0: "<B",   # UINT8
    1: "<b",   # INT8
    2: "<H",   # UINT16
    3: "<h",   # INT16
    4: "<I",   # UINT32
    5: "<i",   # INT32
    6: "<f",   # FLOAT32
    7: "<?",   # BOOL
    10: "<Q",  # UINT64
    11: "<q",  # INT64
    12: "<d",  # FLOAT64
}


def _gguf_read_exact(source: Any, size: int, file_size: int) -> bytes:
    if size < 0 or source.tell() + size > file_size:
        raise NativeInferenceRuntimeError("The GGUF metadata is truncated or has an invalid length.")
    value = source.read(size)
    if len(value) != size:
        raise NativeInferenceRuntimeError("The GGUF metadata ended unexpectedly.")
    return value


def _gguf_read_string(source: Any, file_size: int, *, decode: bool = True) -> str | None:
    length = struct.unpack("<Q", _gguf_read_exact(source, 8, file_size))[0]
    if length > MAX_GGUF_STRING_BYTES:
        raise NativeInferenceRuntimeError("The GGUF metadata contains an oversized string.")
    value = _gguf_read_exact(source, length, file_size)
    if not decode:
        return None
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError as error:
        raise NativeInferenceRuntimeError("The GGUF metadata contains a string that is not valid UTF-8.") from error


def _gguf_skip_value(
    source: Any, value_type: int, file_size: int, *, capture_array: bool = False
) -> Any:
    if value_type == 8:  # STRING
        return _gguf_read_string(source, file_size)
    scalar_format = _GGUF_SCALAR_FORMATS.get(value_type)
    if scalar_format is not None:
        size = struct.calcsize(scalar_format)
        payload = _gguf_read_exact(source, size, file_size)
        return struct.unpack(scalar_format, payload)[0]

    if value_type != 9:  # ARRAY
        raise NativeInferenceRuntimeError(f"The GGUF metadata uses unsupported value type {value_type}.")
    element_type = struct.unpack("<I", _gguf_read_exact(source, 4, file_size))[0]
    count = struct.unpack("<Q", _gguf_read_exact(source, 8, file_size))[0]
    if element_type == 9 or count > MAX_GGUF_ARRAY_ELEMENTS:
        raise NativeInferenceRuntimeError("The GGUF metadata contains an unsupported or oversized array.")
    if element_type == 8:  # STRING arrays have individually-sized entries.
        for _ in range(count):
            _gguf_read_string(source, file_size, decode=False)
        return count if capture_array else None
    element_format = _GGUF_SCALAR_FORMATS.get(element_type)
    if element_format is None:
        raise NativeInferenceRuntimeError(
            f"The GGUF metadata array uses unsupported element type {element_type}."
        )
    element_size = struct.calcsize(element_format)
    byte_count = count * element_size
    if source.tell() + byte_count > file_size:
        raise NativeInferenceRuntimeError("The GGUF metadata array extends beyond the model file.")
    if not capture_array:
        source.seek(byte_count, os.SEEK_CUR)
        return None
    payload = _gguf_read_exact(source, byte_count, file_size)
    return [
        struct.unpack_from(element_format, payload, offset)[0]
        for offset in range(0, byte_count, element_size)
    ]


def _read_gguf_metadata(path: Path, wanted_keys: set[str]) -> dict[str, Any]:
    """Read bounded GGUF v2/v3 metadata without loading tensor payloads."""
    try:
        file_size = path.stat().st_size
        if file_size < 24:
            raise NativeInferenceRuntimeError("The selected GGUF file is too small to contain a valid header.")
        with path.open("rb") as source:
            if _gguf_read_exact(source, 4, file_size) != b"GGUF":
                raise NativeInferenceRuntimeError("The selected model does not have a GGUF signature.")
            version, tensor_count, metadata_count = struct.unpack(
                "<IQQ", _gguf_read_exact(source, 20, file_size)
            )
            if version not in {2, 3}:
                raise NativeInferenceRuntimeError(
                    f"The selected GGUF uses unsupported format version {version}; expected version 2 or 3."
                )
            if tensor_count > 10_000_000 or metadata_count > MAX_GGUF_METADATA_ENTRIES:
                raise NativeInferenceRuntimeError("The GGUF header declares unreasonable tensor or metadata counts.")

            values: dict[str, Any] = {}
            for _ in range(metadata_count):
                key = _gguf_read_string(source, file_size)
                if not isinstance(key, str) or not key:
                    raise NativeInferenceRuntimeError("The GGUF metadata contains an empty key.")
                value_type = struct.unpack("<I", _gguf_read_exact(source, 4, file_size))[0]
                value = _gguf_skip_value(source, value_type, file_size, capture_array=key in wanted_keys)
                if key in wanted_keys:
                    if key in values:
                        raise NativeInferenceRuntimeError(f"The GGUF metadata contains duplicate key '{key}'.")
                    values[key] = value
            return values
    except NativeInferenceRuntimeError:
        raise
    except (OSError, struct.error) as error:
        raise NativeInferenceRuntimeError(f"Could not inspect the selected GGUF model metadata: {error}") from error


def _validate_gguf_model_profile(model_path: Path, profile: dict[str, Any]) -> None:
    """Return only when the full native Q4 loader contract matches the GGUF metadata."""
    architecture = profile["architecture"]
    prefix = architecture + "."
    suffixes = {
        "embedding_length", "block_count", "nextn_predict_layers", "feed_forward_length",
        "context_length", "attention.head_count", "attention.head_count_kv",
        "attention.key_length", "attention.value_length", "rope.dimension_count",
        "rope.dimension_sections", "rope.freq_base", "attention.layer_norm_rms_epsilon",
        "ssm.conv_kernel", "ssm.inner_size", "ssm.state_size", "ssm.time_step_rank",
        "ssm.group_count", "attention.recurrent_layers", "full_attention_interval",
    }
    wanted = {"general.architecture", "tokenizer.ggml.tokens"} | {
        prefix + suffix for suffix in suffixes
    }
    metadata = _read_gguf_metadata(model_path, wanted)
    actual_architecture = metadata.get("general.architecture")
    if actual_architecture != architecture:
        raise NativeInferenceRuntimeError(
            f"This native engine profile requires GGUF architecture '{architecture}'; "
            f"the selected model declares '{actual_architecture if actual_architecture is not None else 'no architecture'}'."
        )

    def unsigned(suffix: str, default: int | None = None) -> int:
        key = prefix + suffix
        value = metadata.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise NativeInferenceRuntimeError(f"The GGUF metadata field '{key}' is missing or is not an unsigned integer.")
        return value

    def equal(suffix: str, expected: int) -> None:
        actual = unsigned(suffix)
        if actual != expected:
            raise NativeInferenceRuntimeError(
                f"Native Q4 profile mismatch for {suffix}: expected {expected}, got {actual}."
            )

    tokenizer_count = metadata.get("tokenizer.ggml.tokens")
    if isinstance(tokenizer_count, bool) or not isinstance(tokenizer_count, int):
        raise NativeInferenceRuntimeError("The GGUF is missing a string-array tokenizer vocabulary.")
    if tokenizer_count != 248320:
        raise NativeInferenceRuntimeError(
            f"Native Q4 profile mismatch for tokenizer vocabulary size: expected 248320, got {tokenizer_count}."
        )

    equal("context_length", 262144)
    equal("embedding_length", profile["embedding_length"])
    equal("feed_forward_length", profile["feed_forward_length"])
    total_blocks = unsigned("block_count")
    optional_layers = unsigned("nextn_predict_layers", 0)
    if total_blocks <= 0 or optional_layers >= total_blocks:
        raise NativeInferenceRuntimeError("The GGUF declares an invalid decoder or NextN/MTP layer count.")
    trunk_blocks = total_blocks - optional_layers
    if (
        optional_layers > profile["max_optional_nextn_layers"]
        or trunk_blocks != profile["decoder_blocks"]
    ):
        raise NativeInferenceRuntimeError(
            f"Native Q4 profile requires {profile['decoder_blocks']} decoder blocks and at most "
            f"{profile['max_optional_nextn_layers']} optional NextN/MTP layer(s); the GGUF declares "
            f"{total_blocks} total block(s) and {optional_layers} optional layer(s)."
        )

    for suffix, expected in (
        ("attention.head_count", 8), ("attention.head_count_kv", 2),
        ("attention.key_length", 256), ("attention.value_length", 256),
        ("rope.dimension_count", 64), ("ssm.conv_kernel", 4),
        ("ssm.inner_size", 2048), ("ssm.state_size", 128),
        ("ssm.time_step_rank", 16), ("ssm.group_count", 16),
    ):
        equal(suffix, expected)

    if metadata.get(prefix + "rope.dimension_sections") != [11, 11, 10, 0]:
        raise NativeInferenceRuntimeError("Native Q4 profile requires RoPE dimension sections [11, 11, 10, 0].")
    rope_base = metadata.get(prefix + "rope.freq_base")
    if isinstance(rope_base, bool) or not isinstance(rope_base, (int, float)) or abs(float(rope_base) - 1.0e7) > 1.0:
        raise NativeInferenceRuntimeError("The GGUF RoPE frequency base does not match the native Q4 profile.")
    rms_epsilon = metadata.get(prefix + "attention.layer_norm_rms_epsilon")
    if isinstance(rms_epsilon, bool) or not isinstance(rms_epsilon, (int, float)) or abs(float(rms_epsilon) - 1.0e-6) > 1.0e-12:
        raise NativeInferenceRuntimeError("The GGUF RMSNorm epsilon does not match the native Q4 profile.")

    recurrent = metadata.get(prefix + "attention.recurrent_layers")
    if recurrent is not None:
        if not isinstance(recurrent, list) or len(recurrent) not in {total_blocks, trunk_blocks}:
            raise NativeInferenceRuntimeError("The GGUF recurrent-layer map length does not match its decoder blocks.")
        trunk_schedule = recurrent[:trunk_blocks]
        if len(recurrent) > trunk_blocks and any(recurrent[trunk_blocks:]):
            raise NativeInferenceRuntimeError("Native Q4 requires optional NextN/MTP layers to use full attention.")
    else:
        interval = unsigned("full_attention_interval", 4)
        if interval == 0:
            raise NativeInferenceRuntimeError("The GGUF full-attention interval must be greater than zero.")
        trunk_schedule = [((layer + 1) % interval) != 0 for layer in range(trunk_blocks)]

    expected_schedule = [(layer % 4) != 3 for layer in range(profile["decoder_blocks"])]
    if trunk_schedule != expected_schedule:
        raise NativeInferenceRuntimeError(
            "The GGUF hybrid attention schedule does not match the native Q4 3-recurrent/1-full-attention layout."
        )

    actual_sha256 = _sha256(model_path)
    if actual_sha256 != profile["model_sha256"]:
        raise NativeInferenceRuntimeError(
            "The GGUF metadata resembles the native Q4 profile, but its tensor/quantization payload is not "
            "the pinned, acceptance-tested model file; using the general llama.cpp fallback."
        )


def _validate_package_extraction_size(total_uncompressed_bytes: int, free_bytes: int) -> int:
    budget = _package_extraction_budget(free_bytes)
    if total_uncompressed_bytes > budget:
        required_gib = total_uncompressed_bytes / (1024 ** 3)
        available_gib = budget / (1024 ** 3)
        raise NativeInferenceRuntimeError(
            f"The selected inference package needs {required_gib:.2f} GiB of extracted space, "
            f"but only {available_gib:.2f} GiB is available in the Workspace runtime location."
        )
    return budget


def _is_executable_for_host(path: Path) -> bool:
    try:
        with path.open("rb") as source:
            header = source.read(4)
    except OSError:
        return False
    if os.name == "nt":
        return header[:2] == b"MZ"
    return header == bytes((0x7F, 0x45, 0x4C, 0x46))


def _safe_package_path(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 512:
        raise NativeInferenceRuntimeError("The package contains an invalid relative file path.")
    if "\\" in value or value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        raise NativeInferenceRuntimeError("The package contains an unsafe file path.")
    parsed = PurePosixPath(value)
    if parsed.is_absolute() or any(part in {"", ".", ".."} for part in parsed.parts):
        raise NativeInferenceRuntimeError("The package contains an unsafe file path.")
    return parsed.as_posix()


class NativeInferenceRuntimeManager:
    """Install, select, launch and stop any verified Workspace runtime package."""

    PROVIDERS = {"llama_cpp", "native_inference"}

    def __init__(
        self,
        data_directory: str | Path,
        model_store: Any,
        *,
        process_factory: Any = subprocess.Popen,
        http_timeout: float = 1.5,
        startup_timeout: float = 600.0,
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
        self._server_executable: Path | None = None
        self._process_arguments: list[str] = []
        self._load_config: dict[str, Any] = {}
        self._load_started_at: float | None = None
        self._last_model_load_time_ms: float | None = None
        self._last_error: str | None = None
        self._load_cancel_event: threading.Event | None = None

        for directory in (self.runtime_directory, self.versions_directory, self.logs_directory):
            directory.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                directory.chmod(0o700)
        self._provider = self._read_provider()
        self._recover_owned_process()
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
                raise NativeInferenceRuntimeError("Choose a custom inference package file before selecting it.")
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
            if not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,160}", version):
                return None
            root = (self.versions_directory / version).resolve()
            if not root.is_relative_to(self.versions_directory.resolve()) or not root.is_dir():
                return None
            return root
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None

    def _read_workspace_manifest(self, root: Path, *, verify_hashes: bool = True) -> dict[str, Any] | None:
        path = root / "workspace-runtime.json"
        try:
            info = path.lstat()
            if path.is_symlink() or not path.is_file() or info.st_size > MAX_MANIFEST_BYTES:
                return None
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None
        if not isinstance(document, dict) or document.get("format_version") != 1:
            return None
        engine_id = document.get("engine_id")
        name = document.get("name")
        version = document.get("version")
        protocol = document.get("protocol")
        if not isinstance(engine_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", engine_id):
            return None
        if not isinstance(name, str) or not name.strip() or len(name) > 120:
            return None
        if not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", version):
            return None
        if protocol not in SUPPORTED_PROTOCOLS or document.get("platform") != _platform_id():
            return None
        context_limit = document.get("max_context", 4096)
        if isinstance(context_limit, bool) or not isinstance(context_limit, int) or not 256 <= context_limit <= MAX_NATIVE_CONTEXT_TOKENS:
            return None
        executable_name = document.get("executable")
        try:
            executable_name = _safe_package_path(executable_name)
        except NativeInferenceRuntimeError:
            return None
        raw_arguments = document.get("arguments", [])
        if (
            not isinstance(raw_arguments, list)
            or len(raw_arguments) > 512
            or any(not isinstance(value, str) or len(value) > 4096 for value in raw_arguments)
        ):
            return None
        model_formats = document.get("model_formats", [])
        if (
            not isinstance(model_formats, list)
            or not model_formats
            or len(model_formats) > 32
            or any(not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9._+-]{1,32}", value) for value in model_formats)
        ):
            return None

        model_profile = document.get("model_profile")
        if model_profile is not None:
            if not isinstance(model_profile, dict):
                return None
            profile_name = model_profile.get("name")
            profile_architecture = model_profile.get("architecture")
            profile_format = model_profile.get("format")
            profile_model_sha256 = model_profile.get("model_sha256")
            integer_profile_fields = (
                "embedding_length", "decoder_blocks", "feed_forward_length", "max_optional_nextn_layers"
            )
            if (
                not isinstance(profile_name, str)
                or not profile_name.strip()
                or len(profile_name) > 120
                or profile_format not in model_formats
                or not isinstance(profile_architecture, str)
                or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", profile_architecture)
                or not isinstance(profile_model_sha256, str)
                or not re.fullmatch(r"[0-9a-f]{64}", profile_model_sha256)
                or any(
                    isinstance(model_profile.get(field), bool)
                    or not isinstance(model_profile.get(field), int)
                    or model_profile[field] <= 0
                    for field in integer_profile_fields[:3]
                )
                or isinstance(model_profile.get("max_optional_nextn_layers"), bool)
                or not isinstance(model_profile.get("max_optional_nextn_layers"), int)
                or not 0 <= model_profile["max_optional_nextn_layers"] <= 16
            ):
                return None

        fallback_arguments = document.get("fallback_arguments")
        fallback_engine = document.get("fallback_engine")
        if fallback_arguments is not None:
            if (
                not isinstance(fallback_arguments, list)
                or not fallback_arguments
                or len(fallback_arguments) > 512
                or any(not isinstance(value, str) or len(value) > 4096 for value in fallback_arguments)
                or not isinstance(fallback_engine, str)
                or not fallback_engine.strip()
                or len(fallback_engine) > 120
                or "--llama-server" not in fallback_arguments
            ):
                return None

        capabilities = document.get("capabilities", {})
        if not isinstance(capabilities, dict):
            return None
        assets = document.get("assets", [])
        if not isinstance(assets, list) or len(assets) > 64:
            return None
        asset_ids: set[str] = set()
        for asset in assets:
            if not isinstance(asset, dict):
                return None
            asset_id = asset.get("id")
            kind = asset.get("kind")
            files = asset.get("files")
            if (
                not isinstance(asset_id, str)
                or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", asset_id)
                or not isinstance(asset.get("checksum_file", "SHA256SUMS"), str)
                or not re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", asset.get("checksum_file", "SHA256SUMS"))
                or asset_id in asset_ids
                or kind != "huggingface_snapshot"
                or not isinstance(asset.get("repository"), str)
                or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", asset["repository"])
                or not isinstance(asset.get("revision"), str)
                or not re.fullmatch(r"[A-Fa-f0-9]{40}", asset["revision"])
                or not isinstance(files, list)
                or not files
                or any(not isinstance(item, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", item) for item in files)
            ):
                return None
            asset_ids.add(asset_id)

        files = document.get("files")
        if not isinstance(files, dict) or not files or len(files) > MAX_PACKAGE_FILES:
            return None
        root_resolved = root.resolve(strict=True)
        for relative, entry in files.items():
            try:
                relative = _safe_package_path(relative)
            except NativeInferenceRuntimeError:
                return None
            if not isinstance(entry, dict):
                return None
            size = entry.get("size")
            digest = entry.get("sha256")
            if (
                isinstance(size, bool)
                or not isinstance(size, int)
                or size <= 0
                or not isinstance(digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)
            ):
                return None
            candidate = root / Path(*PurePosixPath(relative).parts)
            try:
                resolved = candidate.resolve(strict=True)
                if (
                    candidate.is_symlink()
                    or not candidate.is_file()
                    or not resolved.is_relative_to(root_resolved)
                    or candidate.stat().st_size != size
                    or verify_hashes and _sha256(candidate) != digest
                ):
                    return None
            except OSError:
                return None
        if executable_name not in files:
            return None
        if fallback_arguments is not None:
            fallback_binary = None
            for index, value in enumerate(fallback_arguments[:-1]):
                if value == "--llama-server":
                    candidate = fallback_arguments[index + 1]
                    if not candidate.startswith("{package}/"):
                        return None
                    try:
                        fallback_binary = _safe_package_path(candidate[len("{package}/"):])
                    except NativeInferenceRuntimeError:
                        return None
                    break
            if fallback_binary is None or fallback_binary not in files:
                return None
        executable = root / Path(*PurePosixPath(executable_name).parts)
        if not _is_executable_for_host(executable):
            return None
        document["executable"] = executable_name
        document["arguments"] = raw_arguments
        document["capabilities"] = capabilities
        if model_profile is not None:
            document["model_profile"] = model_profile
        if fallback_arguments is not None:
            document["fallback_engine"] = fallback_engine
            document["fallback_arguments"] = fallback_arguments
        return document


    @staticmethod
    def _synthesize_llama_server_manifest(root: Path) -> dict[str, Any] | None:
        """Wrap a plain llama.cpp/IK llama.cpp server ZIP in the Workspace runtime contract."""
        if os.name == "nt":
            recognised_names = {
                "llama-server.exe",
                "ik_llama-server.exe",
                "ik-llama-server.exe",
            }
        else:
            recognised_names = {
                "llama-server",
                "ik_llama-server",
                "ik-llama-server",
            }

        candidates = sorted(
            path for path in root.rglob("*")
            if path.is_file() and not path.is_symlink() and path.name.casefold() in recognised_names
        )
        if not candidates:
            return None
        if len(candidates) != 1:
            raise NativeInferenceRuntimeError(
                "The ZIP contains more than one llama-server executable. Keep only the intended server build in the package."
            )

        executable = candidates[0]
        if not _is_executable_for_host(executable):
            raise NativeInferenceRuntimeError(
                "The detected llama-server executable is not a valid executable for this version of Workspace."
            )

        files: dict[str, dict[str, Any]] = {}
        package_files = sorted(path for path in root.rglob("*") if path.is_file())
        if not package_files or len(package_files) > MAX_PACKAGE_FILES:
            raise NativeInferenceRuntimeError(
                "The llama-server package contains too many files for safe installation."
            )
        for path in package_files:
            if path.is_symlink():
                raise NativeInferenceRuntimeError("The llama-server package cannot contain symbolic links.")
            relative = path.relative_to(root).as_posix()
            relative = _safe_package_path(relative)
            size = path.stat().st_size
            if size <= 0:
                raise NativeInferenceRuntimeError(
                    "The llama-server package contains an empty or invalid file."
                )
            files[relative] = {"size": size, "sha256": _sha256(path)}

        executable_relative = _safe_package_path(executable.relative_to(root).as_posix())
        executable_hash = files[executable_relative]["sha256"]
        executable_stem = executable.name.casefold()
        is_ik = "ik_" in executable_stem or "ik-" in executable_stem

        file_names = [path.name.casefold() for path in package_files]
        backend = "cpu"
        for backend_name, markers in (
            ("vulkan", ("vulkan",)),
            ("cuda", ("cuda", "cublas")),
            ("rocm", ("rocm", "hip")),
            ("sycl", ("sycl",)),
            ("opencl", ("opencl",)),
            ("d3d12", ("d3d12",)),
        ):
            if any(marker in name for marker in markers for name in file_names):
                backend = backend_name
                break

        return {
            "format_version": 1,
            "engine_id": "ik-llama-server" if is_ik else "llama-server",
            "name": "IK llama.cpp (OpenAI-compatible)" if is_ik else "llama.cpp (OpenAI-compatible)",
            "version": "import-" + executable_hash[:16],
            "platform": _platform_id(),
            "protocol": "openai_compatible",
            "executable": executable_relative,
            "arguments": [
                "--model", "{model_path}",
                "--host", "{host}",
                "--port", "{port}",
                "--ctx-size", "{context_length}",
                "--threads", "{threads}",
                "--alias", "{model_id}",
            ],
            "model_formats": ["gguf"],
            "max_context": MAX_NATIVE_CONTEXT_TOKENS,
            "backend": backend,
            "capabilities": {
                "tasks": ["chat"],
                "input_modalities": ["text"],
                "output_modalities": ["text"],
                "chat_options": [
                    "temperature", "top_p", "top_k", "min_p",
                    "repeat_penalty", "max_output_tokens", "seed",
                ],
                "model_load_options": ["context_length", "threads"],
                "tool_calling": False,
                "streaming": True,
                "native_timing": False,
                "timing_precision": "first_token_estimate",
            },
            "assets": [],
            "files": files,
        }

    def _manifest(self) -> dict[str, Any] | None:
        root = self._current_directory()
        if root is None:
            return None
        return self._read_workspace_manifest(root)

    @property
    def installed(self) -> bool:
        with self._lock:
            return self._manifest() is not None

    @staticmethod
    def _zip_member_path(name: str) -> str:
        return _safe_package_path(name.rstrip("/")) if not name.endswith("/") else _safe_package_path(name[:-1])

    def install_package(self, source_archive: str | Path) -> dict[str, Any]:
        """Safely extract and install a user-selected runtime ZIP."""
        source = Path(source_archive).expanduser()
        try:
            source_path = source.resolve(strict=True)
            if source.is_symlink() or not source_path.is_file() or source_path.suffix.casefold() != ".zip":
                raise NativeInferenceRuntimeError("Select a custom inference engine ZIP package.")
            archive = zipfile.ZipFile(source_path, "r")
        except NativeInferenceRuntimeError:
            raise
        except (OSError, zipfile.BadZipFile) as error:
            raise NativeInferenceRuntimeError(f"Could not open the selected inference package: {error}") from error

        with self._lock, archive:
            if self._is_process_running():
                raise NativeInferenceRuntimeError("Unload the active model before replacing the custom inference package.")
            entries = archive.infolist()
            if not entries or len(entries) > MAX_PACKAGE_FILES + 64:
                raise NativeInferenceRuntimeError("The selected inference package contains an invalid number of files.")

            # GitHub's Code > Download ZIP archive wraps the repository in one
            # directory (for example NEW_1-main/). Normalize that one unambiguous
            # prefix so a repository snapshot can carry an importable package.
            normalized_entries: list[tuple[zipfile.ZipInfo, str]] = []
            for item in entries:
                if item.flag_bits & 0x1:
                    raise NativeInferenceRuntimeError("Encrypted inference packages are not supported.")
                mode = (item.external_attr >> 16) & 0o170000
                if mode == 0o120000:
                    raise NativeInferenceRuntimeError("Inference packages cannot contain symbolic links.")
                normalized_entries.append((item, self._zip_member_path(item.filename)))

            file_entries = [(item, relative) for item, relative in normalized_entries if not item.is_dir()]
            file_roots = {
                PurePosixPath(relative).parts[0]
                for _item, relative in file_entries
                if PurePosixPath(relative).parts
            }
            if (
                len(file_roots) == 1
                and file_entries
                and all(len(PurePosixPath(relative).parts) > 1 for _item, relative in file_entries)
            ):
                root_prefix = next(iter(file_roots))
                root_suffix = root_prefix.rsplit("-", 1)[-1].casefold()
                github_ref_root = (
                    root_suffix in {"main", "master"}
                    or re.fullmatch(r"[0-9a-f]{7,40}", root_suffix) is not None
                )
                source_markers = {
                    relative[len(root_prefix) + 1:]
                    for _item, relative in file_entries
                    if relative.startswith(root_prefix + "/")
                }
                has_repository_marker = bool(
                    source_markers.intersection({".gitmodules", ".gitattributes", "README.md", "CMakeLists.txt"})
                )
                if github_ref_root and has_repository_marker:
                    normalized_entries = [
                        (item, relative[len(root_prefix) + 1:] if relative.startswith(root_prefix + "/") else relative)
                        for item, relative in normalized_entries
                        if not (item.is_dir() and relative == root_prefix)
                    ]
                    if any(not relative for _item, relative in normalized_entries):
                        raise NativeInferenceRuntimeError("The source archive has an invalid top-level directory layout.")

            normalized_files: dict[str, zipfile.ZipInfo] = {}
            for item, relative in normalized_entries:
                if item.is_dir():
                    continue
                if relative in normalized_files:
                    raise NativeInferenceRuntimeError("The selected inference package contains duplicate paths.")
                normalized_files[relative] = item

            # A repository ZIP can contain source, docs and tests in addition to
            # the engine. The manifest is the installation boundary: extract
            # only itself and the payload files it explicitly hashes.
            selected_paths: set[str] | None = None
            manifest_item = normalized_files.get("workspace-runtime.json")
            if manifest_item is not None:
                if manifest_item.file_size <= 0 or manifest_item.file_size > MAX_MANIFEST_BYTES:
                    raise NativeInferenceRuntimeError("The Workspace runtime manifest has an invalid size.")
                selected_paths = {"workspace-runtime.json"}
                try:
                    with archive.open(manifest_item, "r") as manifest_stream:
                        manifest_document = json.loads(manifest_stream.read(MAX_MANIFEST_BYTES + 1).decode("utf-8"))
                except (OSError, UnicodeError, ValueError, TypeError, zipfile.BadZipFile, RuntimeError) as error:
                    raise NativeInferenceRuntimeError(f"The Workspace runtime manifest is unreadable: {error}") from error
                declared_files = manifest_document.get("files") if isinstance(manifest_document, dict) else None
                if isinstance(declared_files, dict):
                    for declared_path in declared_files:
                        selected_paths.add(_safe_package_path(declared_path))
                    missing_files = sorted(selected_paths.difference(normalized_files))
                    if missing_files:
                        raise NativeInferenceRuntimeError(
                            "The selected ZIP is missing manifest-declared engine files: "
                            + ", ".join(missing_files[:8])
                        )

            total_uncompressed = 0
            for relative, item in normalized_files.items():
                if selected_paths is not None and relative not in selected_paths:
                    continue
                if item.file_size <= 0:
                    raise NativeInferenceRuntimeError("The selected inference package contains an empty or invalid file.")
                total_uncompressed += item.file_size
            extraction_budget = _validate_package_extraction_size(
                total_uncompressed,
                shutil.disk_usage(self.runtime_directory).free,
            )
            self.runtime_directory.mkdir(parents=True, exist_ok=True)
            staging = Path(tempfile.mkdtemp(prefix=".import-", dir=self.runtime_directory))
            try:
                seen: set[str] = set()
                extracted_total = 0
                for item, relative in normalized_entries:
                    if item.is_dir() or (selected_paths is not None and relative not in selected_paths):
                        continue
                    if relative in seen:
                        raise NativeInferenceRuntimeError("The selected inference package contains duplicate paths.")
                    seen.add(relative)
                    target = staging / Path(*PurePosixPath(relative).parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    resolved_target_parent = target.parent.resolve(strict=True)
                    if not resolved_target_parent.is_relative_to(staging.resolve(strict=True)):
                        raise NativeInferenceRuntimeError("The package attempts to write outside its installation folder.")
                    written = 0
                    with archive.open(item, "r") as source_stream, target.open("xb") as destination:
                        while True:
                            chunk = source_stream.read(1024 * 1024)
                            if not chunk:
                                break
                            written += len(chunk)
                            extracted_total += len(chunk)
                            if written > item.file_size:
                                raise NativeInferenceRuntimeError("A package file expanded beyond its declared size.")
                            if extracted_total > extraction_budget:
                                raise NativeInferenceRuntimeError(
                                    "The package expanded beyond the available disk-space budget during extraction."
                                )
                            destination.write(chunk)
                    if written != item.file_size:
                        raise NativeInferenceRuntimeError("An inference package file was truncated during extraction.")
                    if os.name != "nt" and relative.startswith("bin/") and _is_executable_for_host(target):
                        target.chmod(target.stat().st_mode | 0o111)

                manifest_path = staging / "workspace-runtime.json"
                if not manifest_path.exists():
                    generated_manifest = self._synthesize_llama_server_manifest(staging)
                    if generated_manifest is not None:
                        manifest_path.write_text(
                            json.dumps(generated_manifest, indent=2) + "\n",
                            encoding="utf-8",
                        )

                manifest = self._read_workspace_manifest(staging)
                if manifest is None:
                    raise NativeInferenceRuntimeError(
                        "The selected ZIP is not a valid Workspace inference package, or a file failed verification."
                    )
                version_key = f"{manifest['engine_id']}-{manifest['version']}"
                final_directory = self.versions_directory / version_key
                if final_directory.exists():
                    existing = self._read_workspace_manifest(final_directory)
                    if existing is None or existing.get("engine_id") != manifest["engine_id"]:
                        raise NativeInferenceRuntimeError(f"An invalid package already occupies version {version_key}.")
                    shutil.rmtree(staging, ignore_errors=True)
                else:
                    os.replace(staging, final_directory)
                pointer = self.current_config_path.with_name(self.current_config_path.name + f".{uuid.uuid4().hex}.tmp")
                pointer.write_text(json.dumps({"version": version_key}, indent=2) + "\n", encoding="utf-8")
                if os.name != "nt":
                    pointer.chmod(0o600)
                os.replace(pointer, self.current_config_path)
                self._last_error = None
            except NativeInferenceRuntimeError:
                raise
            except (OSError, zipfile.BadZipFile, RuntimeError) as error:
                raise NativeInferenceRuntimeError(f"Could not install the custom inference package: {error}") from error
            finally:
                shutil.rmtree(staging, ignore_errors=True)
            return self.status()

    def _ensure_manifest_assets(self, manifest: dict[str, Any], progress_callback: Any = None) -> dict[str, Path]:
        root = self._current_directory()
        if root is None:
            raise NativeInferenceRuntimeError("The custom engine package is no longer installed.")
        cache_root = self.runtime_directory / "model-assets" / manifest["engine_id"]
        if cache_root.is_symlink():
            raise NativeInferenceRuntimeError("The custom engine asset cache cannot be a symbolic link.")
        cache_root.mkdir(parents=True, exist_ok=True)
        resolved_cache = cache_root.resolve(strict=True)
        resolved_runtime = self.runtime_directory.resolve(strict=True)
        if not resolved_cache.is_relative_to(resolved_runtime):
            raise NativeInferenceRuntimeError("The custom engine asset cache escaped the runtime folder.")
        resolved: dict[str, Path] = {}
        asset_list = manifest.get("assets", [])
        if callable(progress_callback):
            progress_callback(active=True, stage="checking_assets", message="Checking cached model assets…")
        for asset in asset_list:
            asset_id = asset["id"]
            revision = asset["revision"]
            destination = cache_root / f"{asset_id}-{revision}"
            expected_files = set(asset["files"])
            required_hashes = asset.get("required_file_sha256", {})
            if not isinstance(required_hashes, dict) or any(
                name not in expected_files or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                for name, digest in required_hashes.items()
            ):
                raise NativeInferenceRuntimeError(f"The {asset_id} asset has an invalid checksum declaration.")

            def validate_directory(folder: Path) -> bool:
                return _validate_asset_cache_directory(
                    folder,
                    asset_id=asset_id,
                    revision=revision,
                    checksum_name=asset.get("checksum_file", "SHA256SUMS"),
                    expected_files=expected_files,
                    required_hashes=required_hashes,
                    max_file_bytes=int(asset.get("max_file_bytes", MAX_ASSET_FILE_BYTES)),
                    max_total_bytes=int(asset.get("max_total_bytes", MAX_ASSET_TOTAL_BYTES)),
                )

            if destination.exists() or destination.is_symlink():
                if callable(progress_callback):
                    progress_callback(active=True, stage="verifying_cache", message=f"Verifying cached model assets: {asset_id}…")
                if not validate_directory(destination):
                    raise NativeInferenceRuntimeError(
                        f"The cached {asset_id} model asset failed checksum verification. Remove its cache folder and retry."
                    )
                resolved[asset_id] = destination
                if callable(progress_callback):
                    progress_callback(active=True, stage="assets_ready", message="Required model assets are already cached.")
                continue

            staging = Path(tempfile.mkdtemp(prefix=f".{asset_id}-", dir=cache_root))
            base_url = f"https://huggingface.co/{asset['repository']}/resolve/{revision}"
            try:
                timeout = httpx.Timeout(connect=15.0, read=20.0, write=20.0, pool=10.0)
                with httpx.Client(follow_redirects=True, timeout=timeout, trust_env=True) as client:
                    checksum_name = asset.get("checksum_file", "SHA256SUMS")
                    checksum_response = client.get(f"{base_url}/{checksum_name}")
                    checksum_response.raise_for_status()
                    if len(checksum_response.content) > 64 * 1024:
                        raise NativeInferenceRuntimeError(f"The {asset_id} checksum file is too large.")
                    (staging / checksum_name).write_bytes(checksum_response.content)
                    checksums: dict[str, str] = {}
                    for line in checksum_response.content.decode("utf-8").splitlines():
                        match = re.fullmatch(r"([0-9a-f]{64})  ([A-Za-z0-9_.-]+)", line)
                        if not match or match.group(2) in checksums:
                            raise NativeInferenceRuntimeError(f"The {asset_id} checksum file is malformed.")
                        checksums[match.group(2)] = match.group(1)
                    if set(checksums) != expected_files:
                        raise NativeInferenceRuntimeError(f"The {asset_id} checksum file does not match the package declaration.")
                    if any(checksums.get(name) != digest for name, digest in required_hashes.items()):
                        raise NativeInferenceRuntimeError(f"The {asset_id} checksum doesn't match a pinned required file.")
                    max_file = int(asset.get("max_file_bytes", MAX_ASSET_FILE_BYTES))
                    max_total = int(asset.get("max_total_bytes", MAX_ASSET_TOTAL_BYTES))
                    total_downloaded = 0
                    total_files = len(asset["files"])
                    for file_index, filename in enumerate(asset["files"], start=1):
                        digest = hashlib.sha256()
                        partial = staging / f"{filename}.partial"
                        file_size = 0
                        with client.stream("GET", f"{base_url}/{filename}") as response:
                            response.raise_for_status()
                            try:
                                current_file_total_bytes = int(response.headers.get("content-length", "0"))
                            except (TypeError, ValueError):
                                current_file_total_bytes = 0
                            if callable(progress_callback):
                                progress_callback(
                                    active=True,
                                    stage="downloading",
                                    message=f"Downloading model assets: {filename} ({file_index}/{total_files})…",
                                    current_file=filename,
                                    file_index=file_index,
                                    total_files=total_files,
                                    downloaded_bytes=total_downloaded,
                                    current_file_bytes=0,
                                    current_file_total_bytes=current_file_total_bytes,
                                )
                            with partial.open("xb") as output:
                                for chunk in response.iter_bytes(chunk_size=1024 * 1024):
                                    file_size += len(chunk)
                                    total_downloaded += len(chunk)
                                    if file_size > max_file or total_downloaded > max_total:
                                        raise NativeInferenceRuntimeError(f"The {asset_id} asset exceeds its declared size limit.")
                                    digest.update(chunk)
                                    output.write(chunk)
                                    if callable(progress_callback):
                                        progress_callback(
                                            active=True,
                                            stage="downloading",
                                            message=f"Downloading model assets: {filename} ({file_index}/{total_files})…",
                                            current_file=filename,
                                            file_index=file_index,
                                            total_files=total_files,
                                            downloaded_bytes=total_downloaded,
                                            current_file_bytes=file_size,
                                            current_file_total_bytes=current_file_total_bytes,
                                        )
                        if callable(progress_callback):
                            progress_callback(active=True, stage="verifying_asset", message=f"Verifying downloaded model asset: {filename}…")
                        if file_size <= 0 or digest.hexdigest() != checksums[filename]:
                            raise NativeInferenceRuntimeError(f"SHA-256 verification failed for {asset_id}/{filename}.")
                        partial.replace(staging / filename)
                checksum_bytes = (staging / asset.get("checksum_file", "SHA256SUMS")).read_bytes()
                _write_asset_cache_marker(
                    staging,
                    asset_id=asset_id,
                    revision=revision,
                    checksum_sha256=hashlib.sha256(checksum_bytes).hexdigest(),
                    checksums=checksums,
                )
                if not validate_directory(staging):
                    raise NativeInferenceRuntimeError(f"The downloaded {asset_id} asset failed final verification.")
                os.replace(staging, destination)
                resolved[asset_id] = destination
                if callable(progress_callback):
                    progress_callback(active=True, stage="assets_ready", message="Model assets downloaded and verified.")
            except NativeInferenceRuntimeError:
                raise
            except (httpx.HTTPError, OSError, ValueError, UnicodeError) as error:
                raise NativeInferenceRuntimeError(
                    f"Could not download the pinned {asset_id} asset. Check the network connection and retry. Details: {error}"
                ) from error
            finally:
                shutil.rmtree(staging, ignore_errors=True)
        return resolved

    def _set_load_progress(self, **changes: Any) -> None:
        """Publish load progress independently of the lock held by model startup."""
        with self._load_progress_lock:
            if changes.get("active") is True and not self._load_progress_state.get("_started_at"):
                self._load_progress_state["_started_at"] = time.monotonic()
            self._load_progress_state.update(changes)
            if changes.get("active") is False:
                self._load_progress_state.pop("_started_at", None)

    def load_progress(self) -> dict[str, Any]:
        """Return a nonblocking progress snapshot while the model lock is held."""
        with self._load_progress_lock:
            result = dict(self._load_progress_state)
        started_at = result.pop("_started_at", None)
        if result.get("active") and isinstance(started_at, (int, float)):
            result["elapsed_seconds"] = round(max(0.0, time.monotonic() - started_at), 1)
        else:
            result.setdefault("elapsed_seconds", 0.0)
        return result

    def _publish_load_progress(self, **changes: Any) -> None:
        self._set_load_progress(**changes)
        event = self._load_cancel_event
        if event is not None and event.is_set():
            raise NativeInferenceRuntimeError("Model loading was cancelled.")

    def cancel_load(self) -> dict[str, Any]:
        event = self._load_cancel_event
        if event is None:
            return {"cancelling": False, "message": "No custom model load is currently starting."}
        event.set()
        return {"cancelling": True, "message": "Stopping the custom model load."}

    def _free_loopback_port(self) -> int:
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

    def _api_mode(self, manifest: dict[str, Any]) -> str:
        return manifest["protocol"]

    def _probe_health(self) -> bool:
        if not self._base_url or not self._model_id:
            return False
        manifest = self._manifest()
        if manifest is None:
            return False
        try:
            if manifest["protocol"] == "workspace_runtime_v1":
                health = httpx.get(f"{self._base_url}/workspace/v1/health", timeout=self.http_timeout, trust_env=False)
                inventory = httpx.get(f"{self._base_url}/workspace/v1/models", timeout=self.http_timeout, trust_env=False)
                if health.status_code != 200 or inventory.status_code != 200:
                    return False
                health_data = health.json()
                if health_data.get("protocol") != "workspace_runtime_v1":
                    return False
                data = inventory.json().get("models", [])
            elif manifest["protocol"] == "openai_compatible":
                inventory = httpx.get(f"{self._base_url}/v1/models", timeout=self.http_timeout, trust_env=False)
                if inventory.status_code != 200:
                    return False
                data = inventory.json().get("data", [])
            else:
                return False
            return any(isinstance(item, dict) and item.get("id") == self._model_id for item in data)
        except (httpx.HTTPError, ValueError, TypeError):
            return False

    def _write_process_record(self) -> None:
        pid = self._process_pid()
        if pid is None or self._model_path is None or self._base_url is None or self._server_executable is None:
            raise NativeInferenceRuntimeError("The custom inference process state could not be recorded.")
        try:
            created = psutil.Process(pid).create_time()
            port = int(self._base_url.rsplit(":", 1)[1])
            record = {
                "pid": pid,
                "create_time": created,
                "server": str(self._server_executable.resolve()),
                "arguments": self._process_arguments,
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
            raise NativeInferenceRuntimeError(f"Could not record custom inference process ownership: {error}") from error

    @staticmethod
    def _normalise_argument(value: str) -> str:
        try:
            return os.path.normcase(str(Path(value).resolve())) if os.path.isabs(value) else value
        except OSError:
            return os.path.normcase(value)

    def _recover_owned_process(self) -> None:
        try:
            if self.process_state_path.is_symlink() or not self.process_state_path.is_file():
                return
            if self.process_state_path.stat().st_size > 64 * 1024:
                self.process_state_path.unlink(missing_ok=True)
                return
            record = json.loads(self.process_state_path.read_text(encoding="utf-8"))
            pid = int(record["pid"])
            process = psutil.Process(pid)
            if abs(process.create_time() - float(record["create_time"])) > 0.05:
                raise NativeInferenceRuntimeError("The recorded custom runtime PID has been reused.")
            expected_server = str(Path(record["server"]).resolve())
            if os.path.normcase(str(Path(process.exe()).resolve())) != os.path.normcase(expected_server):
                raise NativeInferenceRuntimeError("The recorded process is not the installed custom runtime.")
            model_id = str(record["model_id"])
            model_path = Path(record["model_path"]).resolve(strict=True)
            model_root = self.model_store.models_directory.resolve(strict=True)
            if not model_path.is_file() or not model_path.is_relative_to(model_root):
                raise NativeInferenceRuntimeError("The recorded inference model is no longer in model storage.")
            port = int(record["port"])
            if not 1 <= port <= 65535:
                raise NativeInferenceRuntimeError("The recorded custom runtime port is invalid.")
            expected_args = record["arguments"]
            if not isinstance(expected_args, list) or not all(isinstance(item, str) for item in expected_args):
                raise NativeInferenceRuntimeError("The recorded custom runtime command is invalid.")
            command_line = process.cmdline()
            actual_args = command_line[1:] if command_line else []
            if len(actual_args) != len(expected_args) or any(
                self._normalise_argument(actual) != self._normalise_argument(expected)
                for actual, expected in zip(actual_args, expected_args)
            ):
                raise NativeInferenceRuntimeError("The recorded runtime command no longer matches the installed package.")
            if self.model_store.resolve_model(model_id) != model_path:
                raise NativeInferenceRuntimeError("The recorded model ID no longer resolves to the recorded model file.")
            manifest = self._manifest()
            if manifest is None or str(Path(record["server"]).resolve()) != str(
                (self._current_directory() / manifest["executable"]).resolve()
            ):
                raise NativeInferenceRuntimeError("The installed custom engine package changed while its process was running.")
            self._process = process
            self._process_is_psutil = True
            self._model_id = model_id
            self._model_path = model_path
            self._base_url = f"http://127.0.0.1:{port}"
            self._server_executable = Path(record["server"]).resolve()
            self._process_arguments = expected_args
            self._load_config = record.get("load_config") if isinstance(record.get("load_config"), dict) else {}
            self._load_started_at = None
        except FileNotFoundError:
            return
        except (KeyError, TypeError, ValueError, OSError, psutil.Error, NativeInferenceRuntimeError, json.JSONDecodeError):
            self.process_state_path.unlink(missing_ok=True)

    @staticmethod
    def _replace_launch_tokens(value: str, replacements: dict[str, str], assets: dict[str, Path]) -> str:
        def replace(match: re.Match[str]) -> str:
            token = match.group(1)
            if token in replacements:
                return replacements[token]
            if token.startswith("asset:"):
                asset_name = token.partition(":")[2]
                if asset_name in assets:
                    return str(assets[asset_name])
            raise NativeInferenceRuntimeError(f"The package launch command contains an unknown placeholder: {{{token}}}.")
        return re.sub(r"\{([^{}]+)\}", replace, value)

    @staticmethod
    def _read_log_tail(path: Path, maximum_lines: int = 30) -> str:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return "No custom inference runtime log is available."
        return "\n".join(lines[-maximum_lines:])[-8_000:] or "The custom inference server did not write diagnostic output."

    def validate_model(self, model_id: str, *, context_length: int = 4096) -> dict[str, Any]:
        """Check whether the selected package can load a model without downloading assets or launching a process."""
        with self._lock:
            manifest = self._manifest()
            if manifest is None:
                raise NativeInferenceRuntimeError("Choose a valid custom inference package before loading a model.")
            if context_length < 256 or context_length > int(manifest["max_context"]):
                raise NativeInferenceRuntimeError(
                    f"This engine supports context lengths from 256 to {int(manifest['max_context']):,} tokens."
                )
            try:
                model_path = self.model_store.resolve_model(model_id)
            except Exception as error:
                raise NativeInferenceRuntimeError(str(error)) from error
            formats = {item.casefold().lstrip(".") for item in manifest["model_formats"]}
            if model_path.suffix.casefold().lstrip(".") not in formats:
                raise NativeInferenceRuntimeError(
                    f"This engine accepts {', '.join(sorted(formats))} model files; the selected file is {model_path.suffix}."
                )
            model_profile = manifest.get("model_profile")
            execution_backend = "primary"
            fallback_reason = None
            if model_profile is not None:
                metadata = _read_gguf_metadata(model_path, {"general.architecture"})
                architecture = metadata.get("general.architecture")
                if not isinstance(architecture, str) or not architecture:
                    raise NativeInferenceRuntimeError(
                        "The selected GGUF is missing a valid general.architecture field."
                    )
                try:
                    _validate_gguf_model_profile(model_path, model_profile)
                    if not any(asset.get("id") == "native_q4" for asset in manifest.get("assets", [])):
                        raise NativeInferenceRuntimeError(
                            "The native Q4 model profile is declared without its required native_q4 asset."
                        )
                    execution_backend = "native_q4"
                except NativeInferenceRuntimeError as error:
                    if not manifest.get("fallback_arguments"):
                        raise NativeInferenceRuntimeError(
                            f"The selected model does not match {model_profile['name']}, and this package "
                            f"does not include a general GGUF fallback: {error}"
                        ) from error
                    execution_backend = "llama.cpp"
                    fallback_reason = str(error)
            elif manifest.get("fallback_arguments"):
                execution_backend = "llama.cpp"
            return {
                "model_id": model_id,
                "compatible": True,
                "engine_id": manifest["engine_id"],
                "engine_name": manifest["name"],
                "model_profile": model_profile.get("name") if model_profile else None,
                "execution_backend": execution_backend,
                "fallback_reason": fallback_reason,
            }

    def start_model(self, model_id: str, *, context_length: int = 4096, reasoning_budget: int = -1,
                    concurrent_predictions: int = 1, batch_size: int = 512, ubatch_size: int = 128) -> dict[str, Any]:
        with self._lock:
            manifest = self._manifest()
            root = self._current_directory()
            if manifest is None or root is None:
                raise NativeInferenceRuntimeError("Choose a valid custom inference package before loading a model.")
            if context_length < 256 or context_length > int(manifest["max_context"]):
                raise NativeInferenceRuntimeError(
                    f"This engine supports context lengths from 256 to {int(manifest['max_context']):,} tokens."
                )
            try:
                model_path = self.model_store.resolve_model(model_id)
            except Exception as error:
                raise NativeInferenceRuntimeError(str(error)) from error
            formats = {item.casefold().lstrip(".") for item in manifest["model_formats"]}
            if model_path.suffix.casefold().lstrip(".") not in formats:
                raise NativeInferenceRuntimeError(
                    f"This engine accepts {', '.join(sorted(formats))} model files; the selected file is {model_path.suffix}."
                )
            validation = self.validate_model(model_id, context_length=context_length)
            if self._is_process_running():
                if self._probe_health():
                    if self._model_id == model_id:
                        return {
                            "model_id": model_id,
                            "load_time_seconds": 0.0,
                            "load_config": dict(self._load_config),
                            "already_loaded": True,
                        }
                    raise NativeInferenceRuntimeError("Unload the currently loaded model before loading another model.")
                self._last_error = "The custom inference server is running but no longer healthy; restarting it."
                self._stop_owned_process()

            load_started = time.monotonic()
            self._load_started_at = load_started
            load_cancel_event = threading.Event()
            self._load_cancel_event = load_cancel_event
            self._publish_load_progress(
                active=True,
                stage="preparing_assets",
                message="Preparing model assets and inference engine…",
                model_id=model_id,
            )
            port = self._free_loopback_port()
            execution_backend = validation["execution_backend"]
            try:
                if execution_backend == "native_q4":
                    assets = self._ensure_manifest_assets(manifest, progress_callback=self._publish_load_progress)
                    launch_spec = manifest["arguments"]
                elif execution_backend == "llama.cpp":
                    assets = {}
                    launch_spec = manifest.get("fallback_arguments")
                    if not launch_spec:
                        raise NativeInferenceRuntimeError(
                            "This model requires the general llama.cpp route, but the package has no fallback command."
                        )
                else:
                    assets = self._ensure_manifest_assets(manifest, progress_callback=self._set_load_progress)
                    launch_spec = manifest["arguments"]
            except Exception as error:
                elapsed = time.monotonic() - load_started
                self._last_model_load_time_ms = round(elapsed * 1000, 1)
                self._set_load_progress(active=False, stage="failed", message=str(error), load_time_seconds=round(elapsed, 3))
                self._load_started_at = None
                self._load_cancel_event = None
                raise
            if load_cancel_event.is_set():
                self._set_load_progress(active=False, stage="cancelled", message="Model loading was cancelled.")
                self._load_started_at = None
                self._load_cancel_event = None
                raise NativeInferenceRuntimeError("Model loading was cancelled.")
            executable = (root / Path(*PurePosixPath(manifest["executable"]).parts)).resolve(strict=True)
            if not executable.is_file() or not executable.is_relative_to(root.resolve(strict=True)):
                raise NativeInferenceRuntimeError("The custom engine executable path is invalid.")
            physical_threads = psutil.cpu_count(logical=False)
            threads = max(1, min(int(physical_threads or 4), 64))
            replacements = {
                "package": str(root.resolve()),
                "model_path": str(model_path.resolve()),
                "model_id": model_id,
                "host": "127.0.0.1",
                "port": str(port),
                "context_length": str(context_length),
                "threads": str(threads),
                "reasoning_budget": str(reasoning_budget),
                "concurrent_predictions": str(concurrent_predictions),
                "batch_size": str(batch_size),
                "ubatch_size": str(ubatch_size),
            }
            arguments = [
                str(executable),
                *[
                    self._replace_launch_tokens(item, replacements, assets)
                    for item in launch_spec
                ],
            ]
            api_mode = self._api_mode(manifest)
            safe_log_name = hashlib.sha256(model_id.encode("utf-8")).hexdigest()[:16]
            log_path = self.logs_directory / f"custom-inference-{safe_log_name}.log"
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
                    cwd=str(executable.parent),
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
                self._server_executable = executable
                self._process_arguments = arguments[1:]
                self._load_config = {
                    "context_length": context_length,
                    "threads": threads,
                    "backend": manifest.get("backend", "cpu"),
                    "reasoning_budget": reasoning_budget,
                    "concurrent_predictions": concurrent_predictions,
                    "batch_size": batch_size,
                    "ubatch_size": ubatch_size,
                    "engine_id": manifest["engine_id"],
                    "engine_name": manifest["name"],
                    "runtime_protocol": api_mode,
                    "execution_backend": execution_backend,
                    "model_profile": validation.get("model_profile"),
                    "fallback_reason": validation.get("fallback_reason"),
                }
                self._last_error = None
                self._publish_load_progress(active=True, stage="starting_engine", message="Starting inference server…")
                self._write_process_record()
                deadline = time.monotonic() + self.startup_timeout
                while time.monotonic() < deadline:
                    if load_cancel_event.is_set():
                        raise NativeInferenceRuntimeError("Model loading was cancelled.")
                    if not self._is_process_running():
                        raise NativeInferenceRuntimeError(
                            "The custom inference server exited while loading the model. Recent log output: "
                            + self._read_log_tail(log_path)
                        )
                    if self._probe_health():
                        elapsed = time.monotonic() - load_started
                        self._last_model_load_time_ms = round(elapsed * 1000, 1)
                        self._set_load_progress(active=False, stage="ready", message="Model is ready.", load_time_seconds=round(elapsed, 3))
                        self._load_started_at = None
                        self._load_cancel_event = None
                        return {
                            "model_id": model_id,
                            "load_time_seconds": round(elapsed, 3),
                            "load_config": dict(self._load_config),
                            "already_loaded": False,
                        }
                    self.sleep(0.5)
                raise NativeInferenceRuntimeError(
                    "The custom inference server did not become ready before the startup timeout. Recent log output: "
                    + self._read_log_tail(log_path)
                )
            except Exception as error:
                self._last_error = str(error)
                elapsed = time.monotonic() - load_started
                self._last_model_load_time_ms = round(elapsed * 1000, 1)
                self._set_load_progress(active=False, stage="failed", message=str(error), load_time_seconds=round(elapsed, 3))
                self._load_started_at = None
                self._load_cancel_event = None
                self.stop()
                if isinstance(error, NativeInferenceRuntimeError):
                    raise
                raise NativeInferenceRuntimeError(f"Could not start the custom inference server: {error}") from error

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
            self._server_executable = None
            self._process_arguments = []
            self._load_config = {}
            self._load_started_at = None
            self._load_cancel_event = None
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
            manifest = self._manifest()
            installed = manifest is not None
            running = self._is_process_running()
            ready = running and self._probe_health()
            if not running and self._process is not None:
                self._last_error = "The custom inference server exited unexpectedly. Check the runtime log."
                self._process = None
                self._process_is_psutil = False
                self._model_id = None
                self._model_path = None
                self._base_url = None
                self._server_executable = None
                self._process_arguments = []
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
                "provider": "Custom inference engine",
                "engine_id": manifest.get("engine_id") if manifest else None,
                "engine_name": manifest.get("name") if manifest else None,
                "runtime_version": manifest.get("version") if manifest else None,
                "runtime_protocol": manifest.get("protocol") if manifest else None,
                "api_mode": manifest.get("protocol") if manifest else "unavailable",
                "capabilities": manifest.get("capabilities", {}) if manifest else {},
                "model_formats": manifest.get("model_formats", []) if manifest else [],
                "backend": manifest.get("backend", "cpu") if manifest else "cpu",
                "gpu_supported": bool(manifest and manifest.get("backend") not in {"cpu", None}),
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
                "max_context_length": int(manifest.get("max_context", MAX_NATIVE_CONTEXT_TOKENS)) if manifest else MAX_NATIVE_CONTEXT_TOKENS,
                "message": self._last_error,
                "install_directory": str(root) if root is not None else None,
            }

    def _process_state_cleanup(self) -> None:
        self.process_state_path.unlink(missing_ok=True)

    @property
    def base_url(self) -> str | None:
        return self._base_url if self._is_process_running() else None
