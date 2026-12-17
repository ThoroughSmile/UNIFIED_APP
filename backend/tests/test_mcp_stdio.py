import io
import json
import queue
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from mcp_services import MCPConfigRepository, MCPConfigService
from mcp_stdio import MCPRequestCancelled, MCPRequestTimeout, MCPStdioProbe, MCPStdioProbeError
from mcp_processes import MCPProcessSupervisor


class MemoryCredentialStore:
    def set_secret(self, reference, value):
        return None

    def get_secret(self, reference):
        return None

    def delete_secret(self, reference):
        return None


def make_server_script(*, repeat_cursor=False, malformed_json=False):
    if malformed_json:
        return """import json, sys
for raw in sys.stdin:
    request = json.loads(raw)
    if request.get('method') == 'server/discover':
        print('this is not JSON-RPC', flush=True)
        break
"""
    cursor_result = (
        '{"tools":[{"name":"second_tool","description":"second"}],"nextCursor":"next"}'
        if repeat_cursor
        else '{"tools":[{"name":"second_tool","description":"second"}]}'
    )
    return f"""import json, sys
for raw in sys.stdin:
    request = json.loads(raw)
    method = request.get('method')
    request_id = request.get('id')
    if method == 'server/discover':
        print(json.dumps({{
            'jsonrpc': '2.0',
            'id': request_id,
            'error': {{'code': -32601, 'message': 'Method not found'}},
        }}), flush=True)
        continue
    if method == 'initialize':
        result = {{
            'protocolVersion': '2025-11-25',
            'capabilities': {{'tools': {{'listChanged': False}}}},
            'serverInfo': {{'name': 'fixture', 'version': '1'}},
        }}
    elif method == 'tools/list':
        cursor = request.get('params', {{}}).get('cursor')
        if cursor == 'next':
            result = {cursor_result}
        else:
            result = {{
                'tools': [
                    {{'name': 'read_file', 'description': 'read'}},
                    {{'name': 'delete_file', 'description': 'delete'}},
                ],
                'nextCursor': 'next',
            }}
    else:
        continue
    print(json.dumps({{'jsonrpc': '2.0', 'id': request_id, 'result': result}}), flush=True)
"""


def make_modern_server_script():
    return """import json, sys
for raw in sys.stdin:
    request = json.loads(raw)
    method = request.get('method')
    request_id = request.get('id')
    if method == 'server/discover':
        result = {
            'resultType': 'complete',
            'supportedVersions': ['2026-07-28'],
            'capabilities': {'tools': {'listChanged': False}},
            '_meta': {'io.modelcontextprotocol/serverInfo': {'name': 'modern-fixture', 'version': '1'}},
            'ttlMs': 60000,
            'cacheScope': 'public',
        }
    elif method == 'tools/list':
        metadata = request.get('params', {}).get('_meta', {})
        if metadata.get('io.modelcontextprotocol/protocolVersion') != '2026-07-28':
            raise SystemExit(3)
        result = {
            'resultType': 'complete',
            'tools': [{'name': 'modern_read', 'description': 'modern protocol tool'}],
        }
    elif method == 'initialize':
        raise SystemExit(4)
    else:
        continue
    print(json.dumps({'jsonrpc': '2.0', 'id': request_id, 'result': result}), flush=True)
"""


def make_modern_persistent_server_script():
    return """import json, sys
for raw in sys.stdin:
    request = json.loads(raw)
    method = request.get('method')
    request_id = request.get('id')
    if method == 'server/discover':
        result = {
            'resultType': 'complete',
            'supportedVersions': ['2026-07-28'],
            'capabilities': {'tools': {'listChanged': False}},
        }
    elif method == 'tools/list':
        metadata = request.get('params', {}).get('_meta', {})
        if metadata.get('io.modelcontextprotocol/protocolVersion') != '2026-07-28':
            raise SystemExit(3)
        result = {'resultType': 'complete', 'tools': [{'name': 'persistent_tool'}]}
    elif method == 'ping':
        metadata = request.get('params', {}).get('_meta', {})
        if metadata.get('io.modelcontextprotocol/protocolVersion') != '2026-07-28':
            raise SystemExit(4)
        result = {'pong': True}
    else:
        continue
    print(json.dumps({'jsonrpc': '2.0', 'id': request_id, 'result': result}), flush=True)
"""

def make_modern_large_response_server_script():
    return """import json, sys
large_result = {'content': 'x' * (480 * 1024)}
for raw in sys.stdin:
    request = json.loads(raw)
    method = request.get('method')
    request_id = request.get('id')
    if method == 'server/discover':
        result = {
            'resultType': 'complete',
            'supportedVersions': ['2026-07-28'],
            'capabilities': {'tools': {'listChanged': False}},
        }
    elif method == 'tools/list':
        result = {'resultType': 'complete', 'tools': [{'name': 'large_result_tool'}]}
    elif method == 'tools/call':
        result = large_result
    else:
        continue
    print(json.dumps({'jsonrpc': '2.0', 'id': request_id, 'result': result}), flush=True)
"""


class MCPStdioProbeTests(unittest.TestCase):
    def _fixture(self, script):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="workspace-mcp-stdio-")
        self.addCleanup(self.temp_dir.cleanup)
        repository = MCPConfigRepository(Path(self.temp_dir.name) / "servers.json")
        service = MCPConfigService(repository, MemoryCredentialStore())
        server = service.create_server({
            "name": "Fixture MCP",
            "transport": "stdio",
            "command": sys.executable,
            "args": ["-u", "-c", script],
            "disabled_tools": ["delete_file"],
        })
        supervisor = MCPProcessSupervisor()
        probe = MCPStdioProbe(
            service,
            supervisor,
            request_timeout=2.0,
            total_timeout=5.0,
        )
        return service, supervisor, probe, server

    def test_initializes_lists_multiple_pages_filters_denied_tools_and_stops_child(self):
        _, supervisor, probe, server = self._fixture(make_server_script())

        result = probe.discover_tools(server["id"])

        self.assertEqual(result.server_id, server["id"])
        self.assertEqual(result.protocol_version, "2025-11-25")
        self.assertEqual(result.total_tools, 3)
        self.assertEqual(result.page_count, 2)
        self.assertEqual(
            [tool["name"] for tool in result.tools],
            ["read_file", "delete_file", "second_tool"],
        )
        self.assertIsNone(supervisor.get(server["id"]))

    def test_timed_out_stdio_request_sends_cancellation_notification(self):
        probe = MCPStdioProbe(
            config_service=object(),
            request_timeout=0.01,
            total_timeout=1.0,
        )
        stdin = io.StringIO()
        managed = SimpleNamespace(
            server_id="timeout-fixture",
            process=SimpleNamespace(
                poll=lambda: None,
                stdin=stdin,
            ),
            is_running=True,
            diagnostics=lambda: [],
        )
        reader = SimpleNamespace(
            events=queue.Queue(),
            expect=Mock(),
        )

        with self.assertRaises(MCPRequestTimeout):
            probe._request(
                managed,
                reader,
                17,
                "tools/list",
                {},
                time.monotonic() + 1.0,
            )

        messages = [
            json.loads(line)
            for line in stdin.getvalue().splitlines()
        ]
        self.assertEqual(messages[0]["method"], "tools/list")
        self.assertEqual(messages[1]["method"], "notifications/cancelled")
        self.assertEqual(messages[1]["params"]["requestId"], 17)

    def test_cancelled_stdio_request_sends_cancellation_notification(self):
        probe = MCPStdioProbe(
            config_service=object(),
            request_timeout=2.0,
            total_timeout=3.0,
        )
        stdin = io.StringIO()
        managed = SimpleNamespace(
            server_id="cancel-fixture",
            process=SimpleNamespace(
                poll=lambda: None,
                stdin=stdin,
            ),
            is_running=True,
            diagnostics=lambda: [],
        )
        reader = SimpleNamespace(events=queue.Queue(), expect=Mock())
        cancel_event = threading.Event()

        def cancel_after_dispatch():
            deadline = time.monotonic() + 1.0
            while not stdin.getvalue() and time.monotonic() < deadline:
                time.sleep(0.005)
            cancel_event.set()

        canceller = threading.Thread(target=cancel_after_dispatch)
        canceller.start()
        try:
            with self.assertRaises(MCPRequestCancelled):
                probe._request(
                    managed,
                    reader,
                    23,
                    "tools/call",
                    {"name": "slow_tool"},
                    time.monotonic() + 2.0,
                    cancel_event=cancel_event,
                )
        finally:
            canceller.join(timeout=1)

        messages = [json.loads(line) for line in stdin.getvalue().splitlines()]
        self.assertEqual(messages[0]["method"], "tools/call")
        self.assertEqual(messages[1]["method"], "notifications/cancelled")
        self.assertEqual(messages[1]["params"]["requestId"], 23)

    def test_legacy_initialize_timeout_does_not_send_cancellation_notification(self):
        probe = MCPStdioProbe(
            config_service=object(),
            request_timeout=0.01,
            total_timeout=1.0,
        )
        stdin = io.StringIO()
        managed = SimpleNamespace(
            server_id="initialize-timeout-fixture",
            process=SimpleNamespace(
                poll=lambda: None,
                stdin=stdin,
            ),
            is_running=True,
            diagnostics=lambda: [],
        )
        reader = SimpleNamespace(
            events=queue.Queue(),
            expect=Mock(),
        )

        with self.assertRaises(MCPRequestTimeout):
            probe._request(
                managed,
                reader,
                2,
                "initialize",
                {},
                time.monotonic() + 1.0,
                cancellable=False,
            )

        messages = [
            json.loads(line)
            for line in stdin.getvalue().splitlines()
        ]
        self.assertEqual([message["method"] for message in messages], ["initialize"])

    def test_modern_server_discover_negotiates_per_request_metadata(self):
        _, supervisor, probe, server = self._fixture(make_modern_server_script())

        result = probe.discover_tools(server["id"])

        self.assertEqual(result.protocol_era, "modern")
        self.assertEqual(result.protocol_version, "2026-07-28")
        self.assertEqual(result.total_tools, 1)
        self.assertEqual(result.page_count, 1)
        self.assertEqual([tool["name"] for tool in result.tools], ["modern_read"])
        self.assertIsNone(supervisor.get(server["id"]))

    def test_persistent_connection_sends_requests_with_negotiated_protocol_metadata(self):
        _, supervisor, probe, server = self._fixture(make_modern_persistent_server_script())
        connection = probe.open_connection(server["id"])

        self.assertTrue(connection.is_running)
        self.assertEqual(connection.protocol_era, "modern")
        self.assertEqual(connection.tools[0]["name"], "persistent_tool")
        self.assertEqual(connection.request("ping", {"echo": "ok"}), {"pong": True})
        self.assertIs(supervisor.get(server["id"]), connection.managed)

        with self.assertRaisesRegex(MCPStdioProbeError, "metadata is managed"):
            connection.request("ping", {"_meta": {"override": True}})

        connection.close()
        connection.close()
        self.assertFalse(connection.is_running)
        self.assertIsNone(supervisor.get(server["id"]))
        with self.assertRaisesRegex(MCPStdioProbeError, "connection is closed"):
            connection.request("ping")

    def test_persistent_connection_does_not_apply_discovery_budget_to_later_tool_calls(self):
        _, supervisor, probe, server = self._fixture(
            make_modern_large_response_server_script()
        )
        connection = probe.open_connection(server["id"])
        try:
            self.assertTrue(connection.reader._discovery_output_active)
            for index in range(18):
                result = connection.request("tools/call", {"name": "large_result_tool", "arguments": {"sequence": index}})
                self.assertEqual(len(result["content"]), 480 * 1024)
            self.assertTrue(connection.is_running)
            self.assertFalse(connection.reader._discovery_output_active)
        finally:
            connection.close()
        self.assertIsNone(supervisor.get(server["id"]))

    def test_repeated_cursor_is_rejected_and_process_is_stopped(self):
        _, supervisor, probe, server = self._fixture(
            make_server_script(repeat_cursor=True)
        )

        with self.assertRaisesRegex(MCPStdioProbeError, "repeated a tools/list cursor"):
            probe.discover_tools(server["id"])

        self.assertIsNone(supervisor.get(server["id"]))

    def test_malformed_stdout_is_rejected_and_process_is_stopped(self):
        _, supervisor, probe, server = self._fixture(
            make_server_script(malformed_json=True)
        )

        with self.assertRaisesRegex(MCPStdioProbeError, "non-JSON data"):
            probe.discover_tools(server["id"])

        self.assertIsNone(supervisor.get(server["id"]))

    def test_disabled_server_is_not_started(self):
        service, supervisor, probe, server = self._fixture(make_server_script())
        service.update_server(server["id"], {"enabled": False})

        with self.assertRaisesRegex(MCPStdioProbeError, "disabled"):
            probe.discover_tools(server["id"])

        self.assertIsNone(supervisor.get(server["id"]))

    def test_http_server_is_not_started_by_stdio_probe(self):
        service, supervisor, probe, server = self._fixture(make_server_script())
        service.update_server(
            server["id"],
            {
                "transport": "http",
                "url": "http://127.0.0.1:8765/mcp",
            },
        )

        with self.assertRaisesRegex(MCPStdioProbeError, "Only local stdio"):
            probe.discover_tools(server["id"])

        self.assertIsNone(supervisor.get(server["id"]))


if __name__ == "__main__":
    unittest.main()
