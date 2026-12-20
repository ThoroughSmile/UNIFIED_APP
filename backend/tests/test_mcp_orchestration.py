"""Tests for model-facing MCP tool catalog and routing."""
from __future__ import annotations

import json
import unittest
from types import SimpleNamespace

from mcp_orchestration import (
    MCPToolCatalog,
    MCPToolOrchestrationError,
    MCPToolOrchestrator,
    MCPToolTarget,
)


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

    def test_relevance_search_returns_only_matching_approved_tool_schemas(self):
        catalog = self.orchestrator.build_catalog()

        matches = self.orchestrator.find_relevant_tools(catalog, "Please read my project file.")

        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["function"]["description"], "Read a project file.")
        self.assertNotIn("write_file", str(matches))

    def test_relevance_search_returns_no_tool_for_unrelated_messages(self):
        catalog = self.orchestrator.build_catalog()

        matches = self.orchestrator.find_relevant_tools(catalog, "hello, how are you?")

        self.assertEqual(matches, [])

    def test_model_alias_is_stable_and_routes_to_exact_approved_tool(self):
        first = self.orchestrator.build_catalog()
        second = self.orchestrator.build_catalog()
        alias = first.definitions[0]["function"]["name"]

        self.assertEqual(alias, second.definitions[0]["function"]["name"])
        self.assertRegex(alias, r"^mcp_[0-9a-f]{16}$")
        self.assertLessEqual(len(alias), 64)
        self.orchestrator.execute(first, alias, {"path": "README.md"})
        self.assertEqual(self.registry.calls, [
            ("project-server", "read_file", {"path": "README.md"}),
        ])

    def test_mcp_is_error_result_becomes_a_readable_tool_failure(self):
        catalog = self.orchestrator.build_catalog()
        alias = catalog.definitions[0]["function"]["name"]
        self.registry.call_tool = lambda *_args, **_kwargs: {
            "server_id": "project-server",
            "tool": "read_file",
            "result": {
                "isError": True,
                "content": [{
                    "type": "text",
                    "text": "Web search could not reach the search provider (ECONNRESET).",
                }],
            },
        }

        with self.assertRaisesRegex(
            MCPToolOrchestrationError,
            "Web search could not reach the search provider \(ECONNRESET\)",
        ):
            self.orchestrator.execute(catalog, alias, {"path": "README.md"})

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

    def test_model_result_unwraps_routing_metadata_and_flattens_plain_text(self):
        result = {
            "server_id": "project-server",
            "tool": "read_file",
            "result": {
                "resultType": "complete",
                "content": [{"type": "text", "text": "Line 1\nLine 2"}],
            },
        }

        self.assertEqual(
            self.orchestrator.result_for_model(result),
            "Line 1\nLine 2",
        )

    def test_model_result_preserves_structured_content(self):
        structured = {
            "content": [{"type": "text", "text": "Summary"}],
            "structuredContent": {"count": 2, "items": ["a", "b"]},
        }
        result = {
            "server_id": "project-server",
            "tool": "read_file",
            "result": structured,
        }

        self.assertEqual(
            json.loads(self.orchestrator.result_for_model(result)),
            structured,
        )

    def test_model_result_preserves_multiple_content_blocks(self):
        content = {
            "content": [
                {"type": "text", "text": "First block"},
                {"type": "text", "text": "Second block"},
            ],
        }

        self.assertEqual(
            json.loads(self.orchestrator.result_for_model(content)),
            content,
        )

    def test_greeting_bypasses_mcp_tool_advertising(self):
        import asyncio
        from runtime_adapters import RuntimeEvent

        catalog = self.orchestrator.build_catalog()

        class GreetingAdapter:
            api_mode = "openai_compatible"

            def __init__(self):
                self.requests = []

            async def stream_chat(self, payload, *, fallback_payload=None):
                self.requests.append(dict(payload))
                yield RuntimeEvent("text_delta", {"content": "Hello!"})
                yield RuntimeEvent("finished", {})

        adapter = GreetingAdapter()

        async def collect():
            return [
                event.kind
                async for event in __import__("app").stream_chat_events_with_mcp_tools(
                    adapter,
                    {"messages": [{"role": "user", "content": "Hello!!!"}]},
                    None,
                    catalog,
                    self.orchestrator,
                )
            ]

        events = asyncio.run(collect())
        self.assertEqual(events, ["text_delta", "finished"])
        self.assertEqual(len(adapter.requests), 1)
        self.assertNotIn("tools", adapter.requests[0])
        self.assertNotIn("tool_choice", adapter.requests[0])
        self.assertEqual(
            adapter.requests[0]["messages"],
            [{"role": "user", "content": "Hello!!!"}],
        )

    def test_terminal_finished_event_is_forwarded_when_no_tool_call_is_requested(self):
        class FinishedAdapter:
            api_mode = "openai_compatible"

            def __init__(self):
                self.requests = []

            async def stream_chat(self, payload):
                self.requests.append(payload)
                from runtime_adapters import RuntimeEvent
                yield RuntimeEvent("text_delta", {"content": "finished response"})
                yield RuntimeEvent("finished", {})

        catalog = self.orchestrator.build_catalog()
        events = []
        adapter = FinishedAdapter()

        async def collect():
            async for event in __import__("app").stream_chat_events_with_mcp_tools(
                adapter,
                {"messages": [{"role": "user", "content": "Read a file."}]},
                None,
                catalog,
                self.orchestrator,
            ):
                events.append(event.kind)

        import asyncio
        asyncio.run(collect())
        self.assertEqual(events, ["text_delta", "finished"])
        offered = adapter.requests[0]["tools"]
        self.assertEqual(offered[0]["function"]["name"], "mcp_discover")
        self.assertEqual(
            [item["function"]["description"] for item in offered[1:]],
            ["Read a project file."],
        )
        self.assertEqual(adapter.requests[0]["tool_choice"], "auto")
        self.assertEqual(adapter.requests[0]["messages"][0]["role"], "system")
        self.assertNotIn("mcp_discover", adapter.requests[0]["messages"][0]["content"])

    def test_chat_discovers_schema_only_after_a_compact_discovery_call(self):
        import asyncio
        from runtime_adapters import RuntimeEvent

        catalog = self.orchestrator.build_catalog()

        class DiscoveryAdapter:
            api_mode = "openai_compatible"

            def __init__(self):
                self.requests = []

            async def stream_chat(self, payload):
                self.requests.append(dict(payload))
                offered = payload["tools"]
                names = [item["function"]["name"] for item in offered]
                yield RuntimeEvent("usage", {
                    "prompt_tokens": len(self.requests) * 100,
                    "completion_tokens": 5,
                })
                if len(self.requests) == 1:
                    if names != ["mcp_discover"]:
                        raise AssertionError("An unrelated message received full MCP schemas.")
                    yield RuntimeEvent("tool_call_requested", {
                        "id": "discover-1",
                        "name": "mcp_discover",
                        "arguments": {"query": "read a project file"},
                    })
                    yield RuntimeEvent("finished", {})
                elif len(self.requests) == 2:
                    if len(names) != 2 or "mcp_discover" not in names:
                        raise AssertionError("Discovery did not reveal only the matching schema.")
                    read_alias = next(
                        name for name in names if name != "mcp_discover"
                    )
                    if catalog.targets[read_alias].tool_name != "read_file":
                        raise AssertionError("The wrong MCP schema was revealed.")
                    yield RuntimeEvent("tool_call_requested", {
                        "id": "read-1",
                        "name": read_alias,
                        "arguments": {"path": "README.md"},
                    })
                    yield RuntimeEvent("finished", {})
                else:
                    discovery_reply_present = any(
                        message.get("role") == "tool"
                        and message.get("content") == "Matching tool schemas are now available."
                        for message in payload["messages"]
                    )
                    if not discovery_reply_present:
                        raise AssertionError("The compact discovery reply was not preserved in the conversation.")
                    available = [
                        item["function"]["name"]
                        for item in payload["tools"]
                    ]
                    if available != ["mcp_discover"]:
                        raise AssertionError("A tool schema was repeated after its tool had already run.")
                    if "tool_choice" not in payload or payload["tool_choice"] != "auto":
                        raise AssertionError("The discovery tool should remain available for a legitimate next operation.")
                    yield RuntimeEvent("text_delta", {"content": "The README was read."})
                    yield RuntimeEvent("finished", {})

        adapter = DiscoveryAdapter()
        request_trace = []
        from app import stream_chat_events_with_mcp_tools

        async def collect():
            return [
                event.kind
                async for event in stream_chat_events_with_mcp_tools(
                    adapter,
                    {"messages": [{"role": "user", "content": "What is in bot.py.txt?"}]},
                    None,
                    catalog,
                    self.orchestrator,
                    request_trace=request_trace,
                )
            ]

        events = asyncio.run(collect())
        self.assertEqual(len(adapter.requests), 3)
        self.assertEqual(
            [item["input_tokens"] for item in request_trace],
            [100, 200, 300],
        )
        self.assertEqual(
            [item["mcp_tools_offered"] for item in request_trace],
            [0, 1, 0],
        )
        self.assertIn("tool_succeeded", events)
        self.assertIn("text_delta", events)
        self.assertEqual(
            self.registry.calls,
            [("project-server", "read_file", {"path": "README.md"})],
        )

    def test_relevance_search_ignores_explicitly_negated_read_intent(self):
        read_definition = {
            "type": "function",
            "function": {
                "name": "mcp_read",
                "description": "Read and inspect a file and return its contents.",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
            },
        }
        search_definition = {
            "type": "function",
            "function": {
                "name": "mcp_search",
                "description": "Search filenames and text content for matching lines.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "query": {"type": "string"},
                        "limit": {"type": "integer"},
                    },
                    "required": ["query"],
                },
            },
        }
        catalog = MCPToolCatalog(
            definitions=[read_definition, search_definition],
            targets={
                "mcp_read": MCPToolTarget("project-server", "Project MCP", "read_file"),
                "mcp_search": MCPToolTarget("project-server", "Project MCP", "search_files"),
            },
        )

        matches = self.orchestrator.find_relevant_tools(
            catalog,
            "Search bot.py.txt for /rebirth. Do not read the entire file.",
        )

        self.assertEqual(
            [item["function"]["name"] for item in matches],
            ["mcp_search"],
        )

    def test_failed_tool_keeps_schema_available_for_corrected_retry(self):
        import asyncio
        from runtime_adapters import RuntimeEvent

        catalog = self.orchestrator.build_catalog()
        alias = catalog.definitions[0]["function"]["name"]

        class RetryAdapter:
            api_mode = "openai_compatible"

            def __init__(self):
                self.requests = []

            async def stream_chat(self, payload):
                self.requests.append(dict(payload))
                if len(self.requests) == 1:
                    yield RuntimeEvent("tool_call_requested", {
                        "id": "read-bad",
                        "name": alias,
                        "arguments": {"path": 42},
                    })
                    yield RuntimeEvent("finished", {})
                elif len(self.requests) == 2:
                    offered = [
                        item["function"]["name"] for item in payload["tools"]
                    ]
                    if alias not in offered:
                        raise AssertionError(
                            "A failed tool's schema was retired before correction."
                        )
                    yield RuntimeEvent("tool_call_requested", {
                        "id": "read-good",
                        "name": alias,
                        "arguments": {"path": "README.md"},
                    })
                    yield RuntimeEvent("finished", {})
                else:
                    yield RuntimeEvent("text_delta", {"content": "Recovered."})
                    yield RuntimeEvent("finished", {})

        adapter = RetryAdapter()
        events = []

        async def collect():
            async for event in __import__("app").stream_chat_events_with_mcp_tools(
                adapter,
                {"messages": [{"role": "user", "content": "Read the project file."}]},
                None,
                catalog,
                self.orchestrator,
            ):
                events.append(event.kind)

        asyncio.run(collect())
        self.assertEqual(len(adapter.requests), 3)
        self.assertIn("tool_failed", events)
        self.assertIn("tool_succeeded", events)
        self.assertIn("text_delta", events)

    def test_catalog_fails_closed_when_mcp_configuration_cannot_be_read(self):
        self.service.repository.load = lambda: (_ for _ in ()).throw(OSError("unavailable"))

        with self.assertRaises(MCPToolOrchestrationError):
            self.orchestrator.build_catalog()

    def test_chat_stream_emits_data_heartbeats_during_idle_model_phases(self):
        import asyncio
        from runtime_adapters import RuntimeEvent

        async def idle_model_stream():
            await asyncio.sleep(0.06)
            yield RuntimeEvent("finished", {})

        async def collect():
            return [
                event.kind
                async for event in __import__("app").stream_with_heartbeats(
                    idle_model_stream(),
                    interval_seconds=0.01,
                )
            ]

        events = asyncio.run(collect())
        self.assertGreater(events.count("heartbeat"), 0)
        self.assertEqual(events[-1], "finished")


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
