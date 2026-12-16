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
from dataclasses import dataclass
from typing import Any

from mcp_policy import MCPToolPolicy, MCPToolPolicyError
from mcp_processes import MCPProcessError, MCPProcessSupervisor, ManagedMCPProcess
from mcp_services import CredentialStoreError


MCP_PROTOCOL_VERSION = "2025-11-25"
MCP_CLIENT_NAME = "Local AI Workspace"
MCP_CLIENT_VERSION = "0.3.0"
MAX_JSONRPC_LINE_CHARS = 1_048_576
MAX_TOOL_PAGES = 100
MAX_DISCOVERED_TOOLS = 5_000


class MCPStdioProbeError(RuntimeError):
    """A local stdio MCP process failed initialization or tool discovery."""


@dataclass(frozen=True)
class MCPDiscoveryResult:
    server_id: str
    protocol_version: str
    tools: list[dict[str, Any]]
    total_tools: int
    page_count: int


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
        self.thread = threading.Thread(
            target=self._read,
            name=f"mcp-jsonrpc-stdout-{managed_process.server_id[:32]}",
            daemon=True,
        )
        self.thread.start()

    def expect(self, request_id: int | None) -> None:
        with self._expected_lock:
            self._expected_id = request_id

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
    """Start a configured stdio server, discover tools once, then stop it."""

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
            raise MCPStdioProbeError("The configured MCP server no longer exists.")
        if server.get("transport") != "stdio":
            raise MCPStdioProbeError("Only local stdio MCP servers can be probed by this service.")
        if server.get("enabled") is not True:
            raise MCPStdioProbeError("The MCP server is disabled.")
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
    ) -> dict[str, Any]:
        request: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
        }
        if params is not None:
            request["params"] = params

        reader.expect(request_id)
        self._send(managed, request)

        request_deadline = min(deadline, time.monotonic() + self.request_timeout)
        while True:
            remaining = request_deadline - time.monotonic()
            if remaining <= 0:
                raise MCPStdioProbeError(f"The MCP timed out while waiting for {method}.")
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
                suffix = f" (code {code})" if isinstance(code, int) else ""
                # Do not echo server-provided error text; it may contain credentials.
                raise MCPStdioProbeError(f"The MCP request {method} failed{suffix}.")
            result = event.get("result")
            if not isinstance(result, dict):
                raise MCPStdioProbeError(
                    f"The MCP returned an invalid result for {method}; expected an object."
                )
            return result

    def discover_tools(self, server_id: str) -> MCPDiscoveryResult:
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
        try:
            initialized = self._request(
                managed,
                reader,
                1,
                "initialize",
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {
                        "name": MCP_CLIENT_NAME,
                        "version": MCP_CLIENT_VERSION,
                    },
                },
                deadline,
            )
            protocol_version = initialized.get("protocolVersion")
            if not isinstance(protocol_version, str) or not protocol_version.strip():
                raise MCPStdioProbeError(
                    "The MCP initialize response did not include a protocol version."
                )

            self._send(
                managed,
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/initialized",
                },
            )

            discovered: list[dict[str, Any]] = []
            cursor: str | None = None
            seen_cursors: set[str] = set()
            page_count = 0

            for request_id in range(2, MAX_TOOL_PAGES + 2):
                page_count += 1
                params = {"cursor": cursor} if cursor else {}
                result = self._request(
                    managed,
                    reader,
                    request_id,
                    "tools/list",
                    params,
                    deadline,
                )
                page = result.get("tools", [])
                if not isinstance(page, list):
                    raise MCPStdioProbeError(
                        "The MCP tools/list result did not contain a tools array."
                    )
                for tool in page:
                    if isinstance(tool, dict):
                        discovered.append(tool)
                if len(discovered) > MAX_DISCOVERED_TOOLS:
                    raise MCPStdioProbeError(
                        f"The MCP returned more than {MAX_DISCOVERED_TOOLS} tools."
                    )

                next_cursor = result.get("nextCursor")
                if next_cursor is None or next_cursor == "":
                    break
                if not isinstance(next_cursor, str):
                    raise MCPStdioProbeError("The MCP returned an invalid tools/list cursor.")
                if next_cursor in seen_cursors:
                    raise MCPStdioProbeError(
                        "The MCP repeated a tools/list cursor; discovery was stopped."
                    )
                seen_cursors.add(next_cursor)
                cursor = next_cursor
            else:
                raise MCPStdioProbeError(
                    f"The MCP exceeded the {MAX_TOOL_PAGES}-page discovery limit."
                )

            try:
                current_server = self._load_server(server_id)
                if not self._same_runtime_definition(started_server, current_server):
                    raise MCPStdioProbeError(
                        "The MCP server definition changed during discovery; discard this result and retry."
                    )
                visible = MCPToolPolicy.filter_discoverable_tools(
                    current_server,
                    discovered,
                )
            except MCPToolPolicyError as error:
                raise MCPStdioProbeError(str(error)) from error

            return MCPDiscoveryResult(
                server_id=server_id,
                protocol_version=protocol_version,
                tools=visible,
                total_tools=len(discovered),
                page_count=page_count,
            )
        finally:
            try:
                if managed.is_running:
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
                self.supervisor.stop(server_id)
            finally:
                reader.join(timeout=1.0)
