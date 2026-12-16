"""Tests for bounded MCP JSON Schema and argument validation."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from mcp_schema import MCPToolSchemaError, validate_tool_arguments, validate_tool_schema


class MCPToolSchemaTests(unittest.TestCase):
    def test_accepts_valid_required_nested_and_enum_constraints(self):
        schema = {
            "type": "object",
            "properties": {
                "path": {"type": "string", "minLength": 1},
                "options": {
                    "type": "object",
                    "properties": {"mode": {"type": "string", "enum": ["safe", "read"]}},
                    "required": ["mode"],
                    "additionalProperties": False,
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        }

        validate_tool_arguments(schema, {"path": "README.md", "options": {"mode": "safe"}})

    def test_rejects_missing_required_wrong_type_and_extra_properties(self):
        schema = {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
            "additionalProperties": False,
        }

        for arguments in ({}, {"path": 12}, {"path": "README.md", "extra": True}):
            with self.subTest(arguments=arguments), self.assertRaises(MCPToolSchemaError):
                validate_tool_arguments(schema, arguments)

    def test_legacy_tool_without_schema_still_accepts_json_objects(self):
        validate_tool_arguments(None, {"message": "hello"})

    def test_rejects_regex_references_and_combinatorial_schema_features(self):
        unsafe_schemas = (
            {"type": "object", "properties": {"value": {"type": "string", "pattern": ".*"}}},
            {"type": "object", "$ref": "#/$defs/recursive"},
            {"type": "object", "oneOf": [{"required": ["a"]}, {"required": ["b"]}]},
            {"type": "object", "properties": {"values": {"type": "array", "uniqueItems": True}}},
        )

        for schema in unsafe_schemas:
            with self.subTest(schema=schema), self.assertRaises(MCPToolSchemaError):
                validate_tool_schema(schema)

    def test_rejects_non_object_and_malformed_schemas(self):
        for schema in ("not a schema", {"type": "string"}, {"type": "object", "required": "path"}):
            with self.subTest(schema=schema), self.assertRaises(MCPToolSchemaError):
                validate_tool_schema(schema)

    def test_rejects_oversized_and_excessively_nested_arguments(self):
        with self.assertRaises(MCPToolSchemaError):
            validate_tool_arguments(None, {"value": "x" * (256 * 1024)})

        nested = {}
        current = nested
        for _ in range(40):
            current["next"] = {}
            current = current["next"]
        with self.assertRaises(MCPToolSchemaError):
            validate_tool_arguments(None, nested)


if __name__ == "__main__":
    unittest.main()
