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

    def call_tool(self, server_id, tool_name, arguments, *, cancel_event=None):
        self.calls.append((server_id, tool_name, arguments))
        return {"server_id": server_id, "tool": tool_name, "result": {"ok": True}}


class FakeDiscovery:
    def __init__(self, tools_by_server):
        self.tools_by_server = tools_by_server
        self.calls = []

    def test_server(self, server_id, *, cached_discovery=None):
        return {
            "server": {"id": server_id, "name": "Project MCP"},
            "tools": list(self.tools_by_server.get(server_id, [])),
        }

    def call_tool(self, server_id, tool_name, arguments, *, cancel_event=None):
        self.calls.append((server_id, tool_name, arguments))
        return {"server_id": server_id, "tool": tool_name, "result": {"remote": True}}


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

    def test_model_arguments_must_match_the_discovered_input_schema(self):
        catalog = self.orchestrator.build_catalog()
        alias = catalog.definitions[0]["function"]["name"]

        with self.assertRaisesRegex(MCPToolOrchestrationError, "input schema"):
            self.orchestrator.execute(catalog, alias, {"path": 42})

        self.assertEqual(self.registry.calls, [])

    def test_terminal_finished_event_is_forwarded_when_no_tool_call_is_requested(self):
        class FinishedAdapter:
            api_mode = "openai_compatible"

            async def stream_chat(self, _payload):
                from runtime_adapters import RuntimeEvent
                yield RuntimeEvent("text_delta", {"content": "finished response"})
                yield RuntimeEvent("finished", {})

        catalog = self.orchestrator.build_catalog()
        events = []

        async def collect():
            async for event in __import__("app").stream_chat_events_with_mcp_tools(
                FinishedAdapter(),
                {"messages": []},
                None,
                catalog,
                self.orchestrator,
            ):
                events.append(event.kind)

        import asyncio
        asyncio.run(collect())
        self.assertEqual(events, ["text_delta", "finished"])

    def test_explicit_mcp_requests_require_a_tool_call_and_include_usage_instructions(self):
        import asyncio
        from app import stream_chat_events_with_mcp_tools
        from runtime_adapters import RuntimeEvent

        catalog = self.orchestrator.build_catalog()
        captured = []

        class CapturingAdapter:
            api_mode = "openai_compatible"

            async def stream_chat(self, payload):
                captured.append(payload)
                yield RuntimeEvent("finished", {})

        async def collect():
            async for _event in stream_chat_events_with_mcp_tools(
                CapturingAdapter(),
                {"messages": [{"role": "user", "content": "Use your MCP to find this file."}]},
                None,
                catalog,
                self.orchestrator,
            ):
                pass

        asyncio.run(collect())
        self.assertEqual(captured[0]["tool_choice"], "required")
        self.assertEqual(len(captured[0]["tools"]), 1)
        system = next(item for item in captured[0]["messages"] if item["role"] == "system")
        self.assertIn("must call the most relevant supplied tool", system["content"])

    def test_explicit_file_read_requests_are_recognized_and_tool_opt_out_is_respected(self):
        from app import _should_require_mcp_tool_call

        file_catalog = self.orchestrator.build_catalog()
        self.assertTrue(_should_require_mcp_tool_call([
            {"role": "user", "content": "Can you find the bot.py.txt file?"}
        ], file_catalog))
        self.assertFalse(_should_require_mcp_tool_call([
            {"role": "user", "content": "Do not use MCP; answer from the conversation only."}
        ], file_catalog))

    def test_web_request_does_not_force_an_unrelated_local_file_tool(self):
        from app import _should_require_mcp_tool_call
        from mcp_orchestration import MCPToolCatalog

        file_catalog = self.orchestrator.build_catalog()
        messages = [{
            "role": "user",
            "content": "Use your MCP to pull me the YouTube link for Rick Astley.",
        }]
        self.assertFalse(_should_require_mcp_tool_call(messages, file_catalog))

        web_catalog = MCPToolCatalog(
            definitions=[{
                "type": "function",
                "function": {
                    "name": "mcp_web_search",
                    "description": "Search the web for URLs and public information.",
                    "parameters": {"type": "object", "properties": {}},
                },
            }],
            targets={
                "mcp_web_search": SimpleNamespace(
                    tool_name="web_search",
                    server_name="Browser MCP",
                ),
            },
        )
        self.assertTrue(_should_require_mcp_tool_call(messages, web_catalog))

    def test_non_explicit_requests_keep_automatic_tool_selection(self):
        import asyncio
        from app import stream_chat_events_with_mcp_tools
        from runtime_adapters import RuntimeEvent

        catalog = self.orchestrator.build_catalog()
        captured = []

        class CapturingAdapter:
            api_mode = "openai_compatible"

            async def stream_chat(self, payload):
                captured.append(payload)
                yield RuntimeEvent("finished", {})

        async def collect():
            async for _event in stream_chat_events_with_mcp_tools(
                CapturingAdapter(),
                {"messages": [{"role": "user", "content": "Explain what MCP is."}]},
                None,
                catalog,
                self.orchestrator,
            ):
                pass

        asyncio.run(collect())
        self.assertEqual(captured[0]["tool_choice"], "auto")

    def test_catalog_fails_closed_when_mcp_configuration_cannot_be_read(self):
        self.service.repository.load = lambda: (_ for _ in ()).throw(OSError("unavailable"))

        with self.assertRaises(MCPToolOrchestrationError):
            self.orchestrator.build_catalog()


    def test_approved_http_server_exposes_tools_without_persistent_connection(self):
        remote_tool = {
            "name": "remote_lookup",
            "description": "Look up a remote record.",
            "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}},
        }
        self.servers.append({
            "id": "remote-server",
            "name": "Remote MCP",
            "transport": "http",
            "enabled": True,
            "disabled_tools": [],
            "allowed_tools": ["remote_lookup"],
        })
        self.discovery.tools_by_server["remote-server"] = [remote_tool]

        catalog = self.orchestrator.build_catalog()
        remote_alias = next(
            item["function"]["name"]
            for item in catalog.definitions
            if "remote_lookup" in catalog.targets[item["function"]["name"]].tool_name
        )

        result = self.orchestrator.execute(catalog, remote_alias, {"query": "sample"})

        self.assertEqual(catalog.targets[remote_alias].transport, "http")
        self.assertEqual(self.discovery.calls, [
            ("remote-server", "remote_lookup", {"query": "sample"}),
        ])
        self.assertEqual(result["result"], {"remote": True})
        self.assertEqual(self.registry.calls, [])


if __name__ == "__main__":
    unittest.main()
