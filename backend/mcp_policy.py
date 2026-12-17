"""Fail-closed MCP tool visibility and invocation policy."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any


MAX_DISABLED_TOOLS = 256
MAX_TOOL_NAME_LENGTH = 160
VALID_TOOL_APPROVALS = frozenset({"off", "allow", "ask"})


class MCPToolPolicyError(PermissionError):
    """A server or tool is not permitted by the current MCP policy."""


class MCPToolPolicy:
    """Apply server enablement, per-tool approval, deny rules, and live inventory checks."""

    @staticmethod
    def _state(server: Mapping[str, Any]) -> tuple[bool, frozenset[str], frozenset[str], dict[str, str]]:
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
                    or any(character in name for character in ("\\x00", "\\r", "\\n"))
                    or name in names
                ):
                    raise MCPToolPolicyError(f"MCP {field.replace('_', ' ')} policy is invalid; access is denied.")
                names.add(name)
            return frozenset(names)

        raw_approvals = server.get("tool_approvals", {})
        if not isinstance(raw_approvals, Mapping) or len(raw_approvals) > MAX_DISABLED_TOOLS:
            raise MCPToolPolicyError("MCP per-tool approval policy is invalid; access is denied.")
        approvals: dict[str, str] = {}
        for name, approval in raw_approvals.items():
            if (
                not isinstance(name, str)
                or not name
                or name != name.strip()
                or len(name) > MAX_TOOL_NAME_LENGTH
                or any(character in name for character in ("\\x00", "\\r", "\\n"))
                or not isinstance(approval, str)
                or approval not in VALID_TOOL_APPROVALS
            ):
                raise MCPToolPolicyError("MCP per-tool approval policy is invalid; access is denied.")
            approvals[name] = approval

        return enabled, names_for("disabled_tools"), names_for("allowed_tools"), approvals

    @staticmethod
    def _available_names(available_tools: Any) -> set[str]:
        if not isinstance(available_tools, (list, tuple)):
            raise MCPToolPolicyError("The current MCP tool inventory is unavailable; access is denied.")
        names: set[str] = set()
        for item in available_tools:
            name = item.get("name") if isinstance(item, Mapping) else item if isinstance(item, str) else None
            if (
                isinstance(name, str)
                and name
                and name == name.strip()
                and len(name) <= MAX_TOOL_NAME_LENGTH
                and not any(character in name for character in ("\\x00", "\\r", "\\n"))
            ):
                names.add(name)
        return names

    @classmethod
    def get_tool_approval(cls, server: Mapping[str, Any], tool_name: str) -> str:
        """Return allow, ask, or off, honoring explicit per-tool settings before legacy defaults."""
        enabled, disabled, allowed, approvals = cls._state(server)
        if not enabled or tool_name in disabled:
            return "off"
        if tool_name in approvals:
            return approvals[tool_name]
        approval_mode = server.get("approval_mode", "per_tool")
        if not isinstance(approval_mode, str) or approval_mode not in {"per_tool", "allow_all", "ask_each_call"}:
            raise MCPToolPolicyError("MCP approval mode is invalid; access is denied.")
        if approval_mode == "allow_all":
            return "allow"
        if approval_mode == "ask_each_call":
            return "ask"
        return "allow" if tool_name in allowed else "off"

    @classmethod
    def filter_discoverable_tools(cls, server: Mapping[str, Any], tools: Any) -> list[dict[str, Any]]:
        """Return only enabled definitions; Off tools are withheld from the model."""
        enabled, disabled, _allowed, approvals = cls._state(server)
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
                and not any(character in name for character in ("\\x00", "\\r", "\\n"))
                and name not in disabled
                and approvals.get(name) != "off"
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
        enabled, disabled, _allowed, _approvals = cls._state(server)
        if not enabled:
            raise MCPToolPolicyError("This MCP server is disabled; tool calls are denied.")
        if (
            not isinstance(tool_name, str)
            or not tool_name
            or tool_name != tool_name.strip()
            or len(tool_name) > MAX_TOOL_NAME_LENGTH
            or any(character in tool_name for character in ("\\x00", "\\r", "\\n"))
        ):
            raise MCPToolPolicyError("The requested MCP tool name is invalid; tool calls are denied.")
        if tool_name in disabled:
            raise MCPToolPolicyError(f"The '{tool_name}' tool is disabled by MCP policy.")
        if tool_name not in cls._available_names(available_tools):
            raise MCPToolPolicyError("The requested tool is not in the current MCP inventory.")
        approval = cls.get_tool_approval(server, tool_name)
        if approval == "allow":
            return True
        if approval == "ask":
            if for_discovery or approved_for_call:
                return True
            raise MCPToolPolicyError(f"The '{tool_name}' tool requires approval for this call.")
        raise MCPToolPolicyError(
            f"The '{tool_name}' tool has not been explicitly approved; tool calls are denied."
        )
