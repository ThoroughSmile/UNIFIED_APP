"""End-to-end tests for the real Workspace MCP through the app's stdio stack."""
from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import unittest
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app import stream_chat_events_with_mcp_tools
from mcp_connections import MCPConnectionRegistry
from mcp_discovery import MCPDiscoveryService
from mcp_orchestration import MCPToolOrchestrator
from mcp_processes import MCPProcessSupervisor
from mcp_services import MCPConfigRepository, MCPConfigService
from mcp_stdio import MCPStdioProbe
from runtime_adapters import RuntimeEvent


BACKEND_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_ROOT = BACKEND_ROOT / "tests" / "fixtures" / "workspace_mcp"


class EmptyCredentialStore:
    def set_secret(self, reference, value):
        raise AssertionError("This fixture does not need credentials.")

    def get_secret(self, reference):
        return None

    def delete_secret(self, reference):
        return None


@unittest.skipUnless(shutil.which("node") or shutil.which("node.exe"), "Node.js is required for the Workspace MCP integration test.")
class WorkspaceMcpEndToEndTests(unittest.TestCase):
    def test_search_runs_through_app_supervisor_stdio_registry_and_workspace_server(self):
        node = shutil.which("node") or shutil.which("node.exe")
        self.assertTrue((FIXTURE_ROOT / "server.mjs").is_file())
        self.assertTrue((FIXTURE_ROOT / "workspace.mjs").is_file())
        self.assertTrue((FIXTURE_ROOT / "workspace-core.mjs").is_file())

        with tempfile.TemporaryDirectory(prefix="workspace-mcp-e2e-") as temporary:
            root = Path(temporary)
            workspace = root / "selected-workspace"
            app_data = root / "app-data"
            workspace.mkdir()
            app_data.mkdir()

            for index in range(1200):
                (workspace / f"project-{index:04d}.txt").write_text(
                    f"ordinary project documentation {index}\\n",
                    encoding="utf-8",
                )
            (workspace / "zz-final-search-target.txt").write_text(
                "end to end search sentinel\\n",
                encoding="utf-8",
            )

            config_service = MCPConfigService(
                MCPConfigRepository(root / "mcp_servers.json"),
                EmptyCredentialStore(),
            )
            server = config_service.create_server({
                "name": "Workspace MCP end-to-end fixture",
                "transport": "stdio",
                "command": node,
                "args": ["server.mjs"],
                "cwd": str(FIXTURE_ROOT),
                "integration_role": "workspace",
                "allowed_tools": ["search"],
            })

            settings_path = (
                app_data / "mcp-workspace" / server["id"] / "workspace-settings.json"
            )
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            settings_path.write_text(
                json.dumps({
                    "schemaVersion": 2,
                    "accessMode": "restricted",
                    "allowedRoot": str(workspace),
                    "workspaceRoot": str(workspace),
                    "permissionMode": "safe",
                    "maxReadLines": 100,
                    "maxReadChars": 8000,
                }),
                encoding="utf-8",
            )

            supervisor = MCPProcessSupervisor(app_data_dir=app_data)
            probe = MCPStdioProbe(
                config_service,
                supervisor,
                request_timeout=60.0,
                total_timeout=60.0,
            )
            registry = MCPConnectionRegistry(config_service, probe)
            try:
                status = registry.connect(server["id"])
                self.assertTrue(status.connected)
                self.assertEqual(status.tool_count, 3)

                response = registry.call_tool(
                    server["id"],
                    "search",
                    {"query": "end to end search sentinel", "path": "."},
                )

                result = response["result"]
                self.assertFalse(result.get("isError", False))
                output = result["content"][0]["text"]
                self.assertIn(
                    "zz-final-search-target.txt:1: end to end search sentinel",
                    output,
                )
                self.assertIn("Searched 1201 files.", output)
                self.assertTrue(registry.status(server["id"]).connected)

                # Verify the complete model -> real MCP search -> model result
                # loop, not only a direct registry tool invocation.
                discovery = MCPDiscoveryService(config_service, probe, http_probe=None)
                orchestrator = MCPToolOrchestrator(config_service, registry, discovery)
                catalog = orchestrator.build_catalog()
                alias = catalog.definitions[0]["function"]["name"]

                class FakeModelAdapter:
                    api_mode = "openai_compatible"

                    def __init__(self):
                        self.requests = []

                    async def stream_chat(self, payload):
                        self.requests.append(payload)
                        if len(self.requests) == 1:
                            yield RuntimeEvent("tool_call_requested", {
                                "id": "e2e-search-call",
                                "name": alias,
                                "arguments": {
                                    "query": "end to end search sentinel",
                                    "path": ".",
                                },
                            })
                            yield RuntimeEvent("finished", {})
                            return

                        tool_message = payload["messages"][-1]
                        if tool_message.get("role") != "tool":
                            raise AssertionError("Search output was not returned to the model.")
                        if "zz-final-search-target.txt:1: end to end search sentinel" not in tool_message.get("content", ""):
                            raise AssertionError("The model did not receive the real MCP search result.")
                        yield RuntimeEvent("text_delta", {
                            "content": "The Workspace MCP found the requested file."
                        })
                        yield RuntimeEvent("finished", {})

                adapter = FakeModelAdapter()

                async def run_model_tool_roundtrip():
                    return [
                        event
                        async for event in stream_chat_events_with_mcp_tools(
                            adapter,
                            {"messages": [{"role": "user", "content": "Search for the sentinel."}]},
                            None,
                            catalog,
                            orchestrator,
                        )
                    ]

                chat_events = asyncio.run(run_model_tool_roundtrip())
                self.assertEqual(len(adapter.requests), 2)
                self.assertTrue(any(
                    event.kind == "tool_succeeded"
                    and "zz-final-search-target.txt:1: end to end search sentinel" in event.data.get("output", "")
                    for event in chat_events
                ))
                self.assertTrue(any(
                    event.kind == "text_delta"
                    and event.data.get("content") == "The Workspace MCP found the requested file."
                    for event in chat_events
                ))
            finally:
                registry.disconnect_all()
                supervisor.stop_all()


if __name__ == "__main__":
    unittest.main()
