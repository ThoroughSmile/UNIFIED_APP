"""Bounded JSON Schema validation for untrusted MCP tool definitions and arguments."""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError


MAX_TOOL_SCHEMA_BYTES = 32 * 1024
MAX_SCHEMA_NODES = 512
MAX_SCHEMA_DEPTH = 24
MAX_TOOL_ARGUMENT_BYTES = 256 * 1024
MAX_ARGUMENT_NODES = 20_000
MAX_ARGUMENT_DEPTH = 32

# These features can cause unbounded or disproportionately expensive validation
# (regex backtracking, reference cycles, or combinatorial branch evaluation).
UNSUPPORTED_SCHEMA_KEYWORDS = {
    "$ref",
    "$dynamicRef",
    "$recursiveRef",
    "pattern",
    "patternProperties",
    "allOf",
    "anyOf",
    "oneOf",
    "not",
    "if",
    "then",
    "else",
}

SCHEMA_MAP_KEYS = {"properties", "$defs", "definitions", "dependentSchemas"}
SCHEMA_SINGLE_KEYS = {
    "additionalProperties",
    "unevaluatedProperties",
    "items",
    "contains",
    "propertyNames",
    "unevaluatedItems",
    "contentSchema",
}
SCHEMA_LIST_KEYS = {"prefixItems"}


class MCPToolSchemaError(ValueError):
    """An MCP tool schema or argument object is outside safe validation limits."""


def _json_bytes(value: Any, *, limit: int, label: str) -> bytes:
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as error:
        raise MCPToolSchemaError(f"{label} must contain valid, finite JSON values.") from error
    if len(encoded) > limit:
        raise MCPToolSchemaError(f"{label} exceeds the {limit // 1024} KiB safety limit.")
    return encoded


def _validate_schema_shape(schema: dict[str, Any]) -> None:
    stack: list[tuple[Any, int]] = [(schema, 1)]
    node_count = 0

    while stack:
        node, depth = stack.pop()
        if depth > MAX_SCHEMA_DEPTH:
            raise MCPToolSchemaError("The MCP tool input schema exceeds Workspace's nesting limit.")
        if isinstance(node, bool):
            continue
        if not isinstance(node, dict):
            raise MCPToolSchemaError("The MCP tool input schema contains an invalid subschema.")

        node_count += 1
        if node_count > MAX_SCHEMA_NODES:
            raise MCPToolSchemaError("The MCP tool input schema contains too many subschemas.")
        if any(keyword in node for keyword in UNSUPPORTED_SCHEMA_KEYWORDS):
            raise MCPToolSchemaError(
                "The MCP tool input schema uses a validation feature Workspace does not safely support."
            )
        if node.get("uniqueItems") is True:
            raise MCPToolSchemaError(
                "The MCP tool input schema uses an unsupported expensive array constraint."
            )

        for keyword in SCHEMA_MAP_KEYS:
            child_map = node.get(keyword)
            if child_map is None:
                continue
            if not isinstance(child_map, dict):
                raise MCPToolSchemaError("The MCP tool input schema contains an invalid subschema map.")
            stack.extend((child, depth + 1) for child in child_map.values())

        for keyword in SCHEMA_SINGLE_KEYS:
            child = node.get(keyword)
            if isinstance(child, (dict, bool)):
                stack.append((child, depth + 1))

        for keyword in SCHEMA_LIST_KEYS:
            children = node.get(keyword)
            if children is None:
                continue
            if not isinstance(children, list):
                raise MCPToolSchemaError("The MCP tool input schema contains an invalid subschema list.")
            stack.extend((child, depth + 1) for child in children)


def validate_tool_schema(schema: Any) -> dict[str, Any]:
    """Return a normalized, bounded object schema or reject it before model exposure."""
    if schema is None:
        normalized: dict[str, Any] = {"type": "object"}
    elif isinstance(schema, Mapping):
        normalized = dict(schema)
    else:
        raise MCPToolSchemaError("The MCP tool input schema must be a JSON object.")

    normalized.setdefault("type", "object")
    if normalized.get("type") != "object":
        raise MCPToolSchemaError("MCP tool input schemas must describe a JSON object.")

    _json_bytes(normalized, limit=MAX_TOOL_SCHEMA_BYTES, label="The MCP tool input schema")
    _validate_schema_shape(normalized)
    try:
        Draft202012Validator.check_schema(normalized)
    except (SchemaError, TypeError, ValueError, RecursionError) as error:
        raise MCPToolSchemaError("The MCP tool input schema is invalid.") from error
    return normalized


def _validate_argument_shape(arguments: dict[str, Any]) -> None:
    stack: list[tuple[Any, int]] = [(arguments, 1)]
    node_count = 0
    while stack:
        value, depth = stack.pop()
        if depth > MAX_ARGUMENT_DEPTH:
            raise MCPToolSchemaError("MCP tool arguments exceed Workspace's nesting limit.")
        node_count += 1
        if node_count > MAX_ARGUMENT_NODES:
            raise MCPToolSchemaError("MCP tool arguments contain too many values.")
        if isinstance(value, dict):
            stack.extend((child, depth + 1) for child in value.values())
        elif isinstance(value, list):
            stack.extend((child, depth + 1) for child in value)


def validate_tool_arguments(schema: Any, arguments: Any) -> None:
    """Validate one JSON object against a bounded MCP input schema."""
    if not isinstance(arguments, dict):
        raise MCPToolSchemaError("MCP tool arguments must be a JSON object.")

    _json_bytes(
        arguments,
        limit=MAX_TOOL_ARGUMENT_BYTES,
        label="MCP tool arguments",
    )
    _validate_argument_shape(arguments)
    normalized = validate_tool_schema(schema)
    try:
        Draft202012Validator(normalized).validate(arguments)
    except ValidationError as error:
        raise MCPToolSchemaError(
            "MCP tool arguments do not match the tool input schema."
        ) from error
    except (SchemaError, TypeError, ValueError, RecursionError) as error:
        raise MCPToolSchemaError("The MCP tool input schema could not be safely applied.") from error
