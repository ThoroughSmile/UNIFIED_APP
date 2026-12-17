"""Fail-closed MCP tool visibility and invocation policy."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any


MAX_DISABLED_TOOLS = 256
MAX_TOOL_NAME_LENGTH = 160


class MCPToolPolicyError(PermissionError):
    """A server or tool is not permitted by the current MCP policy."""


class MCPToolPolicy:
    """Apply server enablement, deny rules, and explicit per-tool approvals."""

    @staticmethod
    def _state(server: Mapping[str, Any]) -> tuple[bool, frozenset[str], frozenset[str]]:
        if not isinstance(server, Mapping):
            raise MCPToolPolicyError("MCP server policy is unavailable; access is denied.")

        enabled = server.get("enabled", True)
        if not isinstance(enabled, bool):
            raise MCPToolPolicyError("MCP server enablement is invalid; access is denied.")

        def names_for(field: str) -> frozenset[str]:
            raw_names = server.get(field, [])
            if not isinstance(raw_names, list) or len(raw_names) > MAX_DISABLED_TOOLS:
                raise MCPToolPolicyError(f"MCP {field.replace('_', ' ')} policy is invalid; access is denied.")
            names: set[str] = set()
            for name in raw_names:
                if (
                    not isinstance(name, str)
                    or not name
                    or name != name.strip()
                    or len(name) > MAX_TOOL_NAME_LENGTH
                    or any(character in name for character in ("\x00", "\r", "\n"))
                    or name in names
                ):
                    raise MCPToolPolicyError(f"MCP {field.replace('_', ' ')} policy is invalid; access is denied.")
                names.add(name)
            return frozenset(names)

        return enabled, names_for("disabled_tools"), names_for("allowed_tools")

    @staticmethod
    def _available_names(available_tools: Any) -> set[str]:
        if not isinstance(available_tools, (list, tuple)):
            raise MCPToolPolicyError("The current MCP tool inventory is unavailable; access is denied.")

        names: set[str] = set()
        for item in available_tools:
            if isinstance(item, Mapping):
                name = item.get("name")
            elif isinstance(item, str):
                name = item
            else:
                continue

            if (
                isinstance(name, str)
                and name
                and name == name.strip()
                and len(name) <= MAX_TOOL_NAME_LENGTH
                and not any(character in name for character in ("\x00", "\r", "\n"))
            ):
                names.add(name)
        return names

    @classmethod
    def filter_discoverable_tools(
        cls,
        server: Mapping[str, Any],
        tools: Any,
    ) -> list[dict[str, Any]]:
        """Return visible definitions; visibility does not grant execution permission."""
        enabled, disabled, _allowed = cls._state(server)
        if not enabled:
            return []
        if not isinstance(tools, list):
            raise MCPToolPolicyError("The MCP tool inventory is invalid; discovery is denied.")

        visible: list[dict[str, Any]] = []
        for tool in tools:
            if not isinstance(tool, Mapping):
                continue
            name = tool.get("name")
            if (
                isinstance(name, str)
                and name
                and name == name.strip()
                and len(name) <= MAX_TOOL_NAME_LENGTH
                and not any(character in name for character in ("\x00", "\r", "\n"))
                and name not in disabled
            ):
                visible.append(dict(tool))
        return visible

    @classmethod
    def authorize_tool_call(
        cls,
        server: Mapping[str, Any],
        tool_name: str,
        available_tools: Any,
        *,
        approved_for_call: bool = False,
        for_discovery: bool = False,
    ) -> bool:
        """Re-check approval, server state, deny rules, and live inventory per call."""
        enabled, disabled, allowed = cls._state(server)
        if not enabled:
            raise MCPToolPolicyError("This MCP server is disabled; tool calls are denied.")
        if (
            not isinstance(tool_name, str)
            or not tool_name
            or tool_name != tool_name.strip()
            or len(tool_name) > MAX_TOOL_NAME_LENGTH
            or any(character in tool_name for character in ("\x00", "\r", "\n"))
        ):
            raise MCPToolPolicyError("The requested MCP tool name is invalid; tool calls are denied.")
        if tool_name in disabled:
            raise MCPToolPolicyError(f"The '{tool_name}' tool is disabled by MCP policy.")
        if tool_name not in cls._available_names(available_tools):
            raise MCPToolPolicyError("The requested tool is not in the current MCP inventory.")
        approval_mode = server.get("approval_mode", "per_tool")
        if not isinstance(approval_mode, str) or approval_mode not in {"per_tool", "allow_all", "ask_each_call"}:
            raise MCPToolPolicyError("MCP approval mode is invalid; access is denied.")
        if approval_mode == "allow_all":
            return True
        if approval_mode == "ask_each_call":
            if for_discovery or approved_for_call:
                return True
            raise MCPToolPolicyError(f"The '{tool_name}' tool requires approval for this call.")
        if tool_name not in allowed:
            raise MCPToolPolicyError(
                f"The '{tool_name}' tool has not been explicitly approved; tool calls are denied."
            )
        return True
