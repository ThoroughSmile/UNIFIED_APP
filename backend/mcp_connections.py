"""Own retained stdio MCP connections independently of chat/request lifetimes.

Remote Streamable HTTP discovery remains request-scoped. Local stdio sessions
retain their supervised child process until explicit disconnect, configuration
change, health failure, or application shutdown.
"""
from __future__ import annotations

import hashlib
import json
import stat
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp_discovery import _redact_value, _secret_values
from mcp_policy import MCPToolPolicy, MCPToolPolicyError
from mcp_schema import MCPToolSchemaError, validate_tool_arguments

from mcp_stdio import (
    MCPDiscoveryResult,
    MCPStdioConnection,
    MCPStdioProbe,
    MCPStdioProbeError,
    MCPStdioServerDisabledError,
    MCPStdioServerNotFoundError,
    MCPStdioTransportError,
)


MAX_TOOL_ARGUMENT_BYTES = 256 * 1024
MAX_TOOL_RESULT_BYTES = 512 * 1024
MCP_TOOL_CALL_TIMEOUT = 60.0
MCP_READ_TOOL_CALL_TIMEOUT = 120.0
_WORKSPACE_SOURCE_SUFFIXES = frozenset({".mjs", ".js", ".cjs"})
_WORKSPACE_SOURCE_MANIFESTS = frozenset({"package.json", "package-lock.json"})
_WORKSPACE_SOURCE_IGNORED_DIRS = frozenset({
    ".git", "node_modules", "tests", "coverage", "dist", "build", ".cache",
    ".venv", "venv", "__pycache__", "data",
})
MAX_WORKSPACE_SOURCE_FILES = 2_000
MAX_WORKSPACE_SOURCE_FILE_BYTES = 4 * 1024 * 1024
MAX_WORKSPACE_SOURCE_TOTAL_BYTES = 32 * 1024 * 1024


class MCPConnectionRegistryError(RuntimeError):
    """The connection registry could not safely manage the requested server."""


@dataclass(frozen=True)
class MCPConnectionStatus:
    server_id: str
    connected: bool
    transport: str
    protocol_version: str | None = None
    protocol_era: str | None = None
    tool_count: int = 0
    connected_at: str | None = None
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "server_id": self.server_id,
            "connected": self.connected,
            "transport": self.transport,
            "protocol_version": self.protocol_version,
            "protocol_era": self.protocol_era,
            "tool_count": self.tool_count,
            "connected_at": self.connected_at,
            "reason": self.reason,
        }


@dataclass
class _ConnectionEntry:
    connection: MCPStdioConnection
    source_fingerprint: str | None = None


class MCPConnectionRegistry:
    """Own active local stdio sessions and expose safe lifecycle metadata."""

    def __init__(self, config_service: Any, stdio_probe: MCPStdioProbe):
        self.config_service = config_service
        self.stdio_probe = stdio_probe
        self._connections: dict[str, _ConnectionEntry] = {}
        self._lock = threading.RLock()
        self._server_locks: dict[str, Any] = {}

    def _server_operation_lock(self, server_id: str) -> Any:
        """Return a stable lock for one server without serializing other servers."""
        with self._lock:
            lock = self._server_locks.get(server_id)
            if lock is None:
                lock = threading.RLock()
                self._server_locks[server_id] = lock
            return lock


    @staticmethod
    def _workspace_source_fingerprint(server: dict[str, Any]) -> str | None:
        """Fingerprint executable files for a first-party Workspace MCP.

        Stdio servers keep imported code in a child process. Replacing files
        on disk does not update that process, so it must not be reused after
        its source tree changes.
        """
        if server.get("integration_role") != "workspace":
            return None
        cwd = server.get("cwd")
        if not isinstance(cwd, str) or not cwd.strip():
            raise MCPConnectionRegistryError(
                "Workspace MCP source location could not be verified."
            )
        root = Path(cwd).expanduser()
        try:
            root_info = root.stat()
        except OSError as error:
            raise MCPConnectionRegistryError(
                "Workspace MCP source location could not be accessed for version verification."
            ) from error
        if not stat.S_ISDIR(root_info.st_mode):
            raise MCPConnectionRegistryError(
                "Workspace MCP source location is not a directory."
            )

        digest = hashlib.sha256()
        pending = [root]
        source_files: list[Path] = []
        total_bytes = 0
        while pending:
            directory = pending.pop()
            try:
                entries = sorted(directory.iterdir(), key=lambda item: item.name.casefold())
            except OSError as error:
                raise MCPConnectionRegistryError(
                    "Workspace MCP source files could not be enumerated for version verification."
                ) from error
            for candidate in entries:
                try:
                    info = candidate.lstat()
                except OSError as error:
                    raise MCPConnectionRegistryError(
                        "Workspace MCP source files changed or became inaccessible during version verification."
                    ) from error
                if stat.S_ISLNK(info.st_mode):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    if candidate.name.casefold() not in _WORKSPACE_SOURCE_IGNORED_DIRS:
                        pending.append(candidate)
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                if (
                    candidate.suffix.casefold() not in _WORKSPACE_SOURCE_SUFFIXES
                    and candidate.name.casefold() not in _WORKSPACE_SOURCE_MANIFESTS
                ):
                    continue
                if info.st_size > MAX_WORKSPACE_SOURCE_FILE_BYTES:
                    raise MCPConnectionRegistryError(
                        f"Workspace MCP source file '{candidate.name}' exceeds the 4 MiB verification limit."
                    )
                total_bytes += info.st_size
                if total_bytes > MAX_WORKSPACE_SOURCE_TOTAL_BYTES:
                    raise MCPConnectionRegistryError(
                        "Workspace MCP source exceeds the 32 MiB verification limit."
                    )
                source_files.append(candidate)
                if len(source_files) > MAX_WORKSPACE_SOURCE_FILES:
                    raise MCPConnectionRegistryError(
                        "Workspace MCP source contains too many files to verify safely."
                    )
        if not source_files:
            raise MCPConnectionRegistryError(
                "No executable Workspace MCP source files were found at its configured location."
            )

        for candidate in sorted(
            source_files,
            key=lambda item: item.relative_to(root).as_posix().casefold(),
        ):
            relative = candidate.relative_to(root).as_posix()
            try:
                content = candidate.read_bytes()
            except OSError as error:
                raise MCPConnectionRegistryError(
                    "Workspace MCP source files could not be read for version verification."
                ) from error
            digest.update(relative.encode("utf-8"))
            digest.update(b"|")
            digest.update(len(content).to_bytes(8, "big"))
            digest.update(content)
        return digest.hexdigest()

    def _load_server(self, server_id: str) -> dict[str, Any]:
        try:
            config = self.config_service.repository.load()
        except Exception as error:
            raise MCPConnectionRegistryError(
                "The MCP configuration could not be read; connection state cannot be trusted."
            ) from error
        servers = config.get("servers") if isinstance(config, dict) else None
        if not isinstance(servers, list):
            raise MCPConnectionRegistryError("The MCP configuration has an invalid server list.")
        server = next(
            (
                item for item in servers
                if isinstance(item, dict) and item.get("id") == server_id
            ),
            None,
        )
        if server is None:
            raise MCPStdioServerNotFoundError("The configured MCP server no longer exists.")
        return dict(server)

    @staticmethod
    def _status(
        server_id: str,
        connection: MCPStdioConnection | None,
        *,
        reason: str | None = None,
        transport: str = "stdio",
    ) -> MCPConnectionStatus:
        if connection is None:
            return MCPConnectionStatus(
                server_id=server_id,
                connected=False,
                transport=transport,
                reason=reason,
            )
        return MCPConnectionStatus(
            server_id=server_id,
            connected=True,
            transport="stdio",
            protocol_version=connection.protocol_version,
            protocol_era=connection.protocol_era,
            tool_count=len(connection.tools),
            connected_at=connection.connected_at,
            reason=reason,
        )

    def connect(self, server_id: str) -> MCPConnectionStatus:
        """Connect once; repeated connect requests reuse a healthy current session."""
        if not isinstance(server_id, str) or not server_id.strip():
            raise MCPConnectionRegistryError("The MCP server ID is invalid.")
        with self._server_operation_lock(server_id):
            current = self._load_server(server_id)
            source_fingerprint = self._workspace_source_fingerprint(current)
            transport = current.get("transport")
            if current.get("enabled") is not True:
                raise MCPStdioServerDisabledError("The MCP server is disabled.")
            if transport != "stdio":
                raise MCPStdioTransportError(
                    "Persistent connections are currently supported for local stdio servers only."
                )

            with self._lock:
                existing = self._connections.get(server_id)
            if existing:
                if (
                    existing.connection.is_running
                    and existing.connection.server_definition == current
                    and existing.source_fingerprint == source_fingerprint
                ):
                    return self._status(server_id, existing.connection)
                reason = (
                    "workspace_source_changed"
                    if existing.source_fingerprint != source_fingerprint
                    else "stale_connection"
                )
                self._close_entry(server_id, existing, reason=reason)

            connection = self.stdio_probe.open_connection(server_id)
            try:
                latest = self._load_server(server_id)
                if latest != current or latest.get("enabled") is not True:
                    raise MCPConnectionRegistryError(
                        "The MCP server configuration changed during connection setup; retry the connection."
                    )
                if self._workspace_source_fingerprint(latest) != source_fingerprint:
                    raise MCPConnectionRegistryError(
                        "Workspace MCP source changed during connection setup; discard this process and retry."
                    )
                if not connection.is_running:
                    raise MCPConnectionRegistryError(
                        "The MCP process exited during connection setup."
                    )
            except Exception:
                connection.close()
                raise
            entry = _ConnectionEntry(
                connection=connection,
                source_fingerprint=source_fingerprint,
            )
            with self._lock:
                self._connections[server_id] = entry
            return self._status(server_id, connection)

    def _close_entry(
        self,
        server_id: str,
        entry: _ConnectionEntry,
        *,
        reason: str | None = None,
    ) -> MCPConnectionStatus:
        """Close one entry without holding the registry-wide lock.

        Callers serialize this operation with the server-specific lifecycle
        lock. A slow request on this server may delay its close, but cannot
        block lifecycle operations for unrelated servers.
        """
        try:
            entry.connection.close()
        except Exception as error:
            raise MCPConnectionRegistryError(
                "The MCP process could not be cleanly stopped; inspect the local process state."
            ) from error
        with self._lock:
            if self._connections.get(server_id) is entry:
                self._connections.pop(server_id, None)
        return self._status(server_id, None, reason=reason)

    def _disconnect_with_reason(
        self,
        server_id: str,
        *,
        reason: str | None = None,
    ) -> MCPConnectionStatus:
        with self._server_operation_lock(server_id):
            with self._lock:
                entry = self._connections.get(server_id)
            if entry is None:
                return self._status(server_id, None, reason=reason)
            return self._close_entry(server_id, entry, reason=reason)

    def disconnect(self, server_id: str) -> MCPConnectionStatus:
        """Stop a retained session. Safe to repeat."""
        if not isinstance(server_id, str) or not server_id.strip():
            raise MCPConnectionRegistryError("The MCP server ID is invalid.")
        return self._disconnect_with_reason(server_id)

    def status(self, server_id: str) -> MCPConnectionStatus:
        """Report health and invalidate entries whose process or definition is stale."""
        with self._server_operation_lock(server_id):
            with self._lock:
                entry = self._connections.get(server_id)
            if entry is None:
                current = self._load_server(server_id)
                if current.get("enabled") is not True:
                    reason = "server_disabled"
                elif current.get("transport") != "stdio":
                    reason = "persistent_stdio_only"
                else:
                    reason = None
                return self._status(
                    server_id,
                    None,
                    reason=reason,
                    transport=str(current.get("transport") or "unknown"),
                )
            try:
                current = self._load_server(server_id)
            except MCPStdioServerNotFoundError:
                self._close_entry(server_id, entry, reason="server_removed")
                raise
            except MCPConnectionRegistryError:
                self._close_entry(server_id, entry, reason="configuration_unavailable")
                raise
            if current.get("enabled") is not True:
                return self._close_entry(server_id, entry, reason="server_disabled")
            if not entry.connection.is_running:
                reason = (
                    "process_exited"
                    if not entry.connection.managed.is_running
                    else "response_reader_stopped"
                )
                return self._close_entry(server_id, entry, reason=reason)
            if current != entry.connection.server_definition:
                return self._close_entry(server_id, entry, reason="configuration_changed")

            try:
                current_fingerprint = self._workspace_source_fingerprint(current)
            except MCPConnectionRegistryError:
                self._close_entry(server_id, entry, reason="source_verification_failed")
                raise
            if current_fingerprint != entry.source_fingerprint:
                self._close_entry(server_id, entry, reason="workspace_source_changed")
                try:
                    # The child has imported the old code; restart before the
                    # current tools are advertised to the model.
                    return self.connect(server_id)
                except Exception as error:
                    return self._status(
                        server_id,
                        None,
                        reason=f"workspace_source_restart_failed: {str(error)[:240]}",
                    )
            return self._status(server_id, entry.connection)

    def list_status(self) -> list[dict[str, Any]]:
        """Return status for configured servers without exposing command or URL details."""
        try:
            config = self.config_service.repository.load()
        except Exception as error:
            with self._lock:
                active_ids = list(self._connections)
            first_cleanup_error: Exception | None = None
            for server_id in active_ids:
                try:
                    self._disconnect_with_reason(
                        server_id,
                        reason="configuration_unavailable",
                    )
                except Exception as cleanup_error:
                    first_cleanup_error = first_cleanup_error or cleanup_error
            raise MCPConnectionRegistryError(
                "The MCP configuration could not be read; active-session cleanup was attempted."
            ) from (first_cleanup_error or error)
        servers = config.get("servers") if isinstance(config, dict) else None
        if not isinstance(servers, list):
            raise MCPConnectionRegistryError("The MCP configuration has an invalid server list.")
        server_ids = [
            item.get("id")
            for item in servers
            if isinstance(item, dict)
            and isinstance(item.get("id"), str)
        ]
        results: list[dict[str, Any]] = []
        for server_id in server_ids:
            try:
                results.append(self.status(server_id).as_dict())
            except MCPStdioServerNotFoundError:
                # Configuration changed between the list read and the status check.
                continue
        with self._lock:
            stale_ids = set(self._connections) - set(server_ids)
        for server_id in stale_ids:
            self._disconnect_with_reason(server_id, reason="server_removed")
        return results

    def discovery_result(self, server_id: str) -> MCPDiscoveryResult | None:
        """Return a validated cached inventory without starting a second child."""
        with self._server_operation_lock(server_id):
            current_server = self._load_server(server_id)
            if current_server.get("transport") != "stdio":
                raise MCPStdioTransportError(
                    "Tool invocation currently supports connected local stdio MCP servers only."
                )
            if current_server.get("enabled") is not True:
                raise MCPStdioServerDisabledError("The MCP server is disabled.")
            status = self.status(server_id)
            if not status.connected:
                return None
            with self._lock:
                entry = self._connections.get(server_id)
                if entry is None or not entry.connection.is_running:
                    return None
                connection = entry.connection
                return MCPDiscoveryResult(
                    server_id=connection.server_id,
                    protocol_version=connection.protocol_version,
                    tools=[dict(tool) for tool in connection.tools],
                    total_tools=connection.total_tools,
                    page_count=connection.page_count,
                    protocol_era=connection.protocol_era,
                )

    def call_tool(
        self,
        server_id: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        cancel_event: threading.Event | None = None,
        approved_for_call: bool = False,
    ) -> dict[str, Any]:
        """Invoke one explicitly approved tool on a healthy retained stdio session."""
        if not isinstance(arguments, dict):
            raise MCPConnectionRegistryError("MCP tool arguments must be a JSON object.")
        try:
            encoded_arguments = json.dumps(
                arguments,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
        except (TypeError, ValueError) as error:
            raise MCPConnectionRegistryError("MCP tool arguments must contain valid JSON values.") from error
        if len(encoded_arguments) > MAX_TOOL_ARGUMENT_BYTES:
            raise MCPConnectionRegistryError("MCP tool arguments exceed the 256 KiB safety limit.")

        # Serialize lifecycle changes and calls for this server only. The
        # registry-wide lock is used only for short map/config access and is
        # never held while waiting for a child request or process shutdown.
        with self._server_operation_lock(server_id):
            transport_server = self._load_server(server_id)
            if transport_server.get("transport") != "stdio":
                raise MCPStdioTransportError(
                    "Tool invocation currently supports connected local stdio MCP servers only."
                )
            if transport_server.get("enabled") is not True:
                raise MCPStdioServerDisabledError("The MCP server is disabled.")

            status = self.status(server_id)
            if not status.connected:
                raise MCPConnectionRegistryError(
                    "Connect this local stdio MCP server before invoking its tools."
                )
            with self._lock:
                entry = self._connections.get(server_id)
                if entry is None:
                    raise MCPConnectionRegistryError("The MCP connection is no longer available.")
                transport_server = self._load_server(server_id)
                if transport_server.get("transport") != "stdio":
                    raise MCPStdioTransportError(
                        "Tool invocation currently supports connected local stdio MCP servers only."
                    )
                if transport_server.get("enabled") is not True:
                    raise MCPStdioServerDisabledError("The MCP server is disabled.")
                current_server = self._load_server(server_id)
                MCPToolPolicy.authorize_tool_call(
                    current_server,
                    tool_name,
                    entry.connection.tools,
                    approved_for_call=approved_for_call,
                )
                tool_definition = next(
                    (
                        item for item in entry.connection.tools
                        if isinstance(item, dict) and item.get("name") == tool_name
                    ),
                    None,
                )
                try:
                    validate_tool_arguments(
                        tool_definition.get("inputSchema") if tool_definition else None,
                        arguments,
                    )
                except MCPToolSchemaError as error:
                    raise MCPConnectionRegistryError(str(error)) from error
                if cancel_event is not None and cancel_event.is_set():
                    raise MCPConnectionRegistryError("The MCP tool call was cancelled before dispatch.")
                credentials = self.config_service.get_credentials(server_id)
                connection = entry.connection

            if cancel_event is not None and cancel_event.is_set():
                raise MCPConnectionRegistryError("The MCP tool call was cancelled before dispatch.")
            result = connection.request(
                "tools/call",
                {"name": tool_name, "arguments": arguments},
                timeout=(
                    MCP_READ_TOOL_CALL_TIMEOUT
                    if tool_name == "read"
                    else MCP_TOOL_CALL_TIMEOUT
                ),
                cancel_event=cancel_event,
            )
            latest_server = self._load_server(server_id)
            latest_fingerprint = self._workspace_source_fingerprint(latest_server)
            if (
                latest_server != current_server
                or latest_fingerprint != entry.source_fingerprint
                or not connection.is_running
            ):
                raise MCPConnectionRegistryError(
                    "The MCP server, its source files, or its permissions changed during tool execution; discard the result."
                )
            if not isinstance(result, dict):
                raise MCPConnectionRegistryError("The MCP tool returned an invalid result object.")
            safe_result = _redact_value(result, _secret_values(credentials))
            try:
                encoded_result = json.dumps(
                    safe_result,
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            except (TypeError, ValueError) as error:
                raise MCPConnectionRegistryError("MCP tool returned a non-JSON result.") from error
            if len(encoded_result) > MAX_TOOL_RESULT_BYTES:
                raise MCPConnectionRegistryError("MCP tool results exceed the 512 KiB safety limit.")
            return {"server_id": server_id, "tool": tool_name, "result": safe_result}

    def disconnect_all(self) -> dict[str, bool]:
        """Release every retained process during application shutdown."""
        with self._lock:
            server_ids = list(self._connections)
        results: dict[str, bool] = {}
        first_error: Exception | None = None
        for server_id in server_ids:
            try:
                self._disconnect_with_reason(
                    server_id,
                    reason="application_shutdown",
                )
                results[server_id] = True
            except Exception as error:
                results[server_id] = False
                first_error = first_error or error
        if first_error is not None:
            raise MCPConnectionRegistryError(
                "One or more MCP processes could not be stopped during shutdown."
            ) from first_error
        return results
