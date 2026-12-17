"""App-level one-shot MCP discovery orchestration and safe result shaping."""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from mcp_services import CredentialStoreError, MCPConfigError


MAX_RETURNED_TOOLS = 5_000
MAX_RETURNED_TOOL_BYTES = 4 * 1024 * 1024
MAX_TOOL_NAME_LENGTH = 160
ALLOWED_TOOL_FIELDS = {
    "name",
    "title",
    "description",
    "inputSchema",
    "outputSchema",
    "annotations",
    "_meta",
    "icons",
    "execution",
}
SENSITIVE_VALUE_PATTERN = re.compile(
    r"(?i)\b(authorization|proxy-authorization|x-api-key|api[_-]?key|api[_-]?token|"
    r"access[_-]?token|refresh[_-]?token|client[_-]?secret|password|passwd|secret|token)"
    r"(\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;&}]+)"
)
BEARER_PATTERN = re.compile(r"(?i)\b(Bearer|Basic)\s+[^\s\"',;]+")


class MCPDiscoveryError(RuntimeError):
    """A server could not be selected or its discovery result was unsafe."""


class MCPDiscoveryNotFoundError(KeyError):
    """The requested MCP server definition does not exist."""


class MCPDiscoveryDisabledError(PermissionError):
    """The requested MCP server is disabled."""


def _secret_values(credentials: Mapping[str, Any]) -> set[str]:
    secrets: set[str] = set()
    for values in credentials.values():
        if not isinstance(values, Mapping):
            continue
        for value in values.values():
            if not isinstance(value, str) or not value:
                continue
            secrets.add(value)
            pieces = value.split()
            if len(pieces) > 1:
                secrets.add(pieces[-1])
    return secrets


def _redact_text(value: str, secrets: set[str]) -> str:
    result = value
    for secret in sorted((item for item in secrets if item), key=len, reverse=True):
        result = result.replace(secret, "[REDACTED]")
    result = BEARER_PATTERN.sub(lambda match: f"{match.group(1)} [REDACTED]", result)
    result = SENSITIVE_VALUE_PATTERN.sub(
        lambda match: f"{match.group(1)}{match.group(2)}[REDACTED]",
        result,
    )
    return result


def _redact_value(value: Any, secrets: set[str]) -> Any:
    if isinstance(value, str):
        return _redact_text(value, secrets)
    if isinstance(value, list):
        return [_redact_value(item, secrets) for item in value]
    if isinstance(value, dict):
        return {
            str(key): _redact_value(item, secrets)
            for key, item in value.items()
            if isinstance(key, str)
        }
    return value


def sanitize_discovered_tools(
    tools: Any,
    credentials: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Bound tool metadata and redact credentials before it reaches the UI/model."""
    if not isinstance(tools, list) or len(tools) > MAX_RETURNED_TOOLS:
        raise MCPDiscoveryError("The MCP discovery result contains an invalid number of tools.")

    secrets = _secret_values(credentials)
    safe_tools: list[dict[str, Any]] = []
    total_bytes = 0

    for tool in tools:
        if not isinstance(tool, Mapping):
            continue
        name = tool.get("name")
        if (
            not isinstance(name, str)
            or not name
            or name != name.strip()
            or len(name) > MAX_TOOL_NAME_LENGTH
            or any(character in name for character in ("\x00", "\r", "\n"))
        ):
            continue
        if any(secret and secret in name for secret in secrets):
            continue

        safe_tool = {
            key: _redact_value(value, secrets)
            for key, value in tool.items()
            if key in ALLOWED_TOOL_FIELDS
        }
        safe_tool["name"] = name
        if "inputSchema" in safe_tool and not isinstance(safe_tool["inputSchema"], dict):
            safe_tool.pop("inputSchema", None)
        if "outputSchema" in safe_tool and not isinstance(safe_tool["outputSchema"], dict):
            safe_tool.pop("outputSchema", None)
        if "annotations" in safe_tool and not isinstance(safe_tool["annotations"], dict):
            safe_tool.pop("annotations", None)
        if "_meta" in safe_tool and not isinstance(safe_tool["_meta"], dict):
            safe_tool.pop("_meta", None)
        if "icons" in safe_tool and not isinstance(safe_tool["icons"], list):
            safe_tool.pop("icons", None)
        try:
            encoded = json.dumps(
                safe_tool,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        except (TypeError, ValueError) as error:
            raise MCPDiscoveryError("The MCP returned tool metadata that cannot be serialized.") from error
        if len(encoded) > MAX_RETURNED_TOOL_BYTES:
            raise MCPDiscoveryError("A single MCP tool definition exceeds the 4 MiB result limit.")
        total_bytes += len(encoded)
        if total_bytes > MAX_RETURNED_TOOL_BYTES:
            raise MCPDiscoveryError("The combined MCP tool definitions exceed the 4 MiB result limit.")
        safe_tools.append(safe_tool)

    return safe_tools


class MCPDiscoveryService:
    """Select the one-shot transport probe and return only safe discovery metadata."""

    def __init__(self, config_service: Any, stdio_probe: Any, http_probe: Any):
        self.config_service = config_service
        self.stdio_probe = stdio_probe
        self.http_probe = http_probe

    def _load_server(self, server_id: str) -> dict[str, Any]:
        try:
            config = self.config_service.repository.load()
        except MCPConfigError:
            raise
        except Exception as error:
            raise MCPDiscoveryError("The MCP configuration could not be read.") from error

        servers = config.get("servers") if isinstance(config, dict) else None
        if not isinstance(servers, list):
            raise MCPDiscoveryError("The MCP configuration has an invalid server list.")
        server = next(
            (
                item for item in servers
                if isinstance(item, dict) and item.get("id") == server_id
            ),
            None,
        )
        if server is None:
            raise MCPDiscoveryNotFoundError("MCP server not found.")
        if server.get("enabled") is not True:
            raise MCPDiscoveryDisabledError("This MCP server is disabled.")
        if server.get("transport") not in {"stdio", "http"}:
            raise MCPDiscoveryError("The configured MCP transport is unsupported.")
        return server

    def test_server(
        self,
        server_id: str,
        *,
        cached_discovery: Any | None = None,
    ) -> dict[str, Any]:
        server = self._load_server(server_id)
        transport = server["transport"]
        if cached_discovery is not None and transport != "stdio":
            raise MCPDiscoveryError("Only local stdio sessions can supply cached MCP discovery.")
        if cached_discovery is not None:
            discovery = cached_discovery
        else:
            probe = self.stdio_probe if transport == "stdio" else self.http_probe
            discovery = probe.discover_tools(server_id)

        try:
            credentials = self.config_service.get_credentials(server_id)
        except CredentialStoreError:
            raise
        except Exception as error:
            # Do not return tool schemas if the credential set is no longer resolvable.
            raise MCPDiscoveryError(
                "The MCP credentials could not be revalidated after discovery."
            ) from error

        current_server = self._load_server(server_id)
        for field in ("name", "transport", "enabled", "credential_refs", "disabled_tools", "allowed_tools"):
            if current_server.get(field) != server.get(field):
                raise MCPDiscoveryError(
                    "The MCP definition or credentials changed during discovery; discard this result and retry."
                )
        tools = sanitize_discovered_tools(discovery.tools, credentials)
        result: dict[str, Any] = {
            "server": {
                "id": server_id,
                "name": _redact_text(str(current_server.get("name", "")), _secret_values(credentials)),
                "transport": transport,
            },
            "protocol_version": discovery.protocol_version,
            "tools": tools,
            "total_tools": discovery.total_tools,
            "visible_tools": len(tools),
            "page_count": discovery.page_count,
            "tested_at": datetime.now(timezone.utc).isoformat(),
        }
        protocol_era = getattr(discovery, "protocol_era", None)
        if isinstance(protocol_era, str):
            result["protocol_era"] = protocol_era
        return result


    def call_tool(
        self,
        server_id: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        cancel_event: Any | None = None,
        approved_for_call: bool = False,
    ) -> dict[str, Any]:
        """Invoke an approved remote HTTP tool with cooperative cancellation checks."""
        if cancel_event is not None and cancel_event.is_set():
            raise MCPDiscoveryError("The remote MCP tool call was cancelled before dispatch.")
        server = self._load_server(server_id)
        if server.get("transport") != "http":
            raise MCPDiscoveryError("This invocation path supports remote HTTP MCP servers only.")
        call_options = {"cancel_event": cancel_event}
        if approved_for_call:
            call_options["approved_for_call"] = True
        return self.http_probe.call_tool(
            server_id,
            tool_name,
            arguments,
            **call_options,
        )
