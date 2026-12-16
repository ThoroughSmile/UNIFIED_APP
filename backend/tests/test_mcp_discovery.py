import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from mcp_discovery import (
    MCPDiscoveryDisabledError,
    MCPDiscoveryError,
    MCPDiscoveryNotFoundError,
    MCPDiscoveryService,
    sanitize_discovered_tools,
)
from mcp_services import MCPConfigRepository, MCPConfigService


class MemoryCredentialStore:
    def __init__(self):
        self.values = {}

    def set_secret(self, reference, value):
        self.values[reference] = value

    def get_secret(self, reference):
        return self.values.get(reference)

    def delete_secret(self, reference):
        self.values.pop(reference, None)


class FakeProbe:
    def __init__(self, result=None):
        self.result = result
        self.calls = []

    def discover_tools(self, server_id):
        self.calls.append(server_id)
        return self.result


class MCPDiscoveryServiceTests(unittest.TestCase):
    def _service(self, transport="stdio", *, tool_result=None):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="workspace-mcp-discovery-")
        self.addCleanup(self.temp_dir.cleanup)
        repository = MCPConfigRepository(Path(self.temp_dir.name) / "servers.json")
        credentials = MemoryCredentialStore()
        config = MCPConfigService(repository, credentials)
        payload = {
            "name": "Discovery fixture",
            "transport": transport,
        }
        if transport == "stdio":
            payload.update({"command": "node", "env": {"API_TOKEN": "Bearer fixture-secret"}})
        else:
            payload.update({"url": "https://mcp.example.test/mcp", "headers": {"Authorization": "Bearer fixture-secret"}})
        server = config.create_server(payload)
        discovery = SimpleNamespace(
            server_id=server["id"],
            protocol_version="2025-11-25" if transport == "stdio" else "2026-07-28",
            protocol_era="modern" if transport == "http" else None,
            tools=tool_result or [
                {
                    "name": "read_file",
                    "description": "Uses Bearer fixture-secret when available.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "token": {"type": "string", "description": "fixture-secret"},
                        },
                    },
                    "internal_debug": "must-not-be-returned",
                },
                {
                    "name": "fixture-secret",
                    "description": "This tool name is a secret and must be suppressed.",
                },
            ],
            total_tools=2,
            page_count=1,
        )
        stdio = FakeProbe(discovery)
        http = FakeProbe(discovery)
        return config, stdio, http, MCPDiscoveryService(config, stdio, http), server

    def test_routes_stdio_discovery_and_returns_only_safe_redacted_tool_metadata(self):
        _, stdio, http, service, server = self._service("stdio")

        result = service.test_server(server["id"])

        self.assertEqual(stdio.calls, [server["id"]])
        self.assertEqual(http.calls, [])
        self.assertEqual(result["server"], {
            "id": server["id"],
            "name": "Discovery fixture",
            "transport": "stdio",
        })
        self.assertEqual(result["protocol_version"], "2025-11-25")
        self.assertEqual(result["visible_tools"], 1)
        tool = result["tools"][0]
        self.assertIn("[REDACTED]", tool["description"])
        self.assertIn("[REDACTED]", tool["inputSchema"]["properties"]["token"]["description"])
        self.assertNotIn("internal_debug", tool)
        serialized = str(result)
        self.assertNotIn("fixture-secret", serialized)
        self.assertNotIn("Bearer ", serialized)
        self.assertNotIn("command", serialized)
        self.assertNotIn("url", serialized)

    def test_routes_http_discovery_and_returns_protocol_era(self):
        _, stdio, http, service, server = self._service("http")

        result = service.test_server(server["id"])

        self.assertEqual(stdio.calls, [])
        self.assertEqual(http.calls, [server["id"]])
        self.assertEqual(result["protocol_era"], "modern")
        self.assertEqual(result["protocol_version"], "2026-07-28")

    def test_disabled_or_missing_servers_are_rejected_before_probe(self):
        config, stdio, http, service, server = self._service("stdio")
        config.update_server(server["id"], {"enabled": False})
        with self.assertRaises(MCPDiscoveryDisabledError):
            service.test_server(server["id"])
        with self.assertRaises(MCPDiscoveryNotFoundError):
            service.test_server("not-found")
        self.assertEqual(stdio.calls, [])
        self.assertEqual(http.calls, [])

    def test_malformed_or_oversized_tool_metadata_is_rejected_or_skipped_safely(self):
        tools = [
            None,
            {"name": ""},
            {"name": " padded "},
            {"name": "valid", "inputSchema": "not-an-object", "description": "safe"},
        ]
        safe = sanitize_discovered_tools(tools, {"env": {}, "headers": {}})
        self.assertEqual(safe, [{"name": "valid", "description": "safe"}])

        with self.assertRaisesRegex(MCPDiscoveryError, "4 MiB"):
            sanitize_discovered_tools(
                [{"name": "large", "description": "x" * (4 * 1024 * 1024 + 1)}],
                {"env": {}, "headers": {}},
            )


if __name__ == "__main__":
    unittest.main()
