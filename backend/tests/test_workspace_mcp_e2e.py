"""End-to-end tests for the real Workspace MCP through the app's stdio stack."""
from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import shutil
import tempfile
import threading
import time
import unittest
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import uvicorn

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import app as workspace_module
from app import app
from mcp_connections import MCPConnectionRegistry
from mcp_discovery import MCPDiscoveryService
from mcp_orchestration import MCPToolOrchestrator
from mcp_processes import MCPProcessSupervisor
from mcp_services import MCPConfigRepository, MCPConfigService
from mcp_stdio import MCPStdioProbe
from runtime_adapters import RuntimeEvent


FIXTURE_ROOT = BACKEND_ROOT / "tests" / "fixtures" / "workspace_mcp"


class EmptyCredentialStore:
    def __init__(self):
        self.values = {}

    def set_secret(self, reference, value):
        self.values[reference] = value

    def get_secret(self, reference):
        return self.values.get(reference)

    def delete_secret(self, reference):
        self.values.pop(reference, None)


@unittest.skipUnless(shutil.which("node") or shutil.which("node.exe"), "Node.js is required for the Workspace MCP integration test.")
class WorkspaceMcpEndToEndTests(unittest.TestCase):
    def test_search_and_model_tool_roundtrip_through_app_supervisor_stdio_registry_and_workspace_server(self):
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

            web_search_html = (
                '<div class="result results_links results_links_deep">'
                '<h2><a class="result__a" href="https://example.com/workspace-web-search">'
                'Workspace MCP web search fixture</a></h2>'
                '<a class="result__snippet">The stdio web_search path returned this source.</a>'
                '</div>'
            )
            fetch_preload = root / "mock-web-search.mjs"
            preload_source = (
                "const html = " + json.dumps(web_search_html) + ";\n"
                + "globalThis.fetch = async (url, options) => {\n"
                + "  if (String(url) !== 'https://html.duckduckgo.com/html/') throw new Error('Unexpected search URL.');\n"
                + "  const query = new URLSearchParams(options?.body || '').get('q');\n"
                + "  if (query === 'force object network error') throw { code: 'ECONNRESET', message: { detail: 'fixture transport failure' } };\n"
                + "  return new Response(html, { status: 200, headers: { 'content-type': 'text/html' } });\n"
                + "};\n"
            )
            fetch_preload.write_text(preload_source, encoding="utf-8")

            for index in range(1200):
                (workspace / f"project-{index:04d}.txt").write_text(
                    f"ordinary project documentation {index}\n",
                    encoding="utf-8",
                )
            (workspace / "zz-final-search-target.txt").write_text(
                "end to end search sentinel\n",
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
                "env": {"NODE_OPTIONS": f"--import={fetch_preload.as_uri()}"},
                "allowed_tools": ["search", "web_search"],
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

                # Exercise the complete desktop chat HTTP -> model tool-call ->
                # app orchestrator -> retained stdio MCP -> search -> model reply.
                discovery = MCPDiscoveryService(config_service, probe, http_probe=None)
                orchestrator = MCPToolOrchestrator(config_service, registry, discovery)

                class ModelHandler(BaseHTTPRequestHandler):
                    requests = []

                    def do_POST(self):
                        try:
                            length = int(self.headers.get("Content-Length", "0"))
                            payload = json.loads(self.rfile.read(length))
                            type(self).requests.append(payload)
                            request_number = len(type(self).requests)

                            if request_number == 1:
                                tools = payload.get("tools")
                                if not isinstance(tools, list) or not tools:
                                    raise AssertionError("The app did not offer connected MCP tools to the model.")
                                def parameter_names(item):
                                    function = item.get("function", {})
                                    parameters = function.get("parameters", {})
                                    properties = parameters.get("properties", {})
                                    return set(properties) if isinstance(properties, dict) else set()

                                # Identify the tools by their input contracts rather than
                                # display wording, which can evolve independently of behavior.
                                file_search = next(
                                    (item for item in tools if {"path", "query", "limit"}.issubset(parameter_names(item))),
                                    None,
                                )
                                web_search = next(
                                    (item for item in tools if {"query", "count"}.issubset(parameter_names(item))),
                                    None,
                                )
                                if file_search is None or web_search is None:
                                    raise AssertionError("The app did not offer both approved Workspace search tools.")
                                frames = [
                                    {"choices": [{"index": 0, "delta": {"tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "e2e-search-call",
                                            "type": "function",
                                            "function": {
                                                "name": file_search["function"]["name"],
                                                "arguments": '{"query":"end to end search sentinel","path":"."}',
                                            },
                                        },
                                        {
                                            "index": 1,
                                            "id": "e2e-web-search-call",
                                            "type": "function",
                                            "function": {
                                                "name": web_search["function"]["name"],
                                                "arguments": '{"query":"desktop web search end-to-end","count":2}',
                                            },
                                        },
                                    ]}}]},
                                    {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
                                ]
                            elif request_number == 2:
                                messages = payload.get("messages", [])
                                tool_messages = [item for item in messages if item.get("role") == "tool"]
                                if len(tool_messages) != 2:
                                    raise AssertionError("The app did not return both MCP tool results to the model.")
                                file_message = next(
                                    (item for item in tool_messages if "zz-final-search-target.txt:1: end to end search sentinel" in item.get("content", "")),
                                    None,
                                )
                                web_message = next(
                                    (item for item in tool_messages if "Workspace MCP web search fixture" in item.get("content", "")),
                                    None,
                                )
                                if file_message is None:
                                    raise AssertionError("The model did not receive the real Workspace file-search result.")
                                if web_message is None or "https://example.com/workspace-web-search" not in web_message.get("content", ""):
                                    raise AssertionError("The model did not receive the real Workspace web_search result.")
                                frames = [
                                    {"choices": [{"index": 0, "delta": {
                                        "content": "The Workspace MCP found the file and returned a web source."
                                    }}]},
                                    {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                                ]
                            else:
                                raise AssertionError("The app made an unexpected extra model request.")

                            self.send_response(200)
                            self.send_header("Content-Type", "text/event-stream")
                            self.send_header("Cache-Control", "no-cache")
                            self.send_header("Connection", "close")
                            self.end_headers()
                            for frame in frames:
                                self.wfile.write(("data: " + json.dumps(frame) + "\n\n").encode("utf-8"))
                                self.wfile.flush()
                            self.wfile.write(b"data: [DONE]\n\n")
                            self.wfile.flush()
                        except Exception as error:
                            self.send_error(500, str(error))

                    def log_message(self, _format, *_args):
                        return

                ModelHandler.requests = []
                model_server = ThreadingHTTPServer(("127.0.0.1", 0), ModelHandler)
                model_thread = threading.Thread(target=model_server.serve_forever, daemon=True)
                model_thread.start()
                model_base_url = f"http://127.0.0.1:{model_server.server_address[1]}"

                async def fake_snapshot():
                    return {
                        "connected": True,
                        "api_mode": "openai_compatible",
                        "base_url": model_base_url,
                    }


                with (
                    patch.object(workspace_module, "mcp_config_service", config_service),
                    patch.object(workspace_module, "mcp_connection_registry", registry),
                    patch.object(workspace_module, "mcp_discovery_service", discovery),
                    patch.object(workspace_module, "mcp_tool_orchestrator", orchestrator),
                    patch.object(workspace_module, "get_runtime_snapshot", fake_snapshot),
                    patch.object(workspace_module, "MCP_TOOL_SSE_HEARTBEAT_SECONDS", 0.01),
                    patch.object(
                        workspace_module.llama_runtime_manager,
                        "status",
                        return_value={"model_load_time_ms": None},
                    ),
                ):
                    # Exercise the desktop's real TCP/SSE path instead of
                    # TestClient's in-process buffered response handling.
                    config = uvicorn.Config(
                        app,
                        host="127.0.0.1",
                        port=0,
                        log_config=None,
                        log_level="critical",
                        access_log=False,
                        lifespan="off",
                    )
                    uvicorn_server = uvicorn.Server(config)
                    server_thread = threading.Thread(target=uvicorn_server.run, daemon=True)
                    server_thread.start()
                    try:
                        deadline = time.monotonic() + 10
                        while not uvicorn_server.started and time.monotonic() < deadline:
                            if not server_thread.is_alive():
                                self.fail("The TCP test server exited before becoming ready.")
                            time.sleep(0.01)
                        self.assertTrue(uvicorn_server.started, "The TCP test server did not become ready.")
                        self.assertTrue(uvicorn_server.servers, "Uvicorn did not expose its bound server socket.")
                        port = uvicorn_server.servers[0].sockets[0].getsockname()[1]

                        async def collect_live_events():
                            events = []
                            async with httpx.AsyncClient(
                                timeout=httpx.Timeout(20.0, read=None)
                            ) as client:
                                async with client.stream(
                                    "POST",
                                    f"http://127.0.0.1:{port}/api/chat/stream",
                                    json={
                                        "model": "fixture-model",
                                        "messages": [{
                                            "role": "user",
                                            "content": "Search the workspace for the sentinel.",
                                        }],
                                    },
                                ) as response:
                                    self.assertEqual(response.status_code, 200)
                                    async for line in response.aiter_lines():
                                        if line.startswith("data:"):
                                            events.append(json.loads(line[5:].strip()))
                            return events

                        # The production loopback middleware requires the exact
                        # local API port; bind an ephemeral port for test isolation.
                        with patch.object(workspace_module, "LOCAL_API_PORT", port):
                            chat_events = asyncio.run(collect_live_events())
                    finally:
                        uvicorn_server.should_exit = True
                        server_thread.join(timeout=10)
                        self.assertFalse(server_thread.is_alive(), "The TCP test server did not shut down.")

                self.assertEqual(len(ModelHandler.requests), 2)
                returned_tool_messages = [
                    item for item in ModelHandler.requests[1]["messages"]
                    if item.get("role") == "tool"
                ]
                self.assertEqual(len(returned_tool_messages), 2)
                self.assertTrue(any(
                    "zz-final-search-target.txt:1: end to end search sentinel" in item.get("content", "")
                    for item in returned_tool_messages
                ))
                self.assertTrue(any(
                    "Workspace MCP web search fixture" in item.get("content", "")
                    and "https://example.com/workspace-web-search" in item.get("content", "")
                    for item in returned_tool_messages
                ))
                self.assertTrue(any(event.get("type") == "heartbeat" for event in chat_events))
                self.assertTrue(any(
                    event.get("type") == "delta"
                    and event.get("content") == "The Workspace MCP found the file and returned a web source."
                    for event in chat_events
                ))
                tool_events = [
                    event["call"] for event in chat_events
                    if event.get("type") == "tool_call"
                ]
                completed_tool_events = [
                    call for call in tool_events if call.get("status") == "complete"
                ]
                self.assertEqual(len(completed_tool_events), 2)
                self.assertTrue(any(
                    "end to end search sentinel" in call.get("output", "")
                    for call in completed_tool_events
                ))
                self.assertTrue(any(
                    "Workspace MCP web search fixture" in call.get("output", "")
                    and "https://example.com/workspace-web-search" in call.get("output", "")
                    for call in completed_tool_events
                ))

                failed_web_result = registry.call_tool(
                    server["id"],
                    "web_search",
                    {"query": "force object network error"},
                )["result"]
                self.assertTrue(failed_web_result.get("isError"))
                self.assertEqual(
                    failed_web_result["content"][0]["text"],
                    "Web search could not reach the search provider (ECONNRESET).",
                )

                catalog = orchestrator.build_catalog()
                web_alias = next(
                    alias for alias, target in catalog.targets.items()
                    if target.tool_name == "web_search"
                )
                from mcp_orchestration import MCPToolOrchestrationError
                with self.assertRaisesRegex(
                    MCPToolOrchestrationError,
                    r"Web search could not reach the search provider \(ECONNRESET\)\.",
                ):
                    orchestrator.execute(
                        catalog,
                        web_alias,
                        {"query": "force object network error"},
                    )
                self.assertTrue(any(event.get("type") == "done" for event in chat_events))
            finally:
                if "model_server" in locals():
                    model_server.shutdown()
                    model_server.server_close()
                    model_thread.join(timeout=5)
                registry.disconnect_all()
                supervisor.stop_all()


if __name__ == "__main__":
    unittest.main()
