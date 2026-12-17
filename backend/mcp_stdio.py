"""One-shot stdio MCP initialize and tools/list discovery.

This service uses the process supervisor, resolves credentials only through
MCPConfigService, and applies the current tool policy before returning results.
It does not keep connections open or execute tool calls.
"""
from __future__ import annotations

import json
import queue
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from mcp_policy import MCPToolPolicy, MCPToolPolicyError
from mcp_processes import MCPProcessError, MCPProcessSupervisor, ManagedMCPProcess
from mcp_services import CredentialStoreError


MCP_MODERN_PROTOCOL_VERSION = "2026-07-28"
MCP_LEGACY_PROTOCOL_VERSION = "2025-11-25"
SUPPORTED_MODERN_PROTOCOL_VERSIONS = (MCP_MODERN_PROTOCOL_VERSION,)
SUPPORTED_LEGACY_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
MCP_CLIENT_NAME = "Local AI Workspace"
MCP_CLIENT_VERSION = "0.3.0"
MAX_JSONRPC_LINE_CHARS = 1_048_576
MAX_TOOL_PAGES = 100
MAX_DISCOVERED_TOOLS = 5_000


class MCPStdioProbeError(RuntimeError):
    """A local stdio MCP process failed initialization or tool discovery."""


class MCPStdioServerNotFoundError(MCPStdioProbeError):
    """The requested MCP server no longer exists in configuration."""


class MCPStdioServerDisabledError(MCPStdioProbeError):
    """The configured MCP server is disabled."""


class MCPStdioTransportError(MCPStdioProbeError):
    """The configured MCP server does not use the stdio transport."""


class MCPJSONRPCError(MCPStdioProbeError):
    """A valid JSON-RPC error returned by the MCP server."""

    def __init__(self, code: int | None, data: Any = None):
        self.code = code
        self.data = data
        suffix = f" (code {code})" if isinstance(code, int) else ""
        super().__init__(f"The MCP returned a JSON-RPC error{suffix}.")


class MCPRequestTimeout(MCPStdioProbeError):
    """An MCP request did not complete before its bounded timeout."""


class MCPRequestCancelled(MCPStdioProbeError):
    """An in-flight MCP request observed cooperative caller cancellation."""


@dataclass(frozen=True)
class MCPDiscoveryResult:
    server_id: str
    protocol_version: str
    tools: list[dict[str, Any]]
    total_tools: int
    page_count: int
    protocol_era: str = "legacy"


@dataclass(frozen=True)
class _ReaderFailure:
    message: str


class _StdoutReader:
    """Read newline-delimited JSON-RPC responses while leaving stdout protocol-only."""

    def __init__(self, managed_process: ManagedMCPProcess):
        self.managed_process = managed_process
        self.events: queue.Queue[dict[str, Any] | _ReaderFailure | None] = queue.Queue(maxsize=8)
        self._expected_id: int | None = None
        self._expected_lock = threading.Lock()
        # The 8 MiB cap protects the initial handshake/tools-list exchange.
        # This reader is retained for the lifetime of a connected MCP process,
        # so counting every later tool result against the same cap would
        # eventually kill the reader while leaving the child process alive.
        self._discovery_output_chars = 0
        self._discovery_output_active = True
        self._discovery_output_lock = threading.Lock()
        self.thread = threading.Thread(
            target=self._read,
            name=f"mcp-jsonrpc-stdout-{managed_process.server_id[:32]}",
            daemon=True,
        )
        self.thread.start()

    def finish_discovery(self) -> None:
        """Stop applying the aggregate discovery cap to later tool responses."""
        with self._discovery_output_lock:
            self._discovery_output_active = False

    def expect(self, request_id: int | None) -> None:
        with self._expected_lock:
            self._expected_id = request_id
        pending: list[dict[str, Any] | _ReaderFailure | None] = []
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            if isinstance(event, dict) and event.get("id") != request_id:
                continue
            pending.append(event)
        for event in pending:
            try:
                self.events.put_nowait(event)
            except queue.Full:
                self._emit_failure("The MCP response queue overflowed.")
                break

    def _emit_failure(self, message: str) -> None:
        try:
            self.events.put_nowait(_ReaderFailure(message))
        except queue.Full:
            pass

    def _read(self) -> None:
        stream = self.managed_process.process.stdout
        if stream is None:
            self._emit_failure("The MCP process has no readable stdout stream.")
            return

        try:
            while True:
                line = stream.readline(MAX_JSONRPC_LINE_CHARS + 1)
                if not line:
                    try:
                        self.events.put_nowait(None)
                    except queue.Full:
                        pass
                    return
                if len(line) > MAX_JSONRPC_LINE_CHARS:
                    self._emit_failure("The MCP server sent an oversized JSON-RPC message.")
                    return
                with self._discovery_output_lock:
                    if self._discovery_output_active:
                        self._discovery_output_chars += len(line)
                        discovery_limit_exceeded = self._discovery_output_chars > 8 * 1024 * 1024
                    else:
                        discovery_limit_exceeded = False
                if discovery_limit_exceeded:
                    self._emit_failure("The MCP server exceeded the 8 MiB discovery output limit.")
                    return
                if not line.strip():
                    continue
                try:
                    message = json.loads(line)
                except (TypeError, json.JSONDecodeError):
                    self._emit_failure("The MCP server wrote non-JSON data to stdout.")
                    return
                if not isinstance(message, dict):
                    self._emit_failure("The MCP server sent a non-object JSON-RPC message.")
                    return

                if "id" not in message:
                    # Notifications are valid, but are not responses to our request.
                    continue
                message_id = message.get("id")
                if isinstance(message_id, bool) or not isinstance(message_id, (str, int)):
                    self._emit_failure("The MCP server sent an invalid JSON-RPC response ID.")
                    return
                with self._expected_lock:
                    expected_id = self._expected_id
                if message_id == expected_id:
                    try:
                        self.events.put_nowait(message)
                    except queue.Full:
                        self._emit_failure("The MCP server sent too many responses for one request.")
                        return
        except (OSError, ValueError):
            self._emit_failure("The MCP stdout stream closed unexpectedly.")

    def join(self, timeout: float = 1.0) -> None:
        if self.thread.is_alive():
            self.thread.join(timeout=max(0.0, timeout))


class MCPStdioProbe:
    """Create a bounded stdio session for discovery or later supervised use."""

    def __init__(
        self,
        config_service: Any,
        supervisor: MCPProcessSupervisor | None = None,
        *,
        request_timeout: float = 12.0,
        total_timeout: float = 60.0,
    ):
        if request_timeout <= 0 or total_timeout <= 0:
            raise ValueError("MCP discovery timeouts must be positive.")
        self.config_service = config_service
        self.supervisor = supervisor or MCPProcessSupervisor()
        self.request_timeout = request_timeout
        self.total_timeout = total_timeout

    def _load_server(self, server_id: str) -> dict[str, Any]:
        try:
            config = self.config_service.repository.load()
        except Exception as error:
            raise MCPStdioProbeError("The MCP configuration could not be read.") from error
        servers = config.get("servers") if isinstance(config, dict) else None
        if not isinstance(servers, list):
            raise MCPStdioProbeError("The MCP configuration has an invalid server list.")
        server = next(
            (
                item for item in servers
                if isinstance(item, dict) and item.get("id") == server_id
            ),
            None,
        )
        if server is None:
            raise MCPStdioServerNotFoundError("The configured MCP server no longer exists.")
        if server.get("transport") != "stdio":
            raise MCPStdioTransportError("Only local stdio MCP servers can be managed as persistent processes.")
        if server.get("enabled") is not True:
            raise MCPStdioServerDisabledError("The MCP server is disabled.")
        return server

    @staticmethod
    def _same_runtime_definition(
        started: Mapping[str, Any],
        current: Mapping[str, Any],
    ) -> bool:
        for field in ("transport", "command", "args", "cwd", "credential_refs"):
            if started.get(field) != current.get(field):
                return False
        return True

    def _send(self, managed: ManagedMCPProcess, message: dict[str, Any]) -> None:
        process = managed.process
        if process.poll() is not None:
            diagnostics = "\n".join(managed.diagnostics()[-8:])
            detail = f" {diagnostics}" if diagnostics else ""
            raise MCPStdioProbeError(f"The MCP process exited unexpectedly.{detail}")
        if process.stdin is None or process.stdin.closed:
            raise MCPStdioProbeError("The MCP process has no writable stdin stream.")
        try:
            encoded = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
            process.stdin.write(encoded + "\n")
            process.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as error:
            raise MCPStdioProbeError("The MCP process closed its input during discovery.") from error

    def _request(
        self,
        managed: ManagedMCPProcess,
        reader: _StdoutReader,
        request_id: int,
        method: str,
        params: dict[str, Any] | None,
        deadline: float,
        *,
        timeout: float | None = None,
        cancellable: bool = True,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        if cancel_event is not None and cancel_event.is_set():
            raise MCPRequestCancelled(f"The MCP request for {method} was cancelled before dispatch.")

        request: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
        }
        if params is not None:
            request["params"] = params

        reader.expect(request_id)
        self._send(managed, request)

        request_deadline = min(deadline, time.monotonic() + (timeout or self.request_timeout))
        while True:
            if cancel_event is not None and cancel_event.is_set():
                if cancellable:
                    try:
                        self._send(
                            managed,
                            {
                                "jsonrpc": "2.0",
                                "method": "notifications/cancelled",
                                "params": {
                                    "requestId": request_id,
                                    "reason": f"The caller cancelled {method}.",
                                },
                            },
                        )
                    except MCPStdioProbeError:
                        pass
                raise MCPRequestCancelled(f"The MCP request for {method} was cancelled.")

            remaining = request_deadline - time.monotonic()
            if remaining <= 0:
                if cancellable:
                    try:
                        self._send(
                            managed,
                            {
                                "jsonrpc": "2.0",
                                "method": "notifications/cancelled",
                                "params": {
                                    "requestId": request_id,
                                    "reason": f"Timed out waiting for {method}.",
                                },
                            },
                        )
                    except MCPStdioProbeError:
                        pass
                raise MCPRequestTimeout(f"The MCP timed out while waiting for {method}.")
            try:
                event = reader.events.get(timeout=min(0.2, remaining))
            except queue.Empty:
                if not managed.is_running:
                    diagnostics = "\n".join(managed.diagnostics()[-8:])
                    detail = f" {diagnostics}" if diagnostics else ""
                    raise MCPStdioProbeError(
                        f"The MCP process exited while waiting for {method}.{detail}"
                    )
                continue

            if event is None:
                raise MCPStdioProbeError(
                    f"The MCP process closed stdout while waiting for {method}."
                )
            if isinstance(event, _ReaderFailure):
                raise MCPStdioProbeError(event.message)

            if (
                event.get("jsonrpc") != "2.0"
                or type(event.get("id")) is not int
                or event.get("id") != request_id
            ):
                raise MCPStdioProbeError(
                    f"The MCP returned an invalid JSON-RPC response to {method}."
                )
            if "error" in event:
                error = event.get("error")
                code = error.get("code") if isinstance(error, dict) else None
                data = error.get("data") if isinstance(error, dict) else None
                if isinstance(code, bool) or not isinstance(code, int):
                    code = None
                # Do not echo server-provided error text; it may contain credentials.
                raise MCPJSONRPCError(code, data)
            result = event.get("result")
            if not isinstance(result, dict):
                raise MCPStdioProbeError(
                    f"The MCP returned an invalid result for {method}; expected an object."
                )
            return result

    @staticmethod
    def _request_metadata(protocol_version: str) -> dict[str, Any]:
        return {
            "io.modelcontextprotocol/protocolVersion": protocol_version,
            "io.modelcontextprotocol/clientInfo": {
                "name": MCP_CLIENT_NAME,
                "version": MCP_CLIENT_VERSION,
            },
            "io.modelcontextprotocol/clientCapabilities": {},
        }

    @staticmethod
    def _select_modern_version(supported_versions: Any) -> str:
        if not isinstance(supported_versions, list) or any(
            not isinstance(item, str) for item in supported_versions
        ):
            raise MCPStdioProbeError(
                "The MCP server/discover response did not contain a valid supportedVersions list."
            )
        for version in SUPPORTED_MODERN_PROTOCOL_VERSIONS:
            if version in supported_versions:
                return version
        raise MCPStdioProbeError(
            "The MCP server supports no modern protocol version implemented by Workspace."
        )

    @staticmethod
    def _select_modern_error_version(error_data: Any) -> str:
        data = error_data if isinstance(error_data, Mapping) else {}
        return MCPStdioProbe._select_modern_version(data.get("supported"))

    def _discover_modern(
        self,
        managed: ManagedMCPProcess,
        reader: _StdoutReader,
        deadline: float,
    ) -> tuple[str, dict[str, Any]]:
        result = self._request(
            managed,
            reader,
            1,
            "server/discover",
            {"_meta": self._request_metadata(MCP_MODERN_PROTOCOL_VERSION)},
            deadline,
            timeout=min(2.0, self.request_timeout),
        )
        if result.get("resultType") != "complete":
            raise MCPStdioProbeError(
                "The modern MCP server/discover response was not a complete result."
            )
        version = self._select_modern_version(result.get("supportedVersions"))
        capabilities = result.get("capabilities")
        if not isinstance(capabilities, dict):
            raise MCPStdioProbeError(
                "The MCP server/discover response did not contain a capabilities object."
            )
        return version, capabilities

    def _discover_legacy(
        self,
        managed: ManagedMCPProcess,
        reader: _StdoutReader,
        deadline: float,
    ) -> str:
        initialized = self._request(
            managed,
            reader,
            2,
            "initialize",
            {
                "protocolVersion": MCP_LEGACY_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {
                    "name": MCP_CLIENT_NAME,
                    "version": MCP_CLIENT_VERSION,
                },
            },
            deadline,
            cancellable=False,
        )
        version = initialized.get("protocolVersion")
        if not isinstance(version, str) or version not in SUPPORTED_LEGACY_PROTOCOL_VERSIONS:
            raise MCPStdioProbeError(
                "The MCP initialize response did not negotiate a supported legacy protocol version."
            )
        self._send(
            managed,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        return version

    def _list_tools(
        self,
        managed: ManagedMCPProcess,
        reader: _StdoutReader,
        deadline: float,
        *,
        protocol_era: str,
        protocol_version: str,
        request_id_start: int,
    ) -> tuple[list[dict[str, Any]], int]:
        discovered: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        page_count = 0

        for request_id in range(request_id_start, request_id_start + MAX_TOOL_PAGES):
            if time.monotonic() >= deadline:
                raise MCPRequestTimeout("MCP tool discovery exceeded its total time limit.")
            page_count += 1
            params: dict[str, Any] = {}
            if protocol_era == "modern":
                params["_meta"] = self._request_metadata(protocol_version)
            if cursor:
                params["cursor"] = cursor
            result = self._request(
                managed,
                reader,
                request_id,
                "tools/list",
                params,
                deadline,
            )
            result_type = result.get("resultType")
            if protocol_era == "modern" and result_type != "complete":
                raise MCPStdioProbeError(
                    "The modern MCP tools/list response was not a complete result."
                )
            if result_type is not None and result_type != "complete":
                raise MCPStdioProbeError(
                    "The MCP tools/list response returned an unsupported result type."
                )

            page = result.get("tools", [])
            if not isinstance(page, list):
                raise MCPStdioProbeError(
                    "The MCP tools/list result did not contain a tools array."
                )
            discovered.extend(tool for tool in page if isinstance(tool, dict))
            if len(discovered) > MAX_DISCOVERED_TOOLS:
                raise MCPStdioProbeError(
                    f"The MCP returned more than {MAX_DISCOVERED_TOOLS} tools."
                )

            next_cursor = result.get("nextCursor")
            if next_cursor is None or next_cursor == "":
                return discovered, page_count
            if not isinstance(next_cursor, str):
                raise MCPStdioProbeError("The MCP returned an invalid tools/list cursor.")
            if next_cursor in seen_cursors:
                raise MCPStdioProbeError(
                    "The MCP repeated a tools/list cursor; discovery was stopped."
                )
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        raise MCPStdioProbeError(
            f"The MCP exceeded the {MAX_TOOL_PAGES}-page discovery limit."
        )

    def open_connection(self, server_id: str) -> "MCPStdioConnection":
        """Start, negotiate, and discover a stdio server while retaining its process."""
        started_server = self._load_server(server_id)
        try:
            credentials = self.config_service.get_credentials(server_id)
        except CredentialStoreError:
            raise
        except Exception as error:
            raise MCPStdioProbeError(
                "Saved MCP credentials could not be resolved from the operating-system credential store."
            ) from error

        try:
            managed = self.supervisor.start(started_server, credentials)
        except MCPProcessError as error:
            raise MCPStdioProbeError(str(error)) from error

        reader = _StdoutReader(managed)
        deadline = time.monotonic() + self.total_timeout
        protocol_era = "legacy"
        protocol_version = MCP_LEGACY_PROTOCOL_VERSION
        legacy_initialized = False
        try:
            modern_capabilities: dict[str, Any] | None = None
            try:
                protocol_version, modern_capabilities = self._discover_modern(
                    managed,
                    reader,
                    deadline,
                )
                protocol_era = "modern"
            except MCPJSONRPCError as error:
                if error.code == -32022:
                    # A recognized modern error stays modern; it must not be
                    # reinterpreted as a legacy initialize handshake.
                    protocol_version = self._select_modern_error_version(error.data)
                    protocol_era = "modern"
                    modern_capabilities = {"tools": {}}
                else:
                    protocol_version = self._discover_legacy(managed, reader, deadline)
                    legacy_initialized = True
            except MCPRequestTimeout:
                # Legacy servers commonly wait for initialize before replying
                # to an unknown server/discover method.
                protocol_version = self._discover_legacy(managed, reader, deadline)
                legacy_initialized = True

            if protocol_era == "modern" and (
                not isinstance(modern_capabilities, dict)
                or not isinstance(modern_capabilities.get("tools"), dict)
            ):
                discovered, page_count = [], 0
                next_request_id = 2
            else:
                request_id_start = 2 if protocol_era == "modern" else 3
                discovered, page_count = self._list_tools(
                    managed,
                    reader,
                    deadline,
                    protocol_era=protocol_era,
                    protocol_version=protocol_version,
                    request_id_start=request_id_start,
                )
                next_request_id = request_id_start + page_count

            # Discovery is complete. This reader remains attached to the
            # persistent connection, so later tools/call responses must not
            # consume the one-time discovery output budget.
            reader.finish_discovery()

            try:
                current_server = self._load_server(server_id)
                if not self._same_runtime_definition(started_server, current_server):
                    raise MCPStdioProbeError(
                        "The MCP server definition changed during connection setup; discard this connection and retry."
                    )
                visible = MCPToolPolicy.filter_discoverable_tools(
                    current_server,
                    discovered,
                )
            except MCPToolPolicyError as error:
                raise MCPStdioProbeError(str(error)) from error

            return MCPStdioConnection(
                server_id=server_id,
                server_definition=dict(started_server),
                managed=managed,
                reader=reader,
                protocol_version=protocol_version,
                protocol_era=protocol_era,
                tools=visible,
                total_tools=len(discovered),
                page_count=page_count,
                legacy_initialized=legacy_initialized,
                next_request_id=next_request_id,
                probe=self,
            )
        except Exception:
            try:
                self._close_managed_connection(
                    managed,
                    reader,
                    protocol_era=protocol_era,
                    legacy_initialized=legacy_initialized,
                )
            except Exception:
                pass
            raise

    def _close_managed_connection(
        self,
        managed: ManagedMCPProcess,
        reader: _StdoutReader,
        *,
        protocol_era: str,
        legacy_initialized: bool,
    ) -> None:
        try:
            if protocol_era == "legacy" and legacy_initialized and managed.is_running:
                try:
                    self._send(
                        managed,
                        {
                            "jsonrpc": "2.0",
                            "method": "notifications/exit",
                        },
                    )
                except MCPStdioProbeError:
                    pass
        finally:
            try:
                self.supervisor.stop(managed.server_id)
            finally:
                reader.join(timeout=1.0)

    def close_connection(self, connection: "MCPStdioConnection") -> None:
        """Gracefully release a retained stdio process and its reader thread."""
        self._close_managed_connection(
            connection.managed,
            connection.reader,
            protocol_era=connection.protocol_era,
            legacy_initialized=connection.legacy_initialized,
        )

    def discover_tools(self, server_id: str) -> MCPDiscoveryResult:
        """Perform one-shot discovery using the same connection setup path."""
        connection = self.open_connection(server_id)
        try:
            return MCPDiscoveryResult(
                server_id=connection.server_id,
                protocol_version=connection.protocol_version,
                tools=connection.tools,
                total_tools=connection.total_tools,
                page_count=connection.page_count,
                protocol_era=connection.protocol_era,
            )
        finally:
            self.close_connection(connection)


@dataclass
class MCPStdioConnection:
    """A negotiated stdio channel retained independently of any chat conversation."""

    server_id: str
    server_definition: dict[str, Any]
    managed: ManagedMCPProcess
    reader: _StdoutReader
    protocol_version: str
    protocol_era: str
    tools: list[dict[str, Any]]
    total_tools: int
    page_count: int
    legacy_initialized: bool
    next_request_id: int
    probe: Any = field(repr=False)
    connected_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    request_lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    closed: bool = False

    @property
    def is_running(self) -> bool:
        return (
            not self.closed
            and self.managed.is_running
            and self.reader.thread.is_alive()
        )

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Send one bounded JSON-RPC request over this negotiated connection."""
        if (
            not isinstance(method, str)
            or not method
            or len(method) > 160
            or method != method.strip()
            or any(character in method for character in ("\x00", "\r", "\n"))
        ):
            raise MCPStdioProbeError("The MCP request method is invalid.")
        if timeout is not None and (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or timeout <= 0
        ):
            raise MCPStdioProbeError("The MCP request timeout must be a positive number.")
        if params is not None and not isinstance(params, dict):
            raise MCPStdioProbeError("The MCP request parameters must be an object.")

        with self.request_lock:
            if self.closed:
                raise MCPStdioProbeError("The MCP connection is closed.")
            if not self.managed.is_running:
                raise MCPStdioProbeError("The MCP process is no longer running.")
            request_id = self.next_request_id
            self.next_request_id += 1
            request_params = dict(params or {})
            if self.protocol_era == "modern":
                if "_meta" in request_params:
                    raise MCPStdioProbeError("MCP protocol metadata is managed by Workspace.")
                request_params["_meta"] = self.probe._request_metadata(self.protocol_version)
            return self.probe._request(
                self.managed,
                self.reader,
                request_id,
                method,
                request_params,
                time.monotonic() + (timeout or self.probe.request_timeout),
                timeout=timeout,
                cancel_event=cancel_event,
            )

    def close(self) -> None:
        """Close this connection once, including its child process and reader thread."""
        with self.request_lock:
            if self.closed:
                return
            self.probe._close_managed_connection(
                self.managed,
                self.reader,
                protocol_era=self.protocol_era,
                legacy_initialized=self.legacy_initialized,
            )
            self.closed = True
