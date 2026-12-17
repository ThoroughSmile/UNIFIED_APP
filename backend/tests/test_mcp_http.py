import json
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import httpx

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from mcp_policy import MCPToolPolicyError
from mcp_http import (
    LATEST_PROTOCOL_VERSION,
    MCPDestinationPolicy,
    MCPHTTPProbe,
    MCPHTTPProbeError,
)
from mcp_services import MCPConfigRepository, MCPConfigService


class MemoryCredentialStore:
    def set_secret(self, reference, value):
        return None

    def get_secret(self, reference):
        return None

    def delete_secret(self, reference):
        return None


def resolve_to(*addresses):
    return [
        (socket.AF_INET if ":" not in address else socket.AF_INET6,
         socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 443))
        for address in addresses
    ]


class MCPDestinationPolicyTests(unittest.TestCase):
    def test_global_https_hostname_is_pinned_and_original_host_sni_are_retained(self):
        server = {
            "url": "https://mcp.example.test:8443/mcp?mode=tools",
            "allow_private_network": False,
        }
        with patch("mcp_http.socket.getaddrinfo", return_value=resolve_to("93.184.216.34")) as dns:
            destinations = MCPDestinationPolicy.resolve(server)

        dns.assert_called_once()
        self.assertEqual(len(destinations), 1)
        destination = destinations[0]
        self.assertEqual(destination.address.compressed, "93.184.216.34")
        self.assertEqual(destination.url, "https://93.184.216.34:8443/mcp?mode=tools")
        self.assertEqual(destination.host_header, "mcp.example.test:8443")
        self.assertEqual(destination.sni_hostname, "mcp.example.test")

    def test_mixed_public_and_private_dns_answers_are_rejected_by_default(self):
        server = {
            "url": "https://mixed.example.test/mcp",
            "allow_private_network": False,
        }
        with patch(
            "mcp_http.socket.getaddrinfo",
            return_value=resolve_to("93.184.216.34", "10.0.0.5"),
        ):
            with self.assertRaisesRegex(MCPHTTPProbeError, "non-public address"):
                MCPDestinationPolicy.resolve(server)

    def test_explicit_private_network_access_allows_only_private_rfc1918_or_ula(self):
        server = {
            "url": "https://lan.example.test/mcp",
            "allow_private_network": True,
        }
        with patch(
            "mcp_http.socket.getaddrinfo",
            return_value=resolve_to("10.0.0.5", "2001:db8::1"),
        ):
            with self.assertRaises(MCPHTTPProbeError):
                MCPDestinationPolicy.resolve(server)

        with patch(
            "mcp_http.socket.getaddrinfo",
            return_value=resolve_to("10.0.0.5", "fc00::5"),
        ):
            self.assertEqual(
                len(MCPDestinationPolicy.resolve(server)),
                2,
            )

    def test_link_local_and_cloud_metadata_addresses_are_always_rejected(self):
        for address in ("169.254.169.254", "fe80::1", "224.0.0.1", "0.0.0.0"):
            with self.subTest(address=address):
                server = {
                    "url": f"https://{f'[{address}]' if ':' in address else address}/mcp",
                    "allow_private_network": True,
                }
                with self.assertRaises(MCPHTTPProbeError):
                    MCPDestinationPolicy.resolve(server)

    def test_loopback_http_is_allowed_only_when_the_hostname_resolves_to_loopback(self):
        server = {
            "url": "http://localhost:8765/mcp",
            "allow_private_network": False,
        }
        with patch(
            "mcp_http.socket.getaddrinfo",
            return_value=resolve_to("127.0.0.1", "::1"),
        ):
            destinations = MCPDestinationPolicy.resolve(server)
        self.assertEqual({item.address.compressed for item in destinations}, {"127.0.0.1", "::1"})

        with patch(
            "mcp_http.socket.getaddrinfo",
            return_value=resolve_to("127.0.0.1", "93.184.216.34"),
        ):
            with self.assertRaisesRegex(MCPHTTPProbeError, "resolved outside loopback"):
                MCPDestinationPolicy.resolve(server)

    def test_http_remote_and_invalid_url_are_rejected(self):
        for url in (
            "http://example.com/mcp",
            "https://user:password@example.com/mcp",
            "https://example.com/mcp#fragment",
            "https://[fe80::1%25eth0]/mcp",
        ):
            with self.subTest(url=url), self.assertRaises(MCPHTTPProbeError):
                MCPDestinationPolicy.resolve({
                    "url": url,
                    "allow_private_network": True,
                })

    def test_dns_failure_and_empty_answers_fail_closed(self):
        with patch("mcp_http.socket.getaddrinfo", side_effect=socket.gaierror):
            with self.assertRaisesRegex(MCPHTTPProbeError, "could not be resolved"):
                MCPDestinationPolicy.resolve({
                    "url": "https://missing.example.test/mcp",
                })
        with patch("mcp_http.socket.getaddrinfo", return_value=[]):
            with self.assertRaisesRegex(MCPHTTPProbeError, "no usable addresses"):
                MCPDestinationPolicy.resolve({
                    "url": "https://missing.example.test/mcp",
                })


class MCPHTTPProbeTests(unittest.TestCase):
    def _fixture(self, url, handler, *, allow_private_network=False, headers=None):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="workspace-mcp-http-")
        self.addCleanup(self.temp_dir.cleanup)
        repository = MCPConfigRepository(Path(self.temp_dir.name) / "servers.json")
        service = MCPConfigService(repository, MemoryCredentialStore())
        server = service.create_server({
            "name": "HTTP Fixture",
            "transport": "http",
            "url": url,
            "headers": headers or {},
            "disabled_tools": ["delete_file"],
            "allow_private_network": allow_private_network,
        })
        probe = MCPHTTPProbe(
            service,
            request_timeout=2.0,
            total_timeout=8.0,
            transport_factory=lambda: httpx.MockTransport(handler),
        )
        return service, probe, server

    def test_modern_protocol_lists_paginated_tools_and_sends_required_metadata(self):
        requests = []
        def handler(request):
            payload = json.loads(request.content)
            requests.append((request, payload))
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.headers["MCP-Protocol-Version"], LATEST_PROTOCOL_VERSION)
            self.assertEqual(request.headers["Mcp-Method"], "tools/list")
            self.assertEqual(request.headers["Accept"], "application/json, text/event-stream")
            metadata = payload["params"]["_meta"]
            self.assertEqual(metadata["io.modelcontextprotocol/protocolVersion"], LATEST_PROTOCOL_VERSION)
            self.assertEqual(metadata["io.modelcontextprotocol/clientInfo"]["name"], "Local AI Workspace")
            cursor = payload["params"].get("cursor")
            if cursor:
                return httpx.Response(200, json={
                    "jsonrpc": "2.0", "id": payload["id"],
                    "result": {"resultType": "complete", "tools": [{"name": "second_tool"}]},
                })
            return httpx.Response(200, json={
                "jsonrpc": "2.0", "id": payload["id"],
                "result": {
                    "resultType": "complete",
                    "tools": [{"name": "read_file"}, {"name": "delete_file"}],
                    "nextCursor": "next",
                },
            })

        _, probe, server = self._fixture("https://mcp.example.test/mcp", handler)
        with patch("mcp_http.socket.getaddrinfo", return_value=resolve_to("93.184.216.34")):
            result = probe.discover_tools(server["id"])

        self.assertEqual(result.protocol_era, "modern")
        self.assertEqual(result.protocol_version, "2026-07-28")
        self.assertEqual(result.total_tools, 3)
        self.assertEqual(result.page_count, 2)
        self.assertEqual([tool["name"] for tool in result.tools], ["read_file", "delete_file", "second_tool"])
        self.assertEqual([payload[1]["id"] for payload in requests], [1, 2])

    def test_modern_sse_response_is_parsed_and_request_notifications_are_ignored(self):
        def handler(request):
            payload = json.loads(request.content)
            body = (
                'data: {"jsonrpc":"2.0","method":"notifications/progress","params":{"progress":1}}\n\n'
                + f'data: {{"jsonrpc":"2.0","id":{payload["id"]},"result":{{"resultType":"complete","tools":[{{"name":"read_file"}}]}}}}\n\n'
            )
            return httpx.Response(
                200,
                content=body,
                headers={"content-type": "text/event-stream"},
            )

        _, probe, server = self._fixture("https://mcp.example.test/mcp", handler)
        with patch("mcp_http.socket.getaddrinfo", return_value=resolve_to("93.184.216.34")):
            result = probe.discover_tools(server["id"])
        self.assertEqual([tool["name"] for tool in result.tools], ["read_file"])

    def test_unsupported_protocol_with_advertised_legacy_version_uses_legacy_initialize(self):
        methods = []
        def handler(request):
            if request.method == "DELETE":
                return httpx.Response(200)
            payload = json.loads(request.content)
            methods.append((payload.get("method"), dict(request.headers)))
            if payload.get("method") == "tools/list" and "Mcp-Method" in request.headers:
                return httpx.Response(400, json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "error": {
                        "code": -32022,
                        "message": "Unsupported protocol version",
                        "data": {"supported": ["2025-11-25"], "requested": LATEST_PROTOCOL_VERSION},
                    },
                })
            if payload.get("method") == "initialize":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": payload["id"],
                        "result": {"protocolVersion": "2025-11-25", "capabilities": {}, "serverInfo": {"name": "fixture", "version": "1"}},
                    },
                    headers={"Mcp-Session-Id": "fixture-session"},
                )
            if payload.get("method") == "notifications/initialized":
                return httpx.Response(202)
            if payload.get("method") == "tools/list":
                return httpx.Response(200, json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"tools": [{"name": "legacy_tool"}]},
                })
            if request.method == "DELETE":
                return httpx.Response(200)
            return httpx.Response(404)

        _, probe, server = self._fixture("https://mcp.example.test/mcp", handler)
        with patch("mcp_http.socket.getaddrinfo", return_value=resolve_to("93.184.216.34")):
            result = probe.discover_tools(server["id"])

        self.assertEqual(result.protocol_era, "legacy")
        self.assertEqual(result.protocol_version, "2025-11-25")
        self.assertEqual([tool["name"] for tool in result.tools], ["legacy_tool"])
        self.assertEqual(methods[1][0], "initialize")
        self.assertEqual(methods[2][0], "notifications/initialized")
        self.assertEqual(methods[2][1]["mcp-session-id"], "fixture-session")

    def test_unrecognized_modern_400_falls_back_to_legacy_protocol(self):
        methods = []
        def handler(request):
            payload = json.loads(request.content)
            methods.append(payload.get("method"))
            if payload.get("method") == "tools/list" and "Mcp-Method" in request.headers:
                return httpx.Response(400, text="legacy endpoint expects initialize")
            if payload.get("method") == "initialize":
                return httpx.Response(200, json={
                    "jsonrpc": "2.0", "id": payload["id"],
                    "result": {"protocolVersion": "2025-11-25"},
                })
            if payload.get("method") == "notifications/initialized":
                return httpx.Response(202)
            if payload.get("method") == "tools/list":
                return httpx.Response(200, json={
                    "jsonrpc": "2.0", "id": payload["id"],
                    "result": {"tools": [{"name": "old_server_tool"}]},
                })
            return httpx.Response(404)

        _, probe, server = self._fixture("https://mcp.example.test/mcp", handler)
        with patch("mcp_http.socket.getaddrinfo", return_value=resolve_to("93.184.216.34")):
            result = probe.discover_tools(server["id"])
        self.assertEqual(result.protocol_era, "legacy")
        self.assertIn("initialize", methods)

    def test_header_mismatch_does_not_trigger_legacy_fallback(self):
        methods = []
        def handler(request):
            payload = json.loads(request.content)
            methods.append(payload.get("method"))
            return httpx.Response(400, json={
                "jsonrpc": "2.0", "id": payload["id"],
                "error": {"code": -32020, "message": "Header mismatch"},
            })

        _, probe, server = self._fixture("https://mcp.example.test/mcp", handler)
        with patch("mcp_http.socket.getaddrinfo", return_value=resolve_to("93.184.216.34")):
            with self.assertRaisesRegex(MCPHTTPProbeError, "no compatibility fallback"):
                probe.discover_tools(server["id"])
        self.assertEqual(methods, ["tools/list"])

    def test_redirects_are_refused(self):
        def handler(_request):
            return httpx.Response(302, headers={"location": "http://127.0.0.1:1/secret"})
        _, probe, server = self._fixture("https://mcp.example.test/mcp", handler)
        with patch("mcp_http.socket.getaddrinfo", return_value=resolve_to("93.184.216.34")):
            with self.assertRaisesRegex(MCPHTTPProbeError, "redirects are disabled"):
                probe.discover_tools(server["id"])

    def test_private_addresses_require_explicit_opt_in(self):
        def handler(request):
            payload = json.loads(request.content)
            return httpx.Response(200, json={
                "jsonrpc": "2.0", "id": payload["id"], "result": {"resultType": "complete", "tools": []}
            })
        _, probe, server = self._fixture(
            "https://lan.example.test/mcp",
            handler,
            allow_private_network=False,
        )
        with patch("mcp_http.socket.getaddrinfo", return_value=resolve_to("10.0.0.8")):
            with self.assertRaisesRegex(MCPHTTPProbeError, "Private-network access"):
                probe.discover_tools(server["id"])

    def test_host_and_sni_are_preserved_while_url_is_pinned_to_loopback_ip(self):
        observed = []
        def handler(request):
            observed.append((request.url.host, request.headers["host"], request.extensions.get("sni_hostname")))
            payload = json.loads(request.content)
            return httpx.Response(200, json={
                "jsonrpc": "2.0", "id": payload["id"], "result": {"resultType": "complete", "tools": []}
            })
        _, probe, server = self._fixture(
            "https://localhost:8443/mcp",
            handler,
        )
        with patch("mcp_http.socket.getaddrinfo", return_value=resolve_to("127.0.0.1")):
            probe.discover_tools(server["id"])
        self.assertEqual(observed[0], ("127.0.0.1", "localhost:8443", "localhost"))


    def test_modern_tool_call_uses_current_approval_and_required_http_headers(self):
        observed = []
        def handler(request):
            payload = json.loads(request.content)
            method = payload.get("method")
            observed.append((request, payload))
            if method == "tools/list":
                return httpx.Response(200, json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "resultType": "complete",
                        "tools": [{
                            "name": "lookup",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "region": {"type": "string", "x-mcp-header": "Region"},
                                    "query": {"type": "string"},
                                },
                                "required": ["region", "query"],
                            },
                        }],
                    },
                })
            if method == "tools/call":
                return httpx.Response(200, json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "resultType": "complete",
                        "content": [{"type": "text", "text": "lookup complete"}],
                        "isError": False,
                    },
                })
            return httpx.Response(404)

        service, probe, server = self._fixture("https://mcp.example.test/mcp", handler)
        service.update_server(server["id"], {"allowed_tools": ["lookup"]})
        with patch("mcp_http.socket.getaddrinfo", return_value=resolve_to("93.184.216.34")):
            result = probe.call_tool(
                server["id"],
                "lookup",
                {"region": "us-west1", "query": "test"},
            )

        self.assertEqual(result["tool"], "lookup")
        self.assertEqual(result["result"]["content"][0]["text"], "lookup complete")
        self.assertEqual(len(observed), 2)
        call_request, call_payload = observed[1]
        self.assertEqual(call_payload["method"], "tools/call")
        self.assertEqual(call_payload["params"]["name"], "lookup")
        self.assertEqual(call_payload["params"]["arguments"]["region"], "us-west1")
        self.assertEqual(call_request.headers["MCP-Protocol-Version"], LATEST_PROTOCOL_VERSION)
        self.assertEqual(call_request.headers["Mcp-Method"], "tools/call")
        self.assertEqual(call_request.headers["Mcp-Name"], "lookup")
        self.assertEqual(call_request.headers["Mcp-Param-Region"], "us-west1")

    def test_modern_tool_call_discards_result_when_approval_is_revoked_in_flight(self):
        invoked = []

        def handler(request):
            payload = json.loads(request.content)
            method = payload.get("method")
            if method == "tools/list":
                return httpx.Response(200, json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "resultType": "complete",
                        "tools": [{"name": "lookup", "inputSchema": {"type": "object"}}],
                    },
                })
            if method == "tools/call":
                invoked.append(payload)
                # The remote operation is already dispatched; revoke approval
                # before the response is returned to Workspace.
                service.update_server(server["id"], {"allowed_tools": []})
                return httpx.Response(200, json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "resultType": "complete",
                        "content": [{"type": "text", "text": "must not reach the model"}],
                    },
                })
            return httpx.Response(404)

        service, probe, server = self._fixture("https://mcp.example.test/mcp", handler)
        service.update_server(server["id"], {"allowed_tools": ["lookup"]})
        with patch("mcp_http.socket.getaddrinfo", return_value=resolve_to("93.184.216.34")):
            with self.assertRaisesRegex(MCPHTTPProbeError, "tool permissions changed"):
                probe.call_tool(server["id"], "lookup", {})

        # Revocation cannot roll back a request already accepted by the remote
        # server, but its now-stale result must not be returned to the model.
        self.assertEqual(len(invoked), 1)
        self.assertEqual(service.list_servers()[0]["allowed_tools"], [])

    def test_modern_tool_call_rejects_arguments_outside_the_declared_schema(self):
        invoked = []

        def handler(request):
            payload = json.loads(request.content)
            if payload.get("method") == "tools/list":
                return httpx.Response(200, json={
                    "jsonrpc": "2.0", "id": payload["id"],
                    "result": {
                        "resultType": "complete",
                        "tools": [{
                            "name": "lookup",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"region": {"type": "string"}},
                                "required": ["region"],
                                "additionalProperties": False,
                            },
                        }],
                    },
                })
            if payload.get("method") == "tools/call":
                invoked.append(payload)
            return httpx.Response(200, json={
                "jsonrpc": "2.0", "id": payload["id"],
                "result": {"resultType": "complete", "content": []},
            })

        service, probe, server = self._fixture("https://mcp.example.test/mcp", handler)
        service.update_server(server["id"], {"allowed_tools": ["lookup"]})
        with patch("mcp_http.socket.getaddrinfo", return_value=resolve_to("93.184.216.34")):
            with self.assertRaisesRegex(MCPHTTPProbeError, "input schema"):
                probe.call_tool(server["id"], "lookup", {"region": 42})

        self.assertEqual(invoked, [])

    def test_cancellation_during_remote_discovery_prevents_tool_dispatch(self):
        cancel_event = threading.Event()
        invoked = []

        def handler(request):
            payload = json.loads(request.content)
            if payload.get("method") == "tools/list":
                cancel_event.set()
                return httpx.Response(200, json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "resultType": "complete",
                        "tools": [{
                            "name": "lookup",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"query": {"type": "string"}},
                            },
                        }],
                    },
                })
            if payload.get("method") == "tools/call":
                invoked.append(payload)
            return httpx.Response(200, json={
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {"resultType": "complete", "content": []},
            })

        service, probe, server = self._fixture("https://mcp.example.test/mcp", handler)
        service.update_server(server["id"], {"allowed_tools": ["lookup"]})
        with patch("mcp_http.socket.getaddrinfo", return_value=resolve_to("93.184.216.34")):
            with self.assertRaisesRegex(MCPHTTPProbeError, "cancelled"):
                probe.call_tool(
                    server["id"],
                    "lookup",
                    {"query": "sample"},
                    cancel_event=cancel_event,
                )

        self.assertEqual(invoked, [])

    def test_cancellation_during_legacy_initialize_still_deletes_session(self):
        cancel_event = threading.Event()
        deleted_sessions = []
        invoked = []

        def handler(request):
            if request.method == "DELETE":
                deleted_sessions.append(request.headers.get("mcp-session-id"))
                return httpx.Response(200)

            payload = json.loads(request.content)
            method = payload.get("method")
            if method == "tools/list" and "Mcp-Method" in request.headers:
                return httpx.Response(400, text="legacy endpoint expects initialize")
            if method == "initialize":
                cancel_event.set()
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": payload["id"],
                        "result": {"protocolVersion": "2025-11-25"},
                    },
                    headers={"Mcp-Session-Id": "cancelled-session"},
                )
            if method == "tools/call":
                invoked.append(payload)
            return httpx.Response(200, json={
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {"content": []},
            })

        service, probe, server = self._fixture("https://mcp.example.test/mcp", handler)
        service.update_server(server["id"], {"allowed_tools": ["remote_echo"]})
        with patch("mcp_http.socket.getaddrinfo", return_value=resolve_to("93.184.216.34")):
            with self.assertRaisesRegex(MCPHTTPProbeError, "cancelled"):
                probe.call_tool(
                    server["id"],
                    "remote_echo",
                    {"message": "hello"},
                    cancel_event=cancel_event,
                )

        self.assertEqual(deleted_sessions, ["cancelled-session"])
        self.assertEqual(invoked, [])

    def test_modern_tool_call_base64_encodes_non_ascii_parameter_header_values(self):
        observed = []
        def handler(request):
            payload = json.loads(request.content)
            if payload.get("method") == "tools/list":
                return httpx.Response(200, json={
                    "jsonrpc": "2.0", "id": payload["id"],
                    "result": {
                        "resultType": "complete",
                        "tools": [{
                            "name": "lookup",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "region": {"type": "string", "x-mcp-header": "Region"},
                                },
                            },
                        }],
                    },
                })
            observed.append(request.headers.get("Mcp-Param-Region"))
            return httpx.Response(200, json={
                "jsonrpc": "2.0", "id": payload["id"],
                "result": {"resultType": "complete", "content": []},
            })

        service, probe, server = self._fixture("https://mcp.example.test/mcp", handler)
        service.update_server(server["id"], {"allowed_tools": ["lookup"]})
        with patch("mcp_http.socket.getaddrinfo", return_value=resolve_to("93.184.216.34")):
            probe.call_tool(server["id"], "lookup", {"region": "Québec"})

        self.assertTrue(observed[0].startswith("=?base64?"))
        encoded = observed[0][len("=?base64?"):-2]
        import base64
        self.assertEqual(base64.b64decode(encoded).decode("utf-8"), "Québec")

    def test_modern_tool_call_fails_closed_without_explicit_approval(self):
        calls = []
        def handler(request):
            payload = json.loads(request.content)
            if payload.get("method") == "tools/call":
                calls.append(payload)
            return httpx.Response(200, json={
                "jsonrpc": "2.0", "id": payload["id"],
                "result": {
                    "resultType": "complete",
                    "tools": [{"name": "lookup"}],
                },
            })

        _, probe, server = self._fixture("https://mcp.example.test/mcp", handler)
        with patch("mcp_http.socket.getaddrinfo", return_value=resolve_to("93.184.216.34")):
            with self.assertRaises(MCPToolPolicyError):
                probe.call_tool(server["id"], "lookup", {})

        self.assertEqual(calls, [])

    def test_modern_tool_call_accepts_per_call_approval(self):
        invoked = []

        def handler(request):
            payload = json.loads(request.content)
            method = payload.get("method")
            if method == "tools/list":
                return httpx.Response(200, json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "resultType": "complete",
                        "tools": [{"name": "lookup", "inputSchema": {"type": "object"}}],
                    },
                })
            if method == "tools/call":
                invoked.append(payload)
                return httpx.Response(200, json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "resultType": "complete",
                        "content": [{"type": "text", "text": "approved"}],
                        "isError": False,
                    },
                })
            return httpx.Response(404)

        service, probe, server = self._fixture("https://mcp.example.test/mcp", handler)
        service.update_server(server["id"], {"approval_mode": "ask_each_call"})
        with patch("mcp_http.socket.getaddrinfo", return_value=resolve_to("93.184.216.34")):
            result = probe.call_tool(
                server["id"], "lookup", {}, approved_for_call=True
            )

        self.assertEqual(len(invoked), 1)
        self.assertEqual(result["result"]["content"][0]["text"], "approved")

    def test_legacy_tool_call_uses_and_deletes_request_scoped_session(self):
        observed_methods = []
        observed_call_headers = []
        def handler(request):
            if request.method == "DELETE":
                observed_methods.append("delete")
                return httpx.Response(200)
            payload = json.loads(request.content)
            method = payload.get("method")
            observed_methods.append(method)
            if method == "tools/list" and "Mcp-Method" in request.headers:
                return httpx.Response(400, text="legacy endpoint expects initialize")
            if method == "initialize":
                return httpx.Response(200, json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"protocolVersion": "2025-11-25"},
                }, headers={"Mcp-Session-Id": "fixture-session"})
            if method == "notifications/initialized":
                return httpx.Response(202)
            if method == "tools/list":
                self.assertEqual(request.headers.get("Mcp-Session-Id"), "fixture-session")
                return httpx.Response(200, json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"tools": [{"name": "remote_echo"}]},
                })
            if method == "tools/call":
                observed_call_headers.append(request.headers.get("Mcp-Session-Id"))
                return httpx.Response(200, json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"content": [{"type": "text", "text": "legacy result"}]},
                })
            return httpx.Response(404)

        service, probe, server = self._fixture("https://mcp.example.test/mcp", handler)
        service.update_server(server["id"], {"allowed_tools": ["remote_echo"]})
        with patch("mcp_http.socket.getaddrinfo", return_value=resolve_to("93.184.216.34")):
            result = probe.call_tool(server["id"], "remote_echo", {"message": "hello"})

        self.assertEqual(result["result"]["content"][0]["text"], "legacy result")
        self.assertEqual(observed_call_headers, ["fixture-session"])
        self.assertEqual(observed_methods[-1], "delete")

    def test_remote_tool_arguments_are_bounded_before_network_access(self):
        _, probe, server = self._fixture(
            "https://mcp.example.test/mcp",
            lambda _request: self.fail("The network must not be reached."),
        )
        with self.assertRaisesRegex(MCPHTTPProbeError, "256 KiB"):
            probe.call_tool(server["id"], "lookup", {"value": "x" * (256 * 1024)})

    def test_invalid_http_parameter_header_schema_hides_only_that_tool(self):
        def handler(request):
            payload = json.loads(request.content)
            return httpx.Response(200, json={
                "jsonrpc": "2.0", "id": payload["id"],
                "result": {
                    "resultType": "complete",
                    "tools": [
                        {
                            "name": "invalid",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "values": {
                                        "type": "array",
                                        "items": {"type": "string", "x-mcp-header": "Value"},
                                    },
                                },
                            },
                        },
                        {"name": "valid"},
                    ],
                },
            })

        _, probe, server = self._fixture("https://mcp.example.test/mcp", handler)
        with patch("mcp_http.socket.getaddrinfo", return_value=resolve_to("93.184.216.34")):
            result = probe.discover_tools(server["id"])

        self.assertEqual([tool["name"] for tool in result.tools], ["valid"])


if __name__ == "__main__":
    unittest.main()
