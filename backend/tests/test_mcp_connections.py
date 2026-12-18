import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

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

    def test_workspace_source_update_restarts_the_retained_child_automatically(self):
        source_root = Path(self.temp_dir.name) / "workspace-mcp-source"
        source_root.mkdir()
        for filename, content in (
            ("package.json", '{"name":"workspace-mcp-fixture","aiWorkspace":{"integration":"workspace"}}'),
            ("server.mjs", "// source revision one"),
            ("workspace.mjs", "export const revision = 1;"),
            ("workspace-core.mjs", "export const coreRevision = 1;"),
        ):
            (source_root / filename).write_text(content, encoding="utf-8")

        server = self.service.create_server({
            "name": "Workspace source reload fixture",
            "transport": "stdio",
            "command": sys.executable,
            "args": ["-u", "-c", SERVER_SCRIPT],
            "cwd": str(source_root),
            "integration_role": "workspace",
            "allowed_tools": ["fixture_read"],
        })
        self.addCleanup(self.supervisor.stop_all)
        self.addCleanup(self.registry.disconnect, server["id"])
        first_status = self.registry.connect(server["id"])
        first_process = self.supervisor.get(server["id"])
        self.assertTrue(first_status.connected)
        self.assertIsNotNone(first_process)

        (source_root / "workspace.mjs").write_text(
            "export const revision = 2;",
            encoding="utf-8",
        )
        refreshed_status = self.registry.status(server["id"])
        refreshed_process = self.supervisor.get(server["id"])

        self.assertTrue(refreshed_status.connected)
        self.assertIsNot(first_process, refreshed_process)
        self.assertFalse(first_process.is_running)
        self.assertTrue(refreshed_process.is_running)
        self.assertNotEqual(first_status.connected_at, refreshed_status.connected_at)

    def test_tool_invocation_is_denied_until_explicitly_approved(self):
        server = self.create_stdio_server()
        self.registry.connect(server["id"])

        with self.assertRaisesRegex(MCPToolPolicyError, "not been explicitly approved"):
            self.registry.call_tool(server["id"], "fixture_read", {"text": "denied"})

    def test_approved_tool_invocation_returns_bounded_result(self):
        server = self.create_stdio_server(allowed_tools=["fixture_read"])
        self.registry.connect(server["id"])
        connection = self.registry._connections[server["id"]].connection
        original_request = connection.request
        call_timeouts = []

        def record_timeout(method, params=None, *, timeout=None, cancel_event=None):
            if method == "tools/call":
                call_timeouts.append(timeout)
            return original_request(method, params, timeout=timeout, cancel_event=cancel_event)

        connection.request = record_timeout
        result = self.registry.call_tool(server["id"], "fixture_read", {"text": "approved result"})
        connection.request = original_request

        self.assertEqual(call_timeouts, [60.0])
        self.assertEqual(result["server_id"], server["id"])
        self.assertEqual(result["tool"], "fixture_read")
        self.assertEqual(
            result["result"]["content"][0]["text"],
            "approved result",
        )

    def test_read_tool_uses_longer_bounded_timeout_than_other_tools(self):
        server = self.create_stdio_server(allowed_tools=["read"])
        self.registry.connect(server["id"])
        connection = self.registry._connections[server["id"]].connection
        connection.tools = [{
            "name": "read",
            "description": "Read a file",
            "inputSchema": {"type": "object", "properties": {}},
        }]
        original_request = connection.request
        call_timeouts = []

        def record_timeout(method, params=None, *, timeout=None, cancel_event=None):
            if method == "tools/call":
                call_timeouts.append(timeout)
            return original_request(method, params, timeout=timeout, cancel_event=cancel_event)

        connection.request = record_timeout
        self.registry.call_tool(server["id"], "read", {})
        connection.request = original_request
        self.assertEqual(call_timeouts, [120.0])

    def test_read_tool_uses_longer_bounded_timeout_than_other_tools(self):
        server = self.create_stdio_server(allowed_tools=["read"])
        self.registry.connect(server["id"])
        connection = self.registry._connections[server["id"]].connection
        connection.tools = [{
            "name": "read",
            "description": "Read a file",
            "inputSchema": {"type": "object", "properties": {}},
        }]
        original_request = connection.request
        call_timeouts = []

        def record_timeout(method, params=None, *, timeout=None, cancel_event=None):
            if method == "tools/call":
                call_timeouts.append(timeout)
            return original_request(method, params, timeout=timeout, cancel_event=cancel_event)

        connection.request = record_timeout
        self.registry.call_tool(server["id"], "read", {})
        connection.request = original_request
        self.assertEqual(call_timeouts, [120.0])

    def test_tool_call_discards_result_when_approval_is_revoked_in_flight(self):
        server = self.create_stdio_server(allowed_tools=["fixture_read"])
        self.registry.connect(server["id"])
        connection = self.registry._connections[server["id"]].connection
        original_request = connection.request
        calls = []

        def revoke_after_remote_call(method, params=None, *, timeout=None, cancel_event=None):
            result = original_request(
                method,
                params,
                timeout=timeout,
                cancel_event=cancel_event,
            )
            if method == "tools/call":
                calls.append(params)
                # Simulate a permission change after the child accepted and
                # completed the call but before its result is returned upstream.
                self.service.update_server(server["id"], {"allowed_tools": []})
            return result

        connection.request = revoke_after_remote_call

        with self.assertRaisesRegex(MCPConnectionRegistryError, "permissions changed"):
            self.registry.call_tool(
                server["id"], "fixture_read", {"text": "must not reach the model"}
            )

        self.assertEqual(len(calls), 1)
        self.assertEqual(self.service.list_servers()[0]["allowed_tools"], [])

    def test_slow_call_on_one_server_does_not_block_another_server(self):
        first_server = self.create_stdio_server(
            "Slow fixture", allowed_tools=["fixture_read"]
        )
        second_server = self.create_stdio_server(
            "Independent fixture", allowed_tools=["fixture_read"]
        )
        self.registry.connect(first_server["id"])
        self.registry.connect(second_server["id"])

        first_connection = self.registry._connections[first_server["id"]].connection
        original_request = first_connection.request
        first_started = threading.Event()
        release_first = threading.Event()
        second_completed = threading.Event()
        errors = []

        def blocking_request(method, params=None, *, timeout=None, cancel_event=None):
            first_started.set()
            if not release_first.wait(timeout=3):
                raise RuntimeError("The blocked MCP test request was not released.")
            return original_request(
                method,
                params,
                timeout=timeout,
                cancel_event=cancel_event,
            )

        first_connection.request = blocking_request

        def invoke_first():
            try:
                self.registry.call_tool(
                    first_server["id"], "fixture_read", {"text": "slow"}
                )
            except Exception as error:
                errors.append(error)

        def invoke_second():
            try:
                self.registry.call_tool(
                    second_server["id"], "fixture_read", {"text": "independent"}
                )
                second_completed.set()
            except Exception as error:
                errors.append(error)
                second_completed.set()

        first = threading.Thread(target=invoke_first)
        second = threading.Thread(target=invoke_second)
        first.start()
        self.assertTrue(first_started.wait(timeout=2))
        second.start()

        completed_while_first_blocked = second_completed.wait(timeout=1)
        release_first.set()
        first.join(timeout=3)
        second.join(timeout=3)

        self.assertTrue(completed_while_first_blocked)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])

    def test_disconnect_waits_for_its_call_without_blocking_other_servers(self):
        first_server = self.create_stdio_server(
            "Busy fixture", allowed_tools=["fixture_read"]
        )
        second_server = self.create_stdio_server(
            "Independent fixture", allowed_tools=["fixture_read"]
        )
        self.registry.connect(first_server["id"])
        self.registry.connect(second_server["id"])

        first_connection = self.registry._connections[first_server["id"]].connection
        original_request = first_connection.request
        first_started = threading.Event()
        release_first = threading.Event()
        disconnect_attempting = threading.Event()
        disconnect_done = threading.Event()
        second_completed = threading.Event()
        errors = []

        def blocking_request(method, params=None, *, timeout=None, cancel_event=None):
            if method == "tools/call":
                first_started.set()
                if not release_first.wait(timeout=3):
                    raise RuntimeError("The blocked MCP request was not released.")
            return original_request(
                method,
                params,
                timeout=timeout,
                cancel_event=cancel_event,
            )

        first_connection.request = blocking_request

        def invoke_first():
            try:
                self.registry.call_tool(
                    first_server["id"], "fixture_read", {"text": "busy"}
                )
            except Exception as error:
                errors.append(error)

        def disconnect_first():
            disconnect_attempting.set()
            try:
                self.registry.disconnect(first_server["id"])
            except Exception as error:
                errors.append(error)
            finally:
                disconnect_done.set()

        def invoke_second():
            try:
                self.registry.call_tool(
                    second_server["id"], "fixture_read", {"text": "independent"}
                )
            except Exception as error:
                errors.append(error)
            finally:
                second_completed.set()

        first = threading.Thread(target=invoke_first)
        disconnect = threading.Thread(target=disconnect_first)
        second = threading.Thread(target=invoke_second)
        first.start()
        self.assertTrue(first_started.wait(timeout=2))
        disconnect.start()
        self.assertTrue(disconnect_attempting.wait(timeout=2))
        time.sleep(0.05)
        second.start()

        completed_while_first_busy = second_completed.wait(timeout=1)
        disconnect_waited_for_first = not disconnect_done.is_set()
        release_first.set()
        first.join(timeout=3)
        disconnect.join(timeout=3)
        second.join(timeout=3)

        self.assertTrue(completed_while_first_busy)
        self.assertTrue(disconnect_waited_for_first)
        self.assertFalse(first.is_alive())
        self.assertFalse(disconnect.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        self.assertIsNone(self.supervisor.get(first_server["id"]))
        self.assertIsNotNone(self.supervisor.get(second_server["id"]))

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

    def test_status_detects_stopped_response_reader_even_when_process_is_alive(self):
        server = self.create_stdio_server()
        self.registry.connect(server["id"])
        connection = self.registry._connections[server["id"]].connection
        self.assertTrue(connection.managed.is_running)

        with patch.object(connection.reader.thread, "is_alive", return_value=False):
            status = self.registry.status(server["id"])

        self.assertFalse(status.connected)
        self.assertEqual(status.reason, "response_reader_stopped")
        self.assertFalse(connection.managed.is_running)
        self.assertIsNone(self.supervisor.get(server["id"]))
        connection.reader.thread.join(timeout=1)

    def test_status_invalidates_connection_after_any_config_change(self):
        server = self.create_stdio_server()
        self.registry.connect(server["id"])
        self.service.update_server(server["id"], {"name": "Renamed fixture"})

        status = self.registry.status(server["id"])

        self.assertFalse(status.connected)
        self.assertEqual(status.reason, "configuration_changed")
        self.assertIsNone(self.supervisor.get(server["id"]))

    def test_connect_restarts_session_after_configuration_change(self):
        server = self.create_stdio_server()
        first_status = self.registry.connect(server["id"])
        first_process = self.supervisor.get(server["id"])

        self.service.update_server(server["id"], {"allowed_tools": ["fixture_read"]})
        second_status = self.registry.connect(server["id"])
        second_process = self.supervisor.get(server["id"])

        self.assertTrue(first_status.connected)
        self.assertTrue(second_status.connected)
        self.assertIsNot(first_process, second_process)
        self.assertFalse(first_process.is_running)
        self.assertTrue(second_process.is_running)
        self.assertTrue(self.registry.status(server["id"]).connected)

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
