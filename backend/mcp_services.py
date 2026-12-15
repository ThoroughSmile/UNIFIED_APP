"""Safe MCP configuration persistence and application services.

This module deliberately does not start, probe, or execute MCP servers. Process
supervision and tool-call permission enforcement are separate trust boundaries.
"""
from __future__ import annotations

import json
import os
import re
import stat
import threading
import uuid
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qsl, urlsplit


SCHEMA_VERSION = 1
MAX_CONFIG_BYTES = 4 * 1024 * 1024
MAX_SERVERS = 256
MAX_ARGUMENTS = 100
MAX_ARGUMENT_LENGTH = 2_048
MAX_ENV_ENTRIES = 256
MAX_ENV_VALUE_LENGTH = 8_192
MAX_HEADERS = 100
MAX_HEADER_VALUE_LENGTH = 8_192

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_ID_PATTERN = re.compile(r"[^a-zA-Z0-9_-]+")
_ENV_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_HEADER_KEY_PATTERN = re.compile(r"^[!#$%&'*+.^_\x60|~0-9A-Za-z-]+$")
_SENSITIVE_QUERY_PATTERN = re.compile(
    r"(?:token|secret|password|credential|authorization|api[-_]?key|access[-_]?key|auth)",
    re.IGNORECASE,
)


class MCPConfigError(ValueError):
    """A configuration is invalid, unsafe to read, or could not be persisted."""


class MCPConfigConflictError(MCPConfigError):
    """A requested configuration change conflicts with an existing record."""


class MCPConfigRepository:
    """Read and atomically replace a private JSON configuration file."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self._lock = threading.RLock()

    def _check_parent(self, *, create: bool) -> bool:
        parent = self.path.parent
        try:
            info = parent.lstat()
        except FileNotFoundError:
            if not create:
                return False
            try:
                parent.mkdir(parents=True, mode=0o700)
            except FileExistsError:
                pass
            except OSError as exc:
                raise MCPConfigError(f"Could not create the MCP configuration directory: {exc}") from exc
            try:
                info = parent.lstat()
            except OSError as exc:
                raise MCPConfigError(f"Could not inspect the MCP configuration directory: {exc}") from exc

        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise MCPConfigError("The MCP configuration directory must be a real directory, not a symbolic link.")
        return True

    def _check_file(self, *, missing_ok: bool) -> os.stat_result | None:
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            if missing_ok:
                return None
            raise MCPConfigError("The MCP configuration file does not exist.")
        except OSError as exc:
            raise MCPConfigError(f"Could not inspect the MCP configuration file: {exc}") from exc

        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise MCPConfigError("The MCP configuration path must be a regular file, not a symbolic link.")
        if info.st_size > MAX_CONFIG_BYTES:
            raise MCPConfigError("The MCP configuration file exceeds the 4 MiB safety limit.")
        return info

    @staticmethod
    def _empty_config() -> dict[str, Any]:
        return {"schema_version": SCHEMA_VERSION, "servers": []}

    def load(self) -> dict[str, Any]:
        with self._lock:
            if not self._check_parent(create=False):
                return self._empty_config()
            info = self._check_file(missing_ok=True)
            if info is None:
                return self._empty_config()
            try:
                raw = self.path.read_text(encoding="utf-8")
                data = json.loads(raw)
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise MCPConfigError(f"Could not read MCP configuration: {exc}") from exc

            if not isinstance(data, dict):
                raise MCPConfigError("MCP configuration must contain a JSON object.")
            servers = data.get("servers", [])
            if not isinstance(servers, list) or any(not isinstance(item, dict) for item in servers):
                raise MCPConfigError("MCP configuration must contain a list of server objects.")
            if len(servers) > MAX_SERVERS:
                raise MCPConfigError(f"MCP configuration cannot contain more than {MAX_SERVERS} servers.")
            data["schema_version"] = SCHEMA_VERSION
            data["servers"] = servers
            return data

    def save(self, data: Mapping[str, Any]) -> None:
        if not isinstance(data, Mapping):
            raise MCPConfigError("MCP configuration must be an object.")
        servers = data.get("servers")
        if not isinstance(servers, list) or any(not isinstance(item, dict) for item in servers):
            raise MCPConfigError("MCP configuration must contain a list of server objects.")
        if len(servers) > MAX_SERVERS:
            raise MCPConfigError(f"MCP configuration cannot contain more than {MAX_SERVERS} servers.")

        output = dict(data)
        output["schema_version"] = SCHEMA_VERSION
        try:
            encoded = (json.dumps(output, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise MCPConfigError(f"MCP configuration contains a value that cannot be saved: {exc}") from exc
        if len(encoded) > MAX_CONFIG_BYTES:
            raise MCPConfigError("MCP configuration exceeds the 4 MiB safety limit.")

        with self._lock:
            self._check_parent(create=True)
            self._check_file(missing_ok=True)
            temporary = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            mode = 0o600 if os.name != "nt" else 0o666
            descriptor = None
            try:
                descriptor = os.open(str(temporary), flags, mode)
                with os.fdopen(descriptor, "wb") as stream:
                    descriptor = None
                    stream.write(encoded)
                    stream.flush()
                    os.fsync(stream.fileno())
                if os.name != "nt":
                    os.chmod(temporary, 0o600)
                self._check_parent(create=False)
                os.replace(temporary, self.path)
                self._check_file(missing_ok=False)
            except OSError as exc:
                raise MCPConfigError(f"Could not safely save MCP configuration: {exc}") from exc
            finally:
                if descriptor is not None:
                    os.close(descriptor)
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass


class MCPServerValidator:
    """Normalize MCP definitions without executing or contacting them."""

    @staticmethod
    def _string(value: Any, field: str, limit: int, *, required: bool = False) -> str:
        if not isinstance(value, str):
            raise MCPConfigError(f"{field} must be a string.")
        if "\x00" in value:
            raise MCPConfigError(f"{field} cannot contain a NUL character.")
        result = value.strip()
        if required and not result:
            raise MCPConfigError(f"{field} is required.")
        if len(result) > limit:
            raise MCPConfigError(f"{field} cannot exceed {limit} characters.")
        return result

    @classmethod
    def _string_map(
        cls,
        value: Any,
        field: str,
        *,
        key_pattern: re.Pattern[str],
        max_entries: int,
        max_value_length: int,
    ) -> dict[str, str]:
        if not isinstance(value, Mapping):
            raise MCPConfigError(f"{field} must be an object.")
        if len(value) > max_entries:
            raise MCPConfigError(f"{field} cannot contain more than {max_entries} entries.")
        result: dict[str, str] = {}
        for raw_key, raw_value in value.items():
            key = cls._string(raw_key, f"{field} key", 256, required=True)
            item = cls._string(raw_value, f"{field} value", max_value_length)
            if not key_pattern.fullmatch(key):
                raise MCPConfigError(f"{field} contains an invalid key: {key!r}.")
            if "\r" in item or "\n" in item:
                raise MCPConfigError(f"{field} values cannot contain line breaks.")
            result[key] = item
        return result

    @classmethod
    def normalize(
        cls,
        payload: Mapping[str, Any],
        existing: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise MCPConfigError("MCP server definition must be an object.")

        merged = dict(existing or {})
        merged.update(payload)

        name = cls._string(merged.get("name"), "Server name", 100, required=True)
        transport = cls._string(merged.get("transport", "stdio"), "Transport", 16).lower()
        if transport not in {"stdio", "http"}:
            raise MCPConfigError("Transport must be either 'stdio' or 'http'.")

        enabled = merged.get("enabled", True)
        if not isinstance(enabled, bool):
            raise MCPConfigError("Enabled must be a boolean.")

        raw_id = merged.get("id") or (existing or {}).get("id") or name
        server_id = _ID_PATTERN.sub("-", str(raw_id).strip().lower()).strip("-_")[:64]
        if not server_id:
            server_id = uuid.uuid4().hex[:12]

        record: dict[str, Any] = {
            "id": server_id,
            "name": name,
            "transport": transport,
            "enabled": enabled,
        }

        if transport == "stdio":
            command = cls._string(merged.get("command", ""), "Command", 500, required=True)
            raw_args = merged.get("args", [])
            if not isinstance(raw_args, list):
                raise MCPConfigError("Arguments must be a list of strings.")
            if len(raw_args) > MAX_ARGUMENTS:
                raise MCPConfigError(f"Arguments cannot contain more than {MAX_ARGUMENTS} items.")
            args = [
                cls._string(value, "Argument", MAX_ARGUMENT_LENGTH)
                for value in raw_args
            ]
            cwd = cls._string(merged.get("cwd", ""), "Working directory", 1_024)
            env = cls._string_map(
                merged.get("env", {}),
                "Environment variables",
                key_pattern=_ENV_KEY_PATTERN,
                max_entries=MAX_ENV_ENTRIES,
                max_value_length=MAX_ENV_VALUE_LENGTH,
            )
            record.update({"command": command, "args": args, "cwd": cwd, "env": env})
            return record

        url = cls._string(merged.get("url", ""), "MCP endpoint URL", 2_000, required=True)
        if any(character.isspace() for character in url):
            raise MCPConfigError("The MCP endpoint URL cannot contain whitespace.")
        try:
            parsed = urlsplit(url)
            hostname = parsed.hostname
            parsed_port = parsed.port
        except ValueError as exc:
            raise MCPConfigError("The MCP endpoint URL contains an invalid host or port.") from exc
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or not hostname:
            raise MCPConfigError("Enter a valid http:// or https:// MCP endpoint URL.")
        if parsed.username is not None or parsed.password is not None:
            raise MCPConfigError("Do not put credentials in the MCP URL. Store them in HTTP headers instead.")
        if parsed.fragment:
            raise MCPConfigError("The MCP endpoint URL cannot contain a fragment.")
        if parsed_port is not None and not 1 <= parsed_port <= 65_535:
            raise MCPConfigError("The MCP endpoint URL contains an invalid port.")

        headers = cls._string_map(
            merged.get("headers", {}),
            "HTTP headers",
            key_pattern=_HEADER_KEY_PATTERN,
            max_entries=MAX_HEADERS,
            max_value_length=MAX_HEADER_VALUE_LENGTH,
        )
        sensitive_query = any(
            _SENSITIVE_QUERY_PATTERN.search(key)
            for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
        )
        is_loopback = hostname.casefold() in _LOOPBACK_HOSTS
        if parsed.scheme == "http" and not is_loopback and (headers or sensitive_query):
            raise MCPConfigError(
                "Credentials and token-like query parameters require HTTPS for remote MCP endpoints. "
                "Plain HTTP is allowed only for loopback endpoints."
            )

        record.update({"url": url, "headers": headers})
        return record


def public_server_record(server: Mapping[str, Any]) -> dict[str, Any]:
    """Return UI-safe metadata only; never expose commands, arguments, URLs, or secrets."""
    transport = server.get("transport")
    result: dict[str, Any] = {
        "id": str(server.get("id", "")),
        "name": str(server.get("name", "")),
        "transport": transport,
        "enabled": bool(server.get("enabled", True)),
        "has_env": bool(server.get("env")) if transport == "stdio" else False,
        "has_headers": bool(server.get("headers")) if transport == "http" else False,
    }
    if transport == "stdio":
        result["has_working_directory"] = bool(server.get("cwd"))
    elif transport == "http":
        try:
            result["endpoint_host"] = urlsplit(str(server.get("url", ""))).hostname or ""
        except ValueError:
            result["endpoint_host"] = ""
    return result


class MCPConfigService:
    """Application operations over the private MCP configuration repository."""

    def __init__(self, repository: MCPConfigRepository):
        self.repository = repository
        self._lock = threading.RLock()

    def list_servers(self) -> list[dict[str, Any]]:
        with self._lock:
            config = self.repository.load()
            return [public_server_record(server) for server in config["servers"]]

    def create_server(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            config = self.repository.load()
            record = MCPServerValidator.normalize(payload)
            if any(item.get("id") == record["id"] for item in config["servers"]):
                raise MCPConfigConflictError("An MCP server with that ID already exists.")
            config["servers"].append(record)
            self.repository.save(config)
            return public_server_record(record)

    def update_server(self, server_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            config = self.repository.load()
            for index, existing in enumerate(config["servers"]):
                if existing.get("id") != server_id:
                    continue
                candidate = dict(payload)
                if "id" in candidate and str(candidate["id"]) != server_id:
                    raise MCPConfigConflictError("An MCP server ID cannot be changed.")
                candidate["id"] = server_id
                record = MCPServerValidator.normalize(candidate, existing)
                config["servers"][index] = record
                self.repository.save(config)
                return public_server_record(record)
            raise KeyError("MCP server not found.")

    def delete_server(self, server_id: str) -> None:
        with self._lock:
            config = self.repository.load()
            remaining = [item for item in config["servers"] if item.get("id") != server_id]
            if len(remaining) == len(config["servers"]):
                raise KeyError("MCP server not found.")
            config["servers"] = remaining
            self.repository.save(config)
