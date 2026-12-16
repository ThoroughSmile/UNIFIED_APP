"""Own retained stdio MCP connections independently of chat/request lifetimes.

Remote Streamable HTTP discovery remains request-scoped. Local stdio sessions
retain their supervised child process until explicit disconnect, configuration
change, health failure, or application shutdown.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

from mcp_stdio import (
    MCPDiscoveryResult,
    MCPStdioConnection,
    MCPStdioProbe,
    MCPStdioProbeError,
    MCPStdioServerDisabledError,
    MCPStdioServerNotFoundError,
    MCPStdioTransportError,
)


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


class MCPConnectionRegistry:
    """Own active local stdio sessions and expose safe lifecycle metadata."""

    def __init__(self, config_service: Any, stdio_probe: MCPStdioProbe):
        self.config_service = config_service
        self.stdio_probe = stdio_probe
        self._connections: dict[str, _ConnectionEntry] = {}
        self._lock = threading.RLock()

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
        with self._lock:
            current = self._load_server(server_id)
            transport = current.get("transport")
            if current.get("enabled") is not True:
                raise MCPStdioServerDisabledError("The MCP server is disabled.")
            if transport != "stdio":
                raise MCPStdioTransportError(
                    "Persistent connections are currently supported for local stdio servers only."
                )

            existing = self._connections.get(server_id)
            if existing:
                if existing.connection.is_running and existing.connection.server_definition == current:
                    return self._status(server_id, existing.connection)
                self._disconnect_locked(server_id, reason="stale_connection")

            connection = self.stdio_probe.open_connection(server_id)
            try:
                latest = self._load_server(server_id)
                if latest != current or latest.get("enabled") is not True:
                    raise MCPConnectionRegistryError(
                        "The MCP server configuration changed during connection setup; retry the connection."
                    )
                if not connection.is_running:
                    raise MCPConnectionRegistryError(
                        "The MCP process exited during connection setup."
                    )
            except Exception:
                connection.close()
                raise
            self._connections[server_id] = _ConnectionEntry(connection=connection)
            return self._status(server_id, connection)

    def _disconnect_locked(self, server_id: str, *, reason: str | None = None) -> MCPConnectionStatus:
        entry = self._connections.get(server_id)
        if entry is None:
            return self._status(server_id, None, reason=reason)
        try:
            entry.connection.close()
        except Exception as error:
            raise MCPConnectionRegistryError(
                "The MCP process could not be cleanly stopped; inspect the local process state."
            ) from error
        self._connections.pop(server_id, None)
        return self._status(server_id, None, reason=reason)

    def disconnect(self, server_id: str) -> MCPConnectionStatus:
        """Stop a retained session. Safe to repeat."""
        if not isinstance(server_id, str) or not server_id.strip():
            raise MCPConnectionRegistryError("The MCP server ID is invalid.")
        with self._lock:
            return self._disconnect_locked(server_id)

    def status(self, server_id: str) -> MCPConnectionStatus:
        """Report health and invalidate entries whose process or definition is stale."""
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
                self._disconnect_locked(server_id, reason="server_removed")
                raise
            except MCPConnectionRegistryError:
                self._disconnect_locked(server_id, reason="configuration_unavailable")
                raise
            if current.get("enabled") is not True:
                return self._disconnect_locked(server_id, reason="server_disabled")
            if not entry.connection.is_running:
                return self._disconnect_locked(server_id, reason="process_exited")
            if current != entry.connection.server_definition:
                return self._disconnect_locked(server_id, reason="configuration_changed")
            return self._status(server_id, entry.connection)

    def list_status(self) -> list[dict[str, Any]]:
        """Return status for configured servers without exposing command or URL details."""
        try:
            config = self.config_service.repository.load()
        except Exception as error:
            with self._lock:
                for server_id in list(self._connections):
                    self._disconnect_locked(server_id, reason="configuration_unavailable")
            raise MCPConnectionRegistryError(
                "The MCP configuration could not be read; active sessions were stopped."
            ) from error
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
                self._disconnect_locked(server_id, reason="server_removed")
        return results

    def discovery_result(self, server_id: str) -> MCPDiscoveryResult | None:
        """Return a validated cached inventory without starting a second child."""
        with self._lock:
            status = self.status(server_id)
            if not status.connected:
                return None
            entry = self._connections.get(server_id)
            if entry is None:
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

    def disconnect_all(self) -> dict[str, bool]:
        """Release every retained process during application shutdown."""
        with self._lock:
            server_ids = list(self._connections)
            results: dict[str, bool] = {}
            first_error: Exception | None = None
            for server_id in server_ids:
                try:
                    self._disconnect_locked(server_id, reason="application_shutdown")
                    results[server_id] = True
                except Exception as error:
                    results[server_id] = False
                    first_error = first_error or error
            if first_error is not None:
                raise MCPConnectionRegistryError(
                    "One or more MCP processes could not be stopped during shutdown."
                ) from first_error
            return results
