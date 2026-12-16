import sys
import tempfile
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from mcp_connections import MCPConnectionRegistry, MCPConnectionRegistryError
from mcp_processes import MCPProcessSupervisor
from mcp_policy import MCPToolPolicyError
from mcp_services import MCPConfigRepository, MCPConfigService
from mcp_stdio import (
    MCPStdioProbe,
    MCPStdioServerDisabledError,
    MCPStdioTransportError,
)


class MemoryCredentialStore:
    def set_secret(self, reference, value):
        return None

    def get_secret(self, reference):
        return None

    def delete_secret(self, reference):
        return None


SERVER_SCRIPT = """import json, sys
for raw in sys.stdin:
    request = json.loads(raw)
    method = request.get('method')
    request_id = request.get('id')
    if method == 'server/discover':
        print(json.dumps({
            'jsonrpc': '2.0',
            'id': request_id,
            'error': {'code': -32601, 'message': 'Method not found'},
        }), flush=True)
        continue
    if method == 'initialize':
        result = {
            'protocolVersion': '2025-11-25',
            'capabilities': {'tools': {'listChanged': False}},
            'serverInfo': {'name': 'persistent-fixture', 'version': '1'},
        }
    elif method == 'tools/list':
        result = {'tools': [{
            'name': 'fixture_read',
            'description': 'test tool',
            'inputSchema': {
                'type': 'object',
                'properties': {'text': {'type': 'string'}},
                'additionalProperties': False,
            },
        }]}
    elif method == 'tools/call':
        arguments = request.get('params', {}).get('arguments', {})
        result = {
            'content': [{'type': 'text', 'text': arguments.get('text', 'fixture result')}],
            'isError': False,
        }
    else:
        continue
    print(json.dumps({'jsonrpc': '2.0', 'id': request_id, 'result': result}), flush=True)
"""


class MCPConnectionRegistryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="workspace-mcp-registry-")
        self.addCleanup(self.temp_dir.cleanup)
        repository = MCPConfigRepository(Path(self.temp_dir.name) / "servers.json")
        self.service = MCPConfigService(repository, MemoryCredentialStore())
        self.supervisor = MCPProcessSupervisor()
        self.probe = MCPStdioProbe(
            self.service,
            self.supervisor,
            request_timeout=1.0,
            total_timeout=5.0,
        )
        self.registry = MCPConnectionRegistry(self.service, self.probe)

    def create_stdio_server(self, name="Persistent fixture", allowed_tools=None):
        return self.service.create_server({
            "name": name,
            "transport": "stdio",
            "command": sys.executable,
            "args": ["-u", "-c", SERVER_SCRIPT],
            "allowed_tools": list(allowed_tools or []),
        })

    def test_repeated_connect_reuses_process_and_disconnect_is_idempotent(self):
        server = self.create_stdio_server()

        first = self.registry.connect(server["id"])
        managed = self.supervisor.get(server["id"])
        second = self.registry.connect(server["id"])

        self.assertTrue(first.connected)
        self.assertEqual(first.protocol_era, "legacy")
        self.assertEqual(first.tool_count, 1)
        self.assertEqual(first.connected_at, second.connected_at)
        self.assertIs(self.supervisor.get(server["id"]), managed)
        self.assertTrue(managed.is_running)

        disconnected = self.registry.disconnect(server["id"])
        self.assertFalse(disconnected.connected)
        self.assertIsNone(self.supervisor.get(server["id"]))
        self.assertFalse(self.registry.disconnect(server["id"]).connected)

    def test_tool_invocation_is_denied_until_explicitly_approved(self):
        server = self.create_stdio_server()
        self.registry.connect(server["id"])

        with self.assertRaisesRegex(MCPToolPolicyError, "not been explicitly approved"):
            self.registry.call_tool(server["id"], "fixture_read", {"text": "denied"})

    def test_approved_tool_invocation_returns_bounded_result(self):
        server = self.create_stdio_server(allowed_tools=["fixture_read"])
        self.registry.connect(server["id"])

        result = self.registry.call_tool(
            server["id"],
            "fixture_read",
            {"text": "approved result"},
        )

        self.assertEqual(result["server_id"], server["id"])
        self.assertEqual(result["tool"], "fixture_read")
        self.assertEqual(
            result["result"]["content"][0]["text"],
            "approved result",
        )

    def test_tool_invocation_rejects_arguments_that_violate_input_schema(self):
        server = self.create_stdio_server(allowed_tools=["fixture_read"])
        self.registry.connect(server["id"])

        with self.assertRaisesRegex(MCPConnectionRegistryError, "input schema"):
            self.registry.call_tool(server["id"], "fixture_read", {"text": 123})

    def test_tool_invocation_rejects_oversized_arguments(self):
        server = self.create_stdio_server(allowed_tools=["fixture_read"])
        self.registry.connect(server["id"])

        from mcp_connections import MCPConnectionRegistryError
        with self.assertRaisesRegex(MCPConnectionRegistryError, "256 KiB"):
            self.registry.call_tool(server["id"], "fixture_read", {"text": "x" * (256 * 1024)})

    def test_status_stops_session_when_server_is_disabled(self):
        server = self.create_stdio_server()
        self.registry.connect(server["id"])
        self.service.update_server(server["id"], {"enabled": False})

        status = self.registry.status(server["id"])

        self.assertFalse(status.connected)
        self.assertEqual(status.reason, "server_disabled")
        self.assertIsNone(self.supervisor.get(server["id"]))

    def test_status_detects_process_exit_and_removes_stale_entry(self):
        server = self.create_stdio_server()
        self.registry.connect(server["id"])
        managed = self.supervisor.get(server["id"])
        managed.process.terminate()
        managed.process.wait(timeout=2)

        status = self.registry.status(server["id"])

        self.assertFalse(status.connected)
        self.assertEqual(status.reason, "process_exited")
        self.assertIsNone(self.supervisor.get(server["id"]))

    def test_status_invalidates_connection_after_any_config_change(self):
        server = self.create_stdio_server()
        self.registry.connect(server["id"])
        self.service.update_server(server["id"], {"name": "Renamed fixture"})

        status = self.registry.status(server["id"])

        self.assertFalse(status.connected)
        self.assertEqual(status.reason, "configuration_changed")
        self.assertIsNone(self.supervisor.get(server["id"]))

    def test_http_servers_remain_request_scoped(self):
        server = self.service.create_server({
            "name": "Remote fixture",
            "transport": "http",
            "url": "http://127.0.0.1:8765/mcp",
        })

        with self.assertRaises(MCPStdioTransportError):
            self.registry.connect(server["id"])

        status = self.registry.status(server["id"])
        self.assertFalse(status.connected)
        self.assertEqual(status.transport, "http")
        self.assertEqual(status.reason, "persistent_stdio_only")

    def test_http_tool_invocation_is_not_mistaken_for_a_persistent_session(self):
        server = self.service.create_server({
            "name": "Remote fixture",
            "transport": "http",
            "url": "http://127.0.0.1:8765/mcp",
        })
        with self.assertRaisesRegex(MCPStdioTransportError, "local stdio"):
            self.registry.call_tool(server["id"], "remote_read", {})

    def test_disabled_server_cannot_be_connected(self):
        server = self.create_stdio_server()
        self.service.update_server(server["id"], {"enabled": False})

        with self.assertRaises(MCPStdioServerDisabledError):
            self.registry.connect(server["id"])

        self.assertIsNone(self.supervisor.get(server["id"]))

    def test_list_status_reaps_connections_for_deleted_servers(self):
        server = self.create_stdio_server()
        self.registry.connect(server["id"])
        self.service.delete_server(server["id"])

        self.assertEqual(self.registry.list_status(), [])
        self.assertIsNone(self.supervisor.get(server["id"]))

    def test_disconnect_all_stops_every_retained_process(self):
        servers = [self.create_stdio_server(f"Fixture {index}") for index in range(2)]
        for server in servers:
            self.registry.connect(server["id"])

        results = self.registry.disconnect_all()

        self.assertEqual(results, {server["id"]: True for server in servers})
        for server in servers:
            self.assertIsNone(self.supervisor.get(server["id"]))


if __name__ == "__main__":
    unittest.main()
