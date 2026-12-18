"""Safe MCP configuration persistence and application services.

This module deliberately does not start, probe, or execute MCP servers. Process
supervision and tool-call permission enforcement are separate trust boundaries.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import stat
import sys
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
MAX_DISABLED_TOOLS = 256
MAX_TOOL_NAME_LENGTH = 160

_LOOPBACK_HOSTS = {"localhost"}
_PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(value)
    for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)
_RESERVED_HTTP_HEADERS = {
    "host", "content-length", "transfer-encoding", "connection",
    "proxy-authorization", "proxy-connection", "accept", "content-type",
    "mcp-protocol-version", "mcp-method", "mcp-name", "mcp-session-id",
    "last-event-id", "origin",
}
_ID_PATTERN = re.compile(r"[^a-zA-Z0-9_-]+")
_ENV_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_HEADER_KEY_PATTERN = re.compile(r"^[!#$%&'*+.^_\x60|~0-9A-Za-z-]+$")
_SENSITIVE_QUERY_PATTERN = re.compile(
    r"(?:token|secret|password|credential|authorization|api[-_]?key|access[-_]?key|auth)",
    re.IGNORECASE,
)
_SENSITIVE_ARGUMENT_PATTERN = re.compile(
    r"(?i)(?:--?)(?:api[-_]?key|access[-_]?token|auth(?:orization)?|token|secret|password|passwd)(?:=|$)|(?:authorization\s*[:=])|\b(?:Bearer|Basic)\s+[^\s,;]+",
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
            if any("env" in server or "headers" in server for server in servers):
                raise MCPConfigError(
                    "Plaintext MCP credentials were found in the configuration file. "
                    "They must be moved into the operating-system credential store before use."
                )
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
        if any("env" in server or "headers" in server for server in servers):
            raise MCPConfigError("Plaintext MCP credentials cannot be saved in the configuration file.")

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
        integration_role = merged.get("integration_role")
        if integration_role not in {None, "memory", "workspace"}:
            raise MCPConfigError("MCP integration role must be memory or workspace.")
        if integration_role is not None and transport != "stdio":
            raise MCPConfigError("First-party AI Workspace integrations must use local stdio transport.")

        enabled = merged.get("enabled", True)
        if not isinstance(enabled, bool):
            raise MCPConfigError("Enabled must be a boolean.")

        raw_disabled_tools = merged.get("disabled_tools", [])
        if not isinstance(raw_disabled_tools, list):
            raise MCPConfigError("Disabled tools must be a list of tool names.")
        if len(raw_disabled_tools) > MAX_DISABLED_TOOLS:
            raise MCPConfigError(f"Disabled tools cannot contain more than {MAX_DISABLED_TOOLS} names.")
        disabled_tools: list[str] = []
        for tool_name in raw_disabled_tools:
            if not isinstance(tool_name, str):
                raise MCPConfigError("Disabled tool names must be strings.")
            if (
                not tool_name
                or tool_name != tool_name.strip()
                or len(tool_name) > MAX_TOOL_NAME_LENGTH
                or any(character in tool_name for character in ("\x00", "\r", "\n"))
            ):
                raise MCPConfigError(
                    f"Disabled tool names must be non-empty, trimmed strings of at most {MAX_TOOL_NAME_LENGTH} characters."
                )
            if tool_name in disabled_tools:
                raise MCPConfigError("Disabled tool names cannot contain duplicates.")
            disabled_tools.append(tool_name)

        raw_allowed_tools = merged.get("allowed_tools", [])
        if not isinstance(raw_allowed_tools, list):
            raise MCPConfigError("Allowed tools must be a list of tool names.")
        if len(raw_allowed_tools) > MAX_DISABLED_TOOLS:
            raise MCPConfigError(f"Allowed tools cannot contain more than {MAX_DISABLED_TOOLS} names.")
        allowed_tools: list[str] = []
        for tool_name in raw_allowed_tools:
            if not isinstance(tool_name, str):
                raise MCPConfigError("Allowed tool names must be strings.")
            if (
                not tool_name
                or tool_name != tool_name.strip()
                or len(tool_name) > MAX_TOOL_NAME_LENGTH
                or any(character in tool_name for character in ("\x00", "\r", "\n"))
            ):
                raise MCPConfigError(
                    f"Allowed tool names must be non-empty, trimmed strings of at most {MAX_TOOL_NAME_LENGTH} characters."
                )
            if tool_name in allowed_tools:
                raise MCPConfigError("Allowed tool names cannot contain duplicates.")
            allowed_tools.append(tool_name)

        approval_mode = merged.get("approval_mode", "per_tool")
        if not isinstance(approval_mode, str) or approval_mode not in {"per_tool", "allow_all", "ask_each_call"}:
            raise MCPConfigError("MCP approval mode must be per-tool, allow-all, or ask-each-call.")

        raw_tool_approvals = merged.get("tool_approvals", {})
        if not isinstance(raw_tool_approvals, Mapping) or len(raw_tool_approvals) > MAX_DISABLED_TOOLS:
            raise MCPConfigError("Per-tool approvals must be an object containing at most 256 tool names.")
        tool_approvals: dict[str, str] = {}
        for tool_name, approval in raw_tool_approvals.items():
            if (
                not isinstance(tool_name, str)
                or not tool_name
                or tool_name != tool_name.strip()
                or len(tool_name) > MAX_TOOL_NAME_LENGTH
                or any(character in tool_name for character in ("\\x00", "\\r", "\\n"))
                or not isinstance(approval, str)
                or approval not in {"off", "allow", "ask"}
            ):
                raise MCPConfigError("Per-tool approvals contain an invalid tool name or approval value.")
            tool_approvals[tool_name] = approval

        raw_id = merged.get("id") or (existing or {}).get("id") or name
        server_id = _ID_PATTERN.sub("-", str(raw_id).strip().lower()).strip("-_")[:64]
        if not server_id:
            server_id = uuid.uuid4().hex[:12]

        record: dict[str, Any] = {
            "id": server_id,
            "name": name,
            "transport": transport,
            "enabled": enabled,
            "disabled_tools": disabled_tools,
            "allowed_tools": allowed_tools,
            "approval_mode": approval_mode,
            "tool_approvals": tool_approvals,
        }
        if integration_role is not None:
            record["integration_role"] = integration_role

        if transport == "stdio":
            if "allow_private_network" in payload:
                raise MCPConfigError("Private-network access is only applicable to remote HTTP MCP servers.")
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
            if any(_SENSITIVE_ARGUMENT_PATTERN.search(argument) for argument in args):
                raise MCPConfigError(
                    "Credential-like command arguments cannot be stored in the MCP configuration file. "
                    "Use environment variables for local MCP credentials instead."
                )
            cwd = cls._string(merged.get("cwd", ""), "Working directory", 1_024)
            if "headers" in payload:
                raise MCPConfigError("HTTP headers can only be configured for HTTP MCP servers.")
            record.update({"command": command, "args": args, "cwd": cwd})
            if "env" in merged:
                record["_secret_env"] = cls._string_map(
                    merged["env"],
                    "Environment variables",
                    key_pattern=_ENV_KEY_PATTERN,
                    max_entries=MAX_ENV_ENTRIES,
                    max_value_length=MAX_ENV_VALUE_LENGTH,
                )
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
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or not hostname
            or parsed.fragment
            or "%" in hostname
        ):
            raise MCPConfigError("Enter a valid http:// or https:// MCP endpoint URL.")
        if parsed.username is not None or parsed.password is not None:
            raise MCPConfigError("Do not put credentials in the MCP URL. Store them in HTTP headers instead.")
        if parsed.fragment:
            raise MCPConfigError("The MCP endpoint URL cannot contain a fragment.")
        if parsed_port is not None and not 1 <= parsed_port <= 65_535:
            raise MCPConfigError("The MCP endpoint URL contains an invalid port.")

        if "env" in payload:
            raise MCPConfigError("Environment variables can only be configured for local stdio MCP servers.")
        sensitive_query = any(
            _SENSITIVE_QUERY_PATTERN.search(key)
            for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
        )
        if sensitive_query:
            raise MCPConfigError(
                "Token-like query parameters cannot be stored in MCP endpoint URLs. "
                "Use an HTTP header so the credential can be kept in the operating-system credential store."
            )

        allow_private_network = merged.get("allow_private_network", False)
        if not isinstance(allow_private_network, bool):
            raise MCPConfigError("Allow private network must be a boolean.")

        try:
            literal_address = ipaddress.ip_address(hostname.split("%", 1)[0])
        except ValueError:
            literal_address = None
        is_loopback = hostname.casefold() in _LOOPBACK_HOSTS or (
            literal_address is not None and literal_address.is_loopback
        )
        if literal_address is not None and (
            literal_address.is_multicast
            or literal_address.is_link_local
            or literal_address.is_unspecified
            or literal_address.is_reserved
        ):
            raise MCPConfigError(
                "This IP address is reserved or special-purpose and cannot be used as an MCP endpoint."
            )

        if parsed.scheme == "http" and not is_loopback:
            raise MCPConfigError(
                "Remote MCP endpoints must use HTTPS. Plain HTTP is allowed only for loopback endpoints."
            )
        if literal_address is not None and not is_loopback and not literal_address.is_global:
            if not allow_private_network or not any(
                literal_address.version == network.version and literal_address in network
                for network in _PRIVATE_NETWORKS
            ):
                raise MCPConfigError(
                    "This IP address is not globally routable. Enable private-network access only for a trusted LAN MCP server."
                )
        record["url"] = url
        if "headers" in merged:
            headers = cls._string_map(
                merged["headers"],
                "HTTP headers",
                key_pattern=_HEADER_KEY_PATTERN,
                max_entries=MAX_HEADERS,
                max_value_length=MAX_HEADER_VALUE_LENGTH,
            )
            reserved = sorted(
                key for key in headers
                if key.casefold() in _RESERVED_HTTP_HEADERS
            )
            if reserved:
                raise MCPConfigError(
                    "These HTTP headers are managed by the MCP transport and cannot be overridden: "
                    + ", ".join(reserved)
                )
            seen_header_names: set[str] = set()
            for header_name, header_value in headers.items():
                folded_name = header_name.casefold()
                if folded_name in seen_header_names:
                    raise MCPConfigError("HTTP header names must be unique regardless of capitalization.")
                if (
                    not header_value.isascii()
                    or any(ord(character) < 0x20 or ord(character) == 0x7F for character in header_value)
                ):
                    raise MCPConfigError("HTTP header values must contain safe ASCII characters only.")
                seen_header_names.add(folded_name)
            record["_secret_headers"] = headers
        record["allow_private_network"] = allow_private_network
        return record


def public_server_record(server: Mapping[str, Any]) -> dict[str, Any]:
    """Return UI-safe metadata only; never expose commands, arguments, URLs, or secrets."""
    transport = server.get("transport")
    credential_refs = server.get("credential_refs", {})
    if not isinstance(credential_refs, Mapping):
        credential_refs = {}
    env_refs = credential_refs.get("env", {})
    header_refs = credential_refs.get("headers", {})
    result: dict[str, Any] = {
        "id": str(server.get("id", "")),
        "name": str(server.get("name", "")),
        "transport": transport,
        "integration_role": server.get("integration_role") if server.get("integration_role") in {"memory", "workspace"} else None,
        "enabled": bool(server.get("enabled", True)),
        "allow_private_network": bool(server.get("allow_private_network", False)),
        "disabled_tools": [
            name for name in server.get("disabled_tools", [])
            if isinstance(name, str) and name and len(name) <= MAX_TOOL_NAME_LENGTH
        ] if isinstance(server.get("disabled_tools", []), list) else [],
        "allowed_tools": [
            name for name in server.get("allowed_tools", [])
            if isinstance(name, str) and name and len(name) <= MAX_TOOL_NAME_LENGTH
        ] if isinstance(server.get("allowed_tools", []), list) else [],
        "approval_mode": server.get("approval_mode", "per_tool")
            if isinstance(server.get("approval_mode", "per_tool"), str)
            and server.get("approval_mode", "per_tool") in {"per_tool", "allow_all", "ask_each_call"}
            else "per_tool",
        "tool_approvals": {
            name: approval for name, approval in server.get("tool_approvals", {}).items()
            if isinstance(name, str) and name and len(name) <= MAX_TOOL_NAME_LENGTH
            and approval in {"off", "allow", "ask"}
        } if isinstance(server.get("tool_approvals", {}), Mapping) else {},
        "has_env": bool(env_refs) if transport == "stdio" and isinstance(env_refs, Mapping) else False,
        "has_headers": bool(header_refs) if transport == "http" and isinstance(header_refs, Mapping) else False,
    }
    if transport == "stdio":
        result["has_working_directory"] = bool(server.get("cwd"))
    elif transport == "http":
        try:
            result["endpoint_host"] = urlsplit(str(server.get("url", ""))).hostname or ""
        except ValueError:
            result["endpoint_host"] = ""
    return result


class CredentialStoreError(MCPConfigError):
    """The native operating-system credential store is unavailable or failed."""


class OSKeyringCredentialStore:
    """Use native OS credential stores only; reject null and third-party backends."""

    SERVICE_NAME = "LocalAIWorkspace.MCP"
    _ALLOWED_BACKENDS = {
        "win32": {("keyring.backends.Windows", "WinVaultKeyring")},
        "darwin": {("keyring.backends.macOS", "Keyring")},
        "linux": {
            ("keyring.backends.SecretService", "Keyring"),
            ("keyring.backends.libsecret", "Keyring"),
        },
    }

    def __init__(self, *, keyring_module: Any | None = None, platform: str | None = None):
        self._keyring_module = keyring_module
        self._platform = platform or sys.platform
        self._lock = threading.RLock()

    def _keyring(self) -> Any:
        with self._lock:
            if self._keyring_module is None:
                try:
                    import keyring
                except Exception as exc:
                    raise CredentialStoreError(
                        "Secure MCP credentials require the Python keyring package and a supported OS credential store."
                    ) from exc
                self._keyring_module = keyring

            try:
                backend = self._keyring_module.get_keyring()
                identity = (type(backend).__module__, type(backend).__name__)
                allowed = self._ALLOWED_BACKENDS.get(self._platform, set())
                priority = getattr(backend, "priority", 0)
                if identity not in allowed or not isinstance(priority, (int, float)) or priority < 1:
                    raise CredentialStoreError(
                        "No supported native credential store is available. Configure Windows Credential Manager, "
                        "macOS Keychain, or Linux Secret Service. Insecure or third-party fallback stores are refused."
                    )
            except CredentialStoreError:
                raise
            except Exception as exc:
                raise CredentialStoreError(
                    "The operating-system credential store could not be opened or is locked."
                ) from exc
            return self._keyring_module

    def set_secret(self, reference: str, value: str) -> None:
        try:
            self._keyring().set_password(self.SERVICE_NAME, reference, value)
        except CredentialStoreError:
            raise
        except Exception as exc:
            raise CredentialStoreError("The operating-system credential store could not save an MCP credential.") from exc

    def get_secret(self, reference: str) -> str | None:
        try:
            return self._keyring().get_password(self.SERVICE_NAME, reference)
        except CredentialStoreError:
            raise
        except Exception as exc:
            raise CredentialStoreError("The operating-system credential store could not read an MCP credential.") from exc

    def delete_secret(self, reference: str) -> None:
        try:
            keyring = self._keyring()
            try:
                keyring.delete_password(self.SERVICE_NAME, reference)
            except Exception as exc:
                # Treat an already-absent credential as successfully removed.
                if keyring.get_password(self.SERVICE_NAME, reference) is None:
                    return
                raise exc
        except CredentialStoreError:
            raise
        except Exception as exc:
            raise CredentialStoreError("The operating-system credential store could not delete an MCP credential.") from exc


class MCPConfigService:
    """Application operations over private MCP configuration and OS credentials."""

    def __init__(self, repository: MCPConfigRepository, credential_store: Any | None = None):
        self.repository = repository
        self.credential_store = credential_store or OSKeyringCredentialStore()
        self._lock = threading.RLock()

    @staticmethod
    def _references(record: Mapping[str, Any]) -> dict[str, dict[str, str]]:
        raw = record.get("credential_refs", {})
        if not isinstance(raw, Mapping):
            return {}
        result: dict[str, dict[str, str]] = {}
        for kind in ("env", "headers"):
            values = raw.get(kind, {})
            if isinstance(values, Mapping):
                result[kind] = {
                    str(key): str(reference)
                    for key, reference in values.items()
                    if isinstance(key, str) and isinstance(reference, str) and reference
                }
        return result

    def _write_secret_map(self, values: Mapping[str, str]) -> dict[str, str]:
        references: dict[str, str] = {}
        written: list[str] = []
        try:
            for key, value in values.items():
                reference = uuid.uuid4().hex
                self.credential_store.set_secret(reference, value)
                references[key] = reference
                written.append(reference)
            return references
        except Exception as exc:
            for reference in written:
                try:
                    self.credential_store.delete_secret(reference)
                except Exception:
                    pass
            if isinstance(exc, MCPConfigError):
                raise
            raise CredentialStoreError("The operating-system credential store could not save MCP credentials.") from exc

    def _delete_secret_maps(self, refs: Mapping[str, Mapping[str, str]]) -> bool:
        pending = False
        for values in refs.values():
            for reference in values.values():
                try:
                    self.credential_store.delete_secret(reference)
                except Exception:
                    pending = True
        return pending

    @staticmethod
    def _all_reference_ids(refs: Mapping[str, Mapping[str, str]]) -> set[str]:
        return {reference for values in refs.values() for reference in values.values()}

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

            secret_values = {
                "env": record.pop("_secret_env", {}),
                "headers": record.pop("_secret_headers", {}),
            }
            new_refs: dict[str, dict[str, str]] = {}
            try:
                for kind, values in secret_values.items():
                    if values:
                        new_refs[kind] = self._write_secret_map(values)
                record["credential_refs"] = new_refs
                config["servers"].append(record)
                self.repository.save(config)
            except Exception:
                self._delete_secret_maps(new_refs)
                raise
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

                old_refs = self._references(existing)
                new_refs = {kind: dict(values) for kind, values in old_refs.items()}
                secret_values = {
                    "env": record.pop("_secret_env", None),
                    "headers": record.pop("_secret_headers", None),
                }
                created_refs: dict[str, dict[str, str]] = {}
                try:
                    for kind, values in secret_values.items():
                        if values is not None:
                            created_refs[kind] = self._write_secret_map(values)
                            new_refs[kind] = created_refs[kind]

                    if record.get("transport") == "stdio":
                        new_refs.pop("headers", None)
                    else:
                        new_refs.pop("env", None)

                    record["credential_refs"] = new_refs
                    config["servers"][index] = record
                    self.repository.save(config)
                except Exception:
                    self._delete_secret_maps(created_refs)
                    raise

                removed = self._all_reference_ids(old_refs) - self._all_reference_ids(new_refs)
                if removed:
                    self._delete_secret_maps({"removed": {reference: reference for reference in removed}})
                return public_server_record(record)
            raise KeyError("MCP server not found.")

    def get_credentials(self, server_id: str) -> dict[str, dict[str, str]]:
        """Resolve private credentials for a future, trusted process/runtime service."""
        with self._lock:
            config = self.repository.load()
            record = next((item for item in config["servers"] if item.get("id") == server_id), None)
            if record is None:
                raise KeyError("MCP server not found.")
            refs = self._references(record)
            result: dict[str, dict[str, str]] = {"env": {}, "headers": {}}
            for kind, values in refs.items():
                for key, reference in values.items():
                    secret = self.credential_store.get_secret(reference)
                    if secret is None:
                        raise CredentialStoreError(
                            "A saved MCP credential is missing from the operating-system credential store. Re-enter it."
                        )
                    result[kind][key] = secret
            return result

    def delete_server(self, server_id: str) -> bool:
        """Delete a definition; return True when credential cleanup remains pending."""
        with self._lock:
            config = self.repository.load()
            remaining = [item for item in config["servers"] if item.get("id") != server_id]
            if len(remaining) == len(config["servers"]):
                raise KeyError("MCP server not found.")
            existing = next(item for item in config["servers"] if item.get("id") == server_id)
            old_refs = self._references(existing)
            config["servers"] = remaining
            self.repository.save(config)
            return self._delete_secret_maps(old_refs)

