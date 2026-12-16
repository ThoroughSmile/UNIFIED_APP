"""Tests for model-facing MCP tool catalog and routing."""
from __future__ import annotations

import unittest
from types import SimpleNamespace

from mcp_orchestration import MCPToolOrchestrationError, MCPToolOrchestrator


class FakeRepository:
    def __init__(self, servers):
        self.servers = servers

    def load(self):
        return {"servers": [dict(server) for server in self.servers]}


class FakeRegistry:
    def __init__(self, statuses, inventories):
        self.statuses = statuses
        self.inventories = inventories
        self.calls = []

    def list_status(self):
        return list(self.statuses)

    def discovery_result(self, server_id):
        return self.inventories.get(server_id)

    def call_tool(self, server_id, tool_name, arguments):
        self.calls.append((server_id, tool_name, arguments))
        return {"server_id": server_id, "tool": tool_name, "result": {"ok": True}}


class FakeDiscovery:
    def __init__(self, tools_by_server):
        self.tools_by_server = tools_by_server

    def test_server(self, server_id, *, cached_discovery=None):
        return {
            "server": {"id": server_id, "name": "Project MCP"},
            "tools": list(self.tools_by_server.get(server_id, [])),
        }


class MCPToolOrchestratorTests(unittest.TestCase):
    def setUp(self):
        self.servers = [{
            "id": "project-server",
            "name": "Project MCP",
            "transport": "stdio",
            "enabled": True,
            "disabled_tools": [],
            "allowed_tools": ["read_file"],
        }]
        self.tools = [{
            "name": "read_file",
            "description": "Read a project file.",
            "inputSchema": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        }, {
            "name": "write_file",
            "description": "Write a project file.",
            "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}},
        }]
        self.registry = FakeRegistry(
            [{"server_id": "project-server", "connected": True}],
            {"project-server": SimpleNamespace(tools=self.tools)},
        )
        self.service = SimpleNamespace(repository=FakeRepository(self.servers))
        self.discovery = FakeDiscovery({"project-server": self.tools})
        self.orchestrator = MCPToolOrchestrator(self.service, self.registry, self.discovery)

    def test_only_connected_and_explicitly_approved_tools_are_exposed(self):
        catalog = self.orchestrator.build_catalog()

        self.assertEqual(len(catalog.definitions), 1)
        function = catalog.definitions[0]["function"]
        self.assertEqual(function["description"], "Read a project file.")
        self.assertEqual(function["parameters"]["required"], ["path"])
        self.assertEqual(catalog.targets[function["name"]].tool_name, "read_file")
        self.assertNotIn("write_file", str(catalog.definitions))

    def test_disconnected_server_does_not_expose_approved_tools(self):
        self.registry.statuses = [{"server_id": "project-server", "connected": False}]

        catalog = self.orchestrator.build_catalog()

        self.assertEqual(catalog.definitions, [])
        self.assertEqual(catalog.targets, {})

    def test_model_alias_is_stable_and_routes_to_exact_approved_tool(self):
        first = self.orchestrator.build_catalog()
        second = self.orchestrator.build_catalog()
        alias = first.definitions[0]["function"]["name"]

        self.assertEqual(alias, second.definitions[0]["function"]["name"])
        self.assertLessEqual(len(alias), 64)
        self.orchestrator.execute(first, alias, {"path": "README.md"})
        self.assertEqual(self.registry.calls, [
            ("project-server", "read_file", {"path": "README.md"}),
        ])

    def test_unrecognized_model_function_name_is_rejected(self):
        catalog = self.orchestrator.build_catalog()

        with self.assertRaises(MCPToolOrchestrationError):
            self.orchestrator.execute(catalog, "mcp_unknown", {})

    def test_invalid_model_arguments_are_rejected(self):
        catalog = self.orchestrator.build_catalog()
        alias = catalog.definitions[0]["function"]["name"]

        with self.assertRaises(MCPToolOrchestrationError):
            self.orchestrator.execute(catalog, alias, ["not", "an", "object"])

    def test_catalog_fails_closed_when_mcp_configuration_cannot_be_read(self):
        self.service.repository.load = lambda: (_ for _ in ()).throw(OSError("unavailable"))

        with self.assertRaises(MCPToolOrchestrationError):
            self.orchestrator.build_catalog()


if __name__ == "__main__":
    unittest.main()
