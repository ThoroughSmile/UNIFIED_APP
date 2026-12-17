"""Secure one-shot Streamable HTTP MCP discovery and approved tool invocation.

The client prefers the 2026-07-28 per-request metadata protocol, then supports
legacy 2025-era initialize/session servers. Every connection is pinned to an
IP address validated from a single DNS resolution. Redirects and environment
proxies are disabled. Remote sessions are request-scoped and always closed.
"""
from __future__ import annotations

import base64
import ipaddress
import json
import re
import socket
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from mcp_policy import MCPToolPolicy, MCPToolPolicyError
from mcp_schema import MCPToolSchemaError, validate_tool_arguments, validate_tool_schema
from mcp_services import (
    CredentialStoreError,
    MCPConfigError,
    MCPServerValidator,
)


LATEST_PROTOCOL_VERSION = "2026-07-28"
LEGACY_PROTOCOL_VERSIONS = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
)
CLIENT_NAME = "Local AI Workspace"
CLIENT_VERSION = "0.3.0"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_REQUEST_BYTES = 256 * 1024
MAX_TOOL_ARGUMENT_BYTES = 256 * 1024
MAX_TOOL_RESULT_BYTES = 512 * 1024
MAX_SAFE_INTEGER = (2 ** 53) - 1
MAX_TOOL_PAGES = 100
MAX_DISCOVERED_TOOLS = 5_000
MAX_DNS_ANSWERS = 16
MAX_HTTP_HEADERS = 100
MAX_HTTP_HEADER_VALUE = 8_192
MAX_TOTAL_TIMEOUT = 120.0
RESERVED_REQUEST_HEADERS = {
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "proxy-authorization",
    "proxy-connection",
    "accept",
    "content-type",
    "mcp-protocol-version",
    "mcp-method",
    "mcp-name",
    "mcp-session-id",
    "last-event-id",
    "origin",
}
_HEADER_NAME = re.compile(r"^[!#$%&'*+.^_\x60|~0-9A-Za-z-]+$")
_PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(value)
    for value in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "fc00::/7",
    )
)


class MCPHTTPProbeError(RuntimeError):
    """A remote MCP endpoint failed validation, discovery, or protocol checks."""


@dataclass(frozen=True)
class PinnedDestination:
    """One validated socket destination while retaining the configured host identity."""

    address: ipaddress.IPv4Address | ipaddress.IPv6Address
    url: str
    host_header: str
    sni_hostname: str | None


@dataclass(frozen=True)
class MCPHTTPDiscoveryResult:
    server_id: str
    protocol_version: str
    protocol_era: str
    tools: list[dict[str, Any]]
    total_tools: int
    page_count: int


@dataclass(frozen=True)
class HTTPResult:
    status_code: int
    headers: Mapping[str, str]
    body: bytes


class MCPDestinationPolicy:
    """Resolve all DNS answers, reject unsafe destinations, and pin the socket IP."""

    @staticmethod
    def _is_allowed_private(
        address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    ) -> bool:
        normalized = address.ipv4_mapped if isinstance(address, ipaddress.IPv6Address) else None
        target = normalized or address
        return any(
            target.version == network.version and target in network
            for network in _PRIVATE_NETWORKS
        )

    @classmethod
    def _validate_address(
        cls,
        address: ipaddress.IPv4Address | ipaddress.IPv6Address,
        *,
        loopback_endpoint: bool,
        allow_private_network: bool,
    ) -> None:
        if address.is_unspecified or address.is_multicast or address.is_link_local:
            raise MCPHTTPProbeError(
                "The configured MCP endpoint resolves to a prohibited special-purpose network address."
            )

        if loopback_endpoint:
            if not address.is_loopback:
                raise MCPHTTPProbeError(
                    "A loopback MCP hostname resolved outside loopback; discovery was blocked."
                )
            return

        if address.is_global:
            return
        if allow_private_network and cls._is_allowed_private(address):
            return
        raise MCPHTTPProbeError(
            "The configured MCP endpoint resolves to a non-public address. "
            "Private-network access must be explicitly enabled for a trusted LAN server."
        )

    @classmethod
    def resolve(cls, server: Mapping[str, Any]) -> list[PinnedDestination]:
        url_value = server.get("url")
        if not isinstance(url_value, str) or not url_value:
            raise MCPHTTPProbeError("The configured remote MCP URL is missing.")

        try:
            parsed = urlsplit(url_value)
            hostname = parsed.hostname
            port = parsed.port
        except ValueError as error:
            raise MCPHTTPProbeError("The configured remote MCP URL is invalid.") from error

        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or not hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or any(character.isspace() for character in url_value)
            or "%" in hostname
        ):
            raise MCPHTTPProbeError("The configured remote MCP URL is invalid.")

        allow_private = server.get("allow_private_network", False)
        if not isinstance(allow_private, bool):
            raise MCPHTTPProbeError("The remote MCP private-network setting is invalid.")

        try:
            literal = ipaddress.ip_address(hostname)
        except ValueError:
            literal = None

        loopback_endpoint = (
            hostname.casefold() == "localhost"
            or (literal is not None and literal.is_loopback)
        )
        if parsed.scheme == "http" and not loopback_endpoint:
            raise MCPHTTPProbeError(
                "Remote MCP endpoints must use HTTPS. Plain HTTP is allowed only for loopback endpoints."
            )

        if literal is not None:
            raw_addresses = [literal]
            tls_hostname = None
        else:
            try:
                dns_name = hostname.encode("idna").decode("ascii")
                answers = socket.getaddrinfo(
                    dns_name,
                    port or (443 if parsed.scheme == "https" else 80),
                    family=socket.AF_UNSPEC,
                    type=socket.SOCK_STREAM,
                    proto=socket.IPPROTO_TCP,
                )
            except (UnicodeError, OSError, socket.gaierror) as error:
                raise MCPHTTPProbeError(
                    "The remote MCP hostname could not be resolved."
                ) from error

            raw_addresses = []
            seen: set[str] = set()
            for answer in answers:
                sockaddr = answer[4]
                if not isinstance(sockaddr, tuple) or not sockaddr:
                    continue
                try:
                    address = ipaddress.ip_address(sockaddr[0].split("%", 1)[0])
                except ValueError:
                    continue
                if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
                    address = address.ipv4_mapped
                key = str(address)
                if key not in seen:
                    seen.add(key)
                    raw_addresses.append(address)
            tls_hostname = dns_name

        if not raw_addresses:
            raise MCPHTTPProbeError("The remote MCP hostname returned no usable addresses.")
        if len(raw_addresses) > MAX_DNS_ANSWERS:
            raise MCPHTTPProbeError("The remote MCP hostname returned too many IP addresses.")

        normalized_addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
        for address in raw_addresses:
            if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
                address = address.ipv4_mapped
            cls._validate_address(
                address,
                loopback_endpoint=loopback_endpoint,
                allow_private_network=allow_private,
            )
            normalized_addresses.append(address)

        # Prefer IPv4 for wider desktop/LAN compatibility, but never resolve again.
        normalized_addresses.sort(key=lambda address: 0 if address.version == 4 else 1)

        if ":" in hostname:
            host_for_header = f"[{hostname}]"
        else:
            host_for_header = hostname.encode("idna").decode("ascii")
        if port is not None:
            host_for_header = f"{host_for_header}:{port}"

        configured_url = httpx.URL(url_value)
        destinations: list[PinnedDestination] = []
        for address in normalized_addresses:
            pinned_url = str(configured_url.copy_with(host=address.compressed))
            destinations.append(
                PinnedDestination(
                    address=address,
                    url=pinned_url,
                    host_header=host_for_header,
                    sni_hostname=tls_hostname if parsed.scheme == "https" else None,
                )
            )
        return destinations


class _PinnedHTTPConnection:
    """HTTPX client pinned to one already-validated IP, with safe address fallback."""

    def __init__(
        self,
        destinations: list[PinnedDestination],
        *,
        timeout: httpx.Timeout,
        transport_factory: Callable[[], httpx.BaseTransport] | None = None,
    ):
        if not destinations:
            raise MCPHTTPProbeError("No validated remote MCP destination is available.")
        self.destinations = destinations
        self.timeout = timeout
        self.transport_factory = transport_factory
        self._selected_index: int | None = None
        self._client: httpx.Client | None = None

    def _new_client(self) -> httpx.Client:
        limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)
        if self.transport_factory is None:
            transport: httpx.BaseTransport = httpx.HTTPTransport(
                verify=True,
                trust_env=False,
                retries=0,
                limits=limits,
            )
        else:
            transport = self.transport_factory()
        return httpx.Client(
            transport=transport,
            timeout=self.timeout,
            follow_redirects=False,
            trust_env=False,
        )

    def send(
        self,
        method: str,
        *,
        headers: Mapping[str, str],
        content: bytes | None = None,
        deadline: float | None = None,
    ) -> httpx.Response:
        candidates = (
            [self._selected_index]
            if self._selected_index is not None
            else list(range(len(self.destinations)))
        )
        last_connect_error: Exception | None = None

        for index in candidates:
            destination = self.destinations[index]
            client = self._client
            new_client = client is None
            if new_client:
                client = self._new_client()

            request_headers = dict(headers)
            request_headers["Host"] = destination.host_header
            request_timeout = self.timeout
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if new_client:
                        client.close()
                    raise MCPHTTPProbeError("Remote MCP discovery exceeded its total time limit.")
                request_timeout = httpx.Timeout(
                    connect=min(self.timeout.connect, remaining),
                    read=min(self.timeout.read, remaining),
                    write=min(self.timeout.write, remaining),
                    pool=min(self.timeout.pool, remaining),
                )
            request = client.build_request(
                method,
                destination.url,
                headers=request_headers,
                content=content,
                timeout=request_timeout,
            )
            if destination.sni_hostname:
                request.extensions["sni_hostname"] = destination.sni_hostname

            try:
                response = client.send(request, stream=True)
            except (httpx.ConnectError, httpx.ConnectTimeout) as error:
                last_connect_error = error
                if new_client:
                    client.close()
                continue
            except httpx.HTTPError as error:
                if new_client:
                    client.close()
                raise MCPHTTPProbeError(
                    f"Could not connect to the configured remote MCP endpoint ({type(error).__name__})."
                ) from error

            if new_client:
                self._client = client
                self._selected_index = index
            return response

        error_type = type(last_connect_error).__name__ if last_connect_error else "ConnectError"
        raise MCPHTTPProbeError(
            f"Could not connect to any validated address for the remote MCP endpoint ({error_type})."
        ) from last_connect_error

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None


class MCPHTTPProbe:
    """Discover tools from a configured remote Streamable HTTP MCP endpoint."""

    def __init__(
        self,
        config_service: Any,
        *,
        request_timeout: float = 12.0,
        total_timeout: float = 60.0,
        transport_factory: Callable[[], httpx.BaseTransport] | None = None,
    ):
        if request_timeout <= 0 or total_timeout <= 0 or total_timeout > MAX_TOTAL_TIMEOUT:
            raise ValueError("Remote MCP discovery timeouts are outside the allowed range.")
        self.config_service = config_service
        self.request_timeout = request_timeout
        self.total_timeout = total_timeout
        self.transport_factory = transport_factory

    @staticmethod
    def _check_cancelled(cancel_event: Any | None) -> None:
        """Prevent additional remote requests after the requesting chat is cancelled."""
        if cancel_event is not None and cancel_event.is_set():
            raise MCPHTTPProbeError(
                "The remote MCP tool call was cancelled; no further requests will be sent."
            )

    def _load_server(self, server_id: str) -> dict[str, Any]:
        try:
            config = self.config_service.repository.load()
        except Exception as error:
            raise MCPHTTPProbeError("The MCP configuration could not be read.") from error

        servers = config.get("servers") if isinstance(config, dict) else None
        if not isinstance(servers, list):
            raise MCPHTTPProbeError("The MCP configuration has an invalid server list.")
        server = next(
            (
                item for item in servers
                if isinstance(item, dict) and item.get("id") == server_id
            ),
            None,
        )
        if server is None:
            raise MCPHTTPProbeError("The configured MCP server no longer exists.")
        if server.get("transport") != "http":
            raise MCPHTTPProbeError("Only remote HTTP MCP servers can be probed by this service.")
        if server.get("enabled") is not True:
            raise MCPHTTPProbeError("The MCP server is disabled.")

        try:
            MCPServerValidator.normalize(server, server)
        except MCPConfigError as error:
            raise MCPHTTPProbeError("The saved remote MCP definition is invalid.") from error
        return server

    @staticmethod
    def _same_runtime_definition(
        started: Mapping[str, Any],
        current: Mapping[str, Any],
    ) -> bool:
        for field in (
            "transport",
            "url",
            "allow_private_network",
            "credential_refs",
            "disabled_tools",
            "enabled",
        ):
            if started.get(field) != current.get(field):
                return False
        return True

    @staticmethod
    def _headers(credentials: Mapping[str, Any]) -> dict[str, str]:
        raw_headers = credentials.get("headers", {})
        if not isinstance(raw_headers, Mapping) or len(raw_headers) > MAX_HTTP_HEADERS:
            raise MCPHTTPProbeError("The saved remote MCP headers are invalid.")

        headers: dict[str, str] = {}
        seen_names: set[str] = set()
        for raw_name, raw_value in raw_headers.items():
            folded_name = raw_name.casefold() if isinstance(raw_name, str) else ""
            if (
                not isinstance(raw_name, str)
                or not _HEADER_NAME.fullmatch(raw_name)
                or folded_name in RESERVED_REQUEST_HEADERS
                or folded_name in seen_names
                or not isinstance(raw_value, str)
                or not raw_value.isascii()
                or any(ord(character) < 0x20 or ord(character) == 0x7F for character in raw_value)
                or len(raw_value) > MAX_HTTP_HEADER_VALUE
            ):
                raise MCPHTTPProbeError("A saved remote MCP header is invalid.")
            seen_names.add(folded_name)
            headers[raw_name] = raw_value
        return headers

    @staticmethod
    def _redact_value(value: Any, secrets: set[str]) -> Any:
        if isinstance(value, str):
            result = value
            for secret in sorted((item for item in secrets if item), key=len, reverse=True):
                result = result.replace(secret, "[REDACTED]")
            return result
        if isinstance(value, list):
            return [MCPHTTPProbe._redact_value(item, secrets) for item in value]
        if isinstance(value, dict):
            return {
                key: MCPHTTPProbe._redact_value(item, secrets)
                for key, item in value.items()
            }
        return value

    @staticmethod
    def _json_error(body: bytes) -> dict[str, Any] | None:
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            return None
        if (
            isinstance(payload, dict)
            and payload.get("jsonrpc") == "2.0"
            and isinstance(payload.get("error"), dict)
            and isinstance(payload["error"].get("code"), int)
        ):
            return payload
        return None

    def _read_response(self, response: httpx.Response, deadline: float | None = None) -> bytes:
        content_encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
        if content_encoding not in {"", "identity"}:
            raise MCPHTTPProbeError("The remote MCP returned a compressed body; identity encoding is required.")
        content_length = response.headers.get("Content-Length")
        if content_length:
            try:
                if int(content_length) > MAX_RESPONSE_BYTES:
                    raise MCPHTTPProbeError("The remote MCP response exceeded the 2 MiB safety limit.")
            except ValueError:
                raise MCPHTTPProbeError("The remote MCP returned an invalid Content-Length header.")

        body = bytearray()
        try:
            for chunk in response.iter_bytes():
                if deadline is not None and time.monotonic() >= deadline:
                    raise MCPHTTPProbeError("Remote MCP discovery exceeded its total time limit.")
                if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise MCPHTTPProbeError("The remote MCP response exceeded the 2 MiB safety limit.")
                body.extend(chunk)
        except httpx.HTTPError as error:
            raise MCPHTTPProbeError(
                f"The remote MCP response stream failed ({type(error).__name__})."
            ) from error
        if deadline is not None and time.monotonic() >= deadline:
            raise MCPHTTPProbeError("Remote MCP discovery exceeded its total time limit.")
        return bytes(body)

    def _post(
        self,
        connection: _PinnedHTTPConnection,
        credential_headers: Mapping[str, str],
        message: dict[str, Any],
        *,
        protocol_version: str | None,
        modern: bool,
        expect_response: bool = True,
        deadline: float | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> HTTPResult:
        try:
            encoded = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError) as error:
            raise MCPHTTPProbeError("The remote MCP request could not be encoded as JSON.") from error
        if len(encoded) > MAX_REQUEST_BYTES:
            raise MCPHTTPProbeError("The remote MCP request exceeded the 256 KiB safety limit.")

        headers = dict(credential_headers)
        headers.update(
            {
                "Accept": "application/json, text/event-stream",
                "Accept-Encoding": "identity",
                "Content-Type": "application/json",
                "User-Agent": f"{CLIENT_NAME}/{CLIENT_VERSION}",
            }
        )
        if protocol_version and (modern or protocol_version != "2025-03-26"):
            headers["MCP-Protocol-Version"] = protocol_version
        if modern:
            headers["Mcp-Method"] = str(message.get("method", ""))

        if extra_headers is not None:
            existing_names = {name.casefold() for name in headers}
            for name, value in extra_headers.items():
                folded_name = name.casefold() if isinstance(name, str) else ""
                if (
                    not isinstance(name, str)
                    or not _HEADER_NAME.fullmatch(name)
                    or folded_name in existing_names
                    or (folded_name in RESERVED_REQUEST_HEADERS and folded_name != "mcp-name")
                    or not isinstance(value, str)
                    or not value.isascii()
                    or any(not (character == "\\t" or 0x20 <= ord(character) <= 0x7E) for character in value)
                    or len(value) > MAX_HTTP_HEADER_VALUE
                ):
                    raise MCPHTTPProbeError("A protocol-derived remote MCP request header is invalid.")
                headers[name] = value
                existing_names.add(folded_name)

        response = connection.send(
            "POST",
            headers=headers,
            content=encoded,
            deadline=deadline,
        )
        try:
            status = response.status_code
            response_headers = dict(response.headers)
            if status in {301, 302, 303, 307, 308}:
                raise MCPHTTPProbeError("Remote MCP redirects are disabled for security.")
            body = self._read_response(response, deadline)

            if expect_response:
                if status < 200 or status >= 300:
                    return HTTPResult(status, response_headers, body)
                content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                if content_type not in {"application/json", "text/event-stream"}:
                    raise MCPHTTPProbeError("The remote MCP returned an unsupported response content type.")
            else:
                if status < 200 or status >= 300:
                    raise MCPHTTPProbeError(f"The remote MCP rejected a protocol notification (HTTP {status}).")
                if body:
                    raise MCPHTTPProbeError("The remote MCP returned a body for a protocol notification.")
            return HTTPResult(status, response_headers, body)
        finally:
            response.close()

    @staticmethod
    def _parse_jsonrpc_response(
        response: HTTPResult,
        request_id: int,
    ) -> dict[str, Any]:
        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        candidates: list[Any] = []

        if content_type == "application/json":
            try:
                candidates.append(json.loads(response.body.decode("utf-8")))
            except (UnicodeError, json.JSONDecodeError) as error:
                raise MCPHTTPProbeError("The remote MCP returned invalid JSON.") from error
        elif content_type == "text/event-stream":
            event_data: list[str] = []
            try:
                text_body = response.body.decode("utf-8")
            except UnicodeError as error:
                raise MCPHTTPProbeError("The remote MCP event stream was not valid UTF-8.") from error

            def flush_event() -> None:
                if not event_data:
                    return
                payload = "\n".join(event_data)
                event_data.clear()
                try:
                    candidates.append(json.loads(payload))
                except json.JSONDecodeError as error:
                    raise MCPHTTPProbeError("The remote MCP event stream contained invalid JSON.") from error

            for line in text_body.splitlines():
                if not line:
                    flush_event()
                elif line.startswith(":"):
                    continue
                elif line.startswith("data:"):
                    value = line.partition(":")[2]
                    if value.startswith(" "):
                        value = value[1:]
                    event_data.append(value)
            flush_event()
        else:
            raise MCPHTTPProbeError("The remote MCP response content type was not JSON or SSE.")

        for candidate in candidates:
            if not isinstance(candidate, dict) or candidate.get("jsonrpc") != "2.0":
                raise MCPHTTPProbeError("The remote MCP returned an invalid JSON-RPC message.")
            if "id" not in candidate:
                # Request-scoped SSE notifications are permitted before the final response.
                continue
            response_id = candidate.get("id")
            if type(response_id) is int and response_id == request_id:
                if "error" in candidate:
                    error = candidate.get("error")
                    code = error.get("code") if isinstance(error, dict) else None
                    raise MCPHTTPProbeError(
                        f"The remote MCP request failed"
                        + (f" (JSON-RPC code {code})." if isinstance(code, int) else ".")
                    )
                result = candidate.get("result")
                if not isinstance(result, dict):
                    raise MCPHTTPProbeError("The remote MCP returned an invalid JSON-RPC result.")
                return result

        raise MCPHTTPProbeError("The remote MCP response did not contain the expected JSON-RPC response.")

    @staticmethod
    def _modern_error(body: bytes, request_id: int) -> dict[str, Any] | None:
        payload = MCPHTTPProbe._json_error(body)
        if not payload:
            return None
        if type(payload.get("id")) is not int or payload.get("id") != request_id:
            return None
        code = payload["error"]["code"]
        return payload if code in {-32020, -32021, -32022} else None

    @staticmethod
    def _supported_legacy_version(error: Mapping[str, Any]) -> str | None:
        details = error.get("error")
        data = details.get("data") if isinstance(details, Mapping) else None
        supported = data.get("supported") if isinstance(data, Mapping) else None
        if not isinstance(supported, list):
            return None
        for version in LEGACY_PROTOCOL_VERSIONS:
            if version in supported:
                return version
        return None

    @staticmethod
    def _check_page(result: Mapping[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
        page = result.get("tools", [])
        if not isinstance(page, list):
            raise MCPHTTPProbeError("The remote MCP tools/list result did not contain a tools array.")
        tools = [tool for tool in page if isinstance(tool, dict)]
        cursor = result.get("nextCursor")
        if cursor is not None and not isinstance(cursor, str):
            raise MCPHTTPProbeError("The remote MCP returned an invalid tools/list cursor.")
        return tools, cursor or None

    def _discover_modern(
        self,
        connection: _PinnedHTTPConnection,
        credential_headers: Mapping[str, str],
        deadline: float,
        *,
        cancel_event: Any | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        tools: list[dict[str, Any]] = []
        seen_cursors: set[str] = set()
        cursor: str | None = None

        for request_id in range(1, MAX_TOOL_PAGES + 1):
            self._check_cancelled(cancel_event)
            if time.monotonic() >= deadline:
                raise MCPHTTPProbeError("Remote MCP discovery exceeded its total time limit.")
            metadata = {
                "io.modelcontextprotocol/protocolVersion": LATEST_PROTOCOL_VERSION,
                "io.modelcontextprotocol/clientInfo": {
                    "name": CLIENT_NAME,
                    "version": CLIENT_VERSION,
                },
                "io.modelcontextprotocol/clientCapabilities": {},
            }
            params: dict[str, Any] = {"_meta": metadata}
            if cursor:
                params["cursor"] = cursor
            message = {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "tools/list",
                "params": params,
            }
            response = self._post(
                connection,
                credential_headers,
                message,
                protocol_version=LATEST_PROTOCOL_VERSION,
                modern=True,
                deadline=deadline,
            )
            self._check_cancelled(cancel_event)
            if response.status_code == 400:
                modern_error = self._modern_error(response.body, request_id)
                if modern_error is None:
                    if request_id == 1:
                        raise _LegacyProtocolFallback()
                    raise MCPHTTPProbeError("The remote MCP rejected a paginated request.")
                code = modern_error["error"]["code"]
                if code == -32022:
                    legacy_version = self._supported_legacy_version(modern_error)
                    if request_id == 1 and legacy_version:
                        raise _LegacyProtocolFallback(legacy_version)
                if code == -32020:
                    raise MCPHTTPProbeError(
                        "The remote MCP rejected the required protocol headers; no compatibility fallback was attempted."
                    )
                if code == -32021:
                    raise MCPHTTPProbeError(
                        "The remote MCP requires a client capability that Workspace does not advertise."
                    )
                raise MCPHTTPProbeError("The remote MCP does not support a compatible protocol version.")
            if response.status_code < 200 or response.status_code >= 300:
                raise MCPHTTPProbeError(f"The remote MCP returned HTTP {response.status_code}.")

            result = self._parse_jsonrpc_response(response, request_id)
            if result.get("resultType") != "complete":
                raise MCPHTTPProbeError(
                    "The modern MCP tools/list response was not a complete result."
                )
            page, next_cursor = self._check_page(result)
            tools.extend(page)
            if len(tools) > MAX_DISCOVERED_TOOLS:
                raise MCPHTTPProbeError(
                    f"The remote MCP returned more than {MAX_DISCOVERED_TOOLS} tools."
                )
            if not next_cursor:
                return tools, request_id
            if next_cursor in seen_cursors:
                raise MCPHTTPProbeError("The remote MCP repeated a tools/list cursor; discovery was stopped.")
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        raise MCPHTTPProbeError(f"The remote MCP exceeded the {MAX_TOOL_PAGES}-page discovery limit.")

    def _legacy_post(
        self,
        connection: _PinnedHTTPConnection,
        credential_headers: Mapping[str, str],
        message: dict[str, Any],
        *,
        protocol_version: str | None,
        session_id: str | None,
        expect_response: bool = True,
        deadline: float | None = None,
    ) -> HTTPResult:
        headers = dict(credential_headers)
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        response = self._post(
            connection,
            credential_headers=headers,
            message=message,
            protocol_version=protocol_version,
            modern=False,
            expect_response=expect_response,
            deadline=deadline,
        )
        return response

    def _discover_legacy(
        self,
        connection: _PinnedHTTPConnection,
        credential_headers: Mapping[str, str],
        deadline: float,
        requested_version: str,
    ) -> tuple[list[dict[str, Any]], str, int]:
        session_id: str | None = None
        negotiated = requested_version
        try:
            initialized = self._legacy_post(
                connection,
                credential_headers,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": requested_version,
                        "capabilities": {},
                        "clientInfo": {
                            "name": CLIENT_NAME,
                            "version": CLIENT_VERSION,
                        },
                    },
                },
                protocol_version=None,
                session_id=None,
                deadline=deadline,
            )
            if initialized.status_code < 200 or initialized.status_code >= 300:
                raise MCPHTTPProbeError(
                    f"The remote MCP initialize request failed (HTTP {initialized.status_code})."
                )
            result = self._parse_jsonrpc_response(initialized, 1)
            negotiated_value = result.get("protocolVersion")
            if negotiated_value not in LEGACY_PROTOCOL_VERSIONS:
                raise MCPHTTPProbeError(
                    "The remote MCP negotiated an unsupported legacy protocol version."
                )
            negotiated = negotiated_value
            session_id = initialized.headers.get("mcp-session-id")

            self._legacy_post(
                connection,
                credential_headers,
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                protocol_version=negotiated,
                session_id=session_id,
                expect_response=False,
                deadline=deadline,
            )

            tools: list[dict[str, Any]] = []
            seen_cursors: set[str] = set()
            cursor: str | None = None
            page_count = 0
            for request_id in range(2, MAX_TOOL_PAGES + 2):
                if time.monotonic() >= deadline:
                    raise MCPHTTPProbeError(
                        "Remote MCP discovery exceeded its total time limit."
                    )
                page_count += 1
                params = {"cursor": cursor} if cursor else {}
                response = self._legacy_post(
                    connection,
                    credential_headers,
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "method": "tools/list",
                        "params": params,
                    },
                    protocol_version=negotiated,
                    session_id=session_id,
                    deadline=deadline,
                )
                if response.status_code < 200 or response.status_code >= 300:
                    raise MCPHTTPProbeError(
                        f"The remote MCP tools/list request failed (HTTP {response.status_code})."
                    )
                page_result = self._parse_jsonrpc_response(response, request_id)
                page, next_cursor = self._check_page(page_result)
                tools.extend(page)
                if len(tools) > MAX_DISCOVERED_TOOLS:
                    raise MCPHTTPProbeError(
                        f"The remote MCP returned more than {MAX_DISCOVERED_TOOLS} tools."
                    )
                if not next_cursor:
                    return tools, negotiated, page_count
                if next_cursor in seen_cursors:
                    raise MCPHTTPProbeError(
                        "The remote MCP repeated a tools/list cursor; discovery was stopped."
                    )
                seen_cursors.add(next_cursor)
                cursor = next_cursor

            raise MCPHTTPProbeError(
                f"The remote MCP exceeded the {MAX_TOOL_PAGES}-page discovery limit."
            )
        finally:
            if session_id:
                self._delete_legacy_session(
                    connection,
                    credential_headers,
                    negotiated,
                    session_id,
                )

    @staticmethod
    def _delete_legacy_session(
        connection: _PinnedHTTPConnection,
        credential_headers: Mapping[str, str],
        protocol_version: str,
        session_id: str,
    ) -> None:
        headers = dict(credential_headers)
        headers.update(
            {
                "Mcp-Session-Id": session_id,
                "User-Agent": f"{CLIENT_NAME}/{CLIENT_VERSION}",
            }
        )
        if protocol_version != "2025-03-26":
            headers["MCP-Protocol-Version"] = protocol_version
        try:
            response = connection.send(
                "DELETE",
                headers=headers,
                deadline=time.monotonic() + 2.0,
            )
            response.close()
        except (MCPHTTPProbeError, httpx.HTTPError):
            # Session deletion is best-effort; a server may not implement DELETE.
            return


    @staticmethod
    def _contains_header_annotation(value: Any) -> bool:
        if isinstance(value, Mapping):
            if "x-mcp-header" in value:
                return True
            return any(MCPHTTPProbe._contains_header_annotation(item) for item in value.values())
        if isinstance(value, list):
            return any(MCPHTTPProbe._contains_header_annotation(item) for item in value)
        return False

    @classmethod
    def _parameter_header_specs(cls, tool: Mapping[str, Any]) -> list[tuple[tuple[str, ...], str, str]]:
        """Validate the 2026 HTTP parameter-header schema extension."""
        schema = tool.get("inputSchema")
        if not isinstance(schema, Mapping):
            return []

        specs: list[tuple[tuple[str, ...], str, str]] = []
        seen_names: set[str] = set()

        def visit(node: Any, path: tuple[str, ...]) -> None:
            if not isinstance(node, Mapping):
                if cls._contains_header_annotation(node):
                    raise MCPHTTPProbeError("A remote MCP tool has an invalid HTTP parameter-header schema.")
                return

            if "x-mcp-header" in node:
                name = node.get("x-mcp-header")
                value_type = node.get("type")
                folded = name.casefold() if isinstance(name, str) else ""
                if (
                    not path
                    or not isinstance(name, str)
                    or not _HEADER_NAME.fullmatch(name)
                    or folded in seen_names
                    or value_type not in {"string", "integer", "boolean"}
                    or len(specs) >= 32
                ):
                    raise MCPHTTPProbeError("A remote MCP tool has an invalid HTTP parameter-header annotation.")
                seen_names.add(folded)
                specs.append((path, name, value_type))

            properties = node.get("properties")
            if properties is not None:
                if not isinstance(properties, Mapping):
                    raise MCPHTTPProbeError("A remote MCP tool has an invalid properties schema.")
                for property_name, property_schema in properties.items():
                    if not isinstance(property_name, str) or not isinstance(property_schema, Mapping):
                        if cls._contains_header_annotation(property_schema):
                            raise MCPHTTPProbeError("A remote MCP tool has an invalid HTTP parameter-header schema.")
                        continue
                    visit(property_schema, path + (property_name,))

            for key, value in node.items():
                if key != "properties" and cls._contains_header_annotation(value):
                    raise MCPHTTPProbeError(
                        "A remote MCP tool places an HTTP parameter-header annotation outside static properties."
                    )

        visit(schema, ())
        return specs

    @staticmethod
    def _encode_protocol_header_value(value: str) -> str:
        """Encode values that are not safe plain HTTP field values."""
        sentinel = value.startswith("=?base64?") and value.endswith("?=")
        plain_safe = (
            not sentinel
            and not value.startswith((" ", "\\t"))
            and not value.endswith((" ", "\\t"))
            and all(character == "\\t" or 0x20 <= ord(character) <= 0x7E for character in value)
        )
        if plain_safe:
            return value
        return "=?base64?" + base64.b64encode(value.encode("utf-8")).decode("ascii") + "?="

    @classmethod
    def _parameter_headers(
        cls,
        tool: Mapping[str, Any],
        arguments: Mapping[str, Any],
    ) -> dict[str, str]:
        headers: dict[str, str] = {}
        for path, header_name, value_type in cls._parameter_header_specs(tool):
            current: Any = arguments
            for part in path:
                if not isinstance(current, Mapping) or part not in current:
                    current = None
                    break
                current = current[part]
            if current is None:
                continue

            if value_type == "string":
                if not isinstance(current, str):
                    raise MCPHTTPProbeError("A remote MCP tool argument does not match its HTTP header schema.")
                value = current
            elif value_type == "integer":
                if (
                    isinstance(current, bool)
                    or not isinstance(current, int)
                    or abs(current) > MAX_SAFE_INTEGER
                ):
                    raise MCPHTTPProbeError("A remote MCP tool argument does not match its HTTP header schema.")
                value = str(current)
            else:
                if not isinstance(current, bool):
                    raise MCPHTTPProbeError("A remote MCP tool argument does not match its HTTP header schema.")
                value = "true" if current else "false"

            encoded = cls._encode_protocol_header_value(value)
            if len(encoded) > MAX_HTTP_HEADER_VALUE:
                raise MCPHTTPProbeError("A remote MCP tool parameter header exceeds the safety limit.")
            headers[f"Mcp-Param-{header_name}"] = encoded
        return headers

    @staticmethod
    def _filter_http_tools(server: Mapping[str, Any], tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        try:
            visible = MCPToolPolicy.filter_discoverable_tools(server, tools)
        except MCPToolPolicyError as error:
            raise MCPHTTPProbeError(str(error)) from error

        result: list[dict[str, Any]] = []
        for tool in visible:
            try:
                validate_tool_schema(tool.get("inputSchema"))
                MCPHTTPProbe._parameter_header_specs(tool)
            except (MCPHTTPProbeError, MCPToolSchemaError):
                # Unsafe input schemas or HTTP header annotations invalidate only that tool.
                continue
            result.append(tool)
        return result

    def _authorize_tool_call(
        self,
        server_id: str,
        started_server: Mapping[str, Any],
        credentials: Mapping[str, Any],
        tool_name: str,
        tools: list[dict[str, Any]],
        *,
        approved_for_call: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        current_server = self._load_server(server_id)
        if not self._same_runtime_definition(started_server, current_server):
            raise MCPHTTPProbeError(
                "The remote MCP definition changed during the request; discard this result and retry."
            )
        try:
            current_credentials = self.config_service.get_credentials(server_id)
        except CredentialStoreError:
            raise
        except Exception as error:
            raise MCPHTTPProbeError(
                "Saved remote MCP credentials could not be revalidated from the operating-system credential store."
            ) from error
        if current_credentials != credentials:
            raise MCPHTTPProbeError(
                "The remote MCP credentials changed during the request; discard this result and retry."
            )

        visible_tools = self._filter_http_tools(current_server, tools)
        MCPToolPolicy.authorize_tool_call(
            current_server, tool_name, visible_tools, approved_for_call=approved_for_call
        )
        selected = next((tool for tool in visible_tools if tool.get("name") == tool_name), None)
        if selected is None:
            raise MCPToolPolicyError("The requested remote MCP tool is not in the current inventory.")
        return current_server, selected

    def _finish_tool_call(
        self,
        server_id: str,
        tool_name: str,
        result: dict[str, Any],
        current_server: Mapping[str, Any],
        credentials: Mapping[str, Any],
    ) -> dict[str, Any]:
        latest_server = self._load_server(server_id)
        if latest_server != current_server:
            raise MCPHTTPProbeError(
                "The remote MCP definition or tool permissions changed during execution; discard the result."
            )
        try:
            latest_credentials = self.config_service.get_credentials(server_id)
        except CredentialStoreError:
            raise
        except Exception as error:
            raise MCPHTTPProbeError(
                "The remote MCP credentials could not be revalidated after execution."
            ) from error
        if latest_credentials != credentials:
            raise MCPHTTPProbeError(
                "The remote MCP credentials changed during execution; discard the result."
            )

        secrets = {
            value
            for values in credentials.values()
            if isinstance(values, Mapping)
            for value in values.values()
            if isinstance(value, str) and value
        }
        safe_result = self._redact_value(result, secrets)
        try:
            encoded = json.dumps(
                safe_result,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
        except (TypeError, ValueError) as error:
            raise MCPHTTPProbeError("The remote MCP tool returned a non-JSON result.") from error
        if len(encoded) > MAX_TOOL_RESULT_BYTES:
            raise MCPHTTPProbeError("The remote MCP tool result exceeded the 512 KiB safety limit.")
        return {"server_id": server_id, "tool": tool_name, "result": safe_result}

    def _call_modern_tool(
        self,
        connection: _PinnedHTTPConnection,
        credential_headers: Mapping[str, str],
        deadline: float,
        server_id: str,
        started_server: Mapping[str, Any],
        credentials: Mapping[str, Any],
        tool_name: str,
        arguments: dict[str, Any],
        tools: list[dict[str, Any]],
        page_count: int,
        cancel_event: Any | None = None,
        approved_for_call: bool = False,
    ) -> dict[str, Any]:
        current_server, tool = self._authorize_tool_call(
            server_id, started_server, credentials, tool_name, tools,
            approved_for_call=approved_for_call,
        )
        try:
            validate_tool_arguments(tool.get("inputSchema"), arguments)
        except MCPToolSchemaError as error:
            raise MCPHTTPProbeError(str(error)) from error
        self._check_cancelled(cancel_event)
        request_id = page_count + 1
        metadata = {
            "io.modelcontextprotocol/protocolVersion": LATEST_PROTOCOL_VERSION,
            "io.modelcontextprotocol/clientInfo": {
                "name": CLIENT_NAME,
                "version": CLIENT_VERSION,
            },
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        params = {
            "name": tool_name,
            "arguments": arguments,
            "_meta": metadata,
        }
        message = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": params,
        }
        extra_headers = {
            "Mcp-Name": self._encode_protocol_header_value(tool_name),
            **self._parameter_headers(tool, arguments),
        }
        response = self._post(
            connection,
            credential_headers,
            message,
            protocol_version=LATEST_PROTOCOL_VERSION,
            modern=True,
            deadline=deadline,
            extra_headers=extra_headers,
        )
        self._check_cancelled(cancel_event)
        if response.status_code == 400:
            modern_error = self._modern_error(response.body, request_id)
            if modern_error is not None:
                code = modern_error["error"]["code"]
                if code == -32020:
                    raise MCPHTTPProbeError(
                        "The remote MCP rejected the required request headers; refresh tool discovery before retrying."
                    )
                if code == -32021:
                    raise MCPHTTPProbeError(
                        "The remote MCP requires a client capability that Workspace does not advertise."
                    )
                raise MCPHTTPProbeError("The remote MCP rejected the tools/call protocol version.")
        if response.status_code < 200 or response.status_code >= 300:
            raise MCPHTTPProbeError(f"The remote MCP tools/call request failed (HTTP {response.status_code}).")
        result = self._parse_jsonrpc_response(response, request_id)
        result_type = result.get("resultType")
        if result_type != "complete":
            if result_type == "input_required":
                raise MCPHTTPProbeError(
                    "The remote MCP tool requires interactive input that Workspace does not support yet."
                )
            raise MCPHTTPProbeError("The remote MCP tools/call result was incomplete or invalid.")
        return self._finish_tool_call(server_id, tool_name, result, current_server, credentials)

    def _call_legacy_tool(
        self,
        connection: _PinnedHTTPConnection,
        credential_headers: Mapping[str, str],
        deadline: float,
        server_id: str,
        started_server: Mapping[str, Any],
        credentials: Mapping[str, Any],
        tool_name: str,
        arguments: dict[str, Any],
        requested_version: str,
        cancel_event: Any | None = None,
        approved_for_call: bool = False,
    ) -> dict[str, Any]:
        session_id: str | None = None
        negotiated = requested_version
        try:
            self._check_cancelled(cancel_event)
            initialized = self._legacy_post(
                connection,
                credential_headers,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": requested_version,
                        "capabilities": {},
                        "clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION},
                    },
                },
                protocol_version=None,
                session_id=None,
                deadline=deadline,
            )
            if initialized.status_code < 200 or initialized.status_code >= 300:
                raise MCPHTTPProbeError(
                    f"The remote MCP initialize request failed (HTTP {initialized.status_code})."
                )
            initialized_result = self._parse_jsonrpc_response(initialized, 1)
            negotiated_value = initialized_result.get("protocolVersion")
            if negotiated_value not in LEGACY_PROTOCOL_VERSIONS:
                raise MCPHTTPProbeError("The remote MCP negotiated an unsupported legacy protocol version.")
            negotiated = negotiated_value
            session_id = initialized.headers.get("mcp-session-id")
            # Capture the session ID before observing cancellation so finally
            # can still send DELETE and release a session created by initialize.
            self._check_cancelled(cancel_event)
            self._legacy_post(
                connection,
                credential_headers,
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                protocol_version=negotiated,
                session_id=session_id,
                expect_response=False,
                deadline=deadline,
            )

            tools: list[dict[str, Any]] = []
            seen_cursors: set[str] = set()
            cursor: str | None = None
            page_count = 0
            for request_id in range(2, MAX_TOOL_PAGES + 2):
                self._check_cancelled(cancel_event)
                if time.monotonic() >= deadline:
                    raise MCPHTTPProbeError("Remote MCP tool invocation exceeded its total time limit.")
                page_count += 1
                response = self._legacy_post(
                    connection,
                    credential_headers,
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "method": "tools/list",
                        "params": {"cursor": cursor} if cursor else {},
                    },
                    protocol_version=negotiated,
                    session_id=session_id,
                    deadline=deadline,
                )
                if response.status_code < 200 or response.status_code >= 300:
                    raise MCPHTTPProbeError(f"The remote MCP tools/list request failed (HTTP {response.status_code}).")
                self._check_cancelled(cancel_event)
                page, next_cursor = self._check_page(self._parse_jsonrpc_response(response, request_id))
                tools.extend(page)
                if len(tools) > MAX_DISCOVERED_TOOLS:
                    raise MCPHTTPProbeError(
                        f"The remote MCP returned more than {MAX_DISCOVERED_TOOLS} tools."
                    )
                if not next_cursor:
                    break
                if next_cursor in seen_cursors:
                    raise MCPHTTPProbeError("The remote MCP repeated a tools/list cursor; invocation was stopped.")
                seen_cursors.add(next_cursor)
                cursor = next_cursor
            else:
                raise MCPHTTPProbeError(
                    f"The remote MCP exceeded the {MAX_TOOL_PAGES}-page discovery limit."
                )

            current_server, tool = self._authorize_tool_call(
                server_id, started_server, credentials, tool_name, tools,
                approved_for_call=approved_for_call,
            )
            try:
                validate_tool_arguments(tool.get("inputSchema"), arguments)
            except MCPToolSchemaError as error:
                raise MCPHTTPProbeError(str(error)) from error
            self._check_cancelled(cancel_event)
            request_id = page_count + 2
            response = self._legacy_post(
                connection,
                credential_headers,
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": arguments},
                },
                protocol_version=negotiated,
                session_id=session_id,
                deadline=deadline,
            )
            self._check_cancelled(cancel_event)
            if response.status_code < 200 or response.status_code >= 300:
                raise MCPHTTPProbeError(f"The remote MCP tools/call request failed (HTTP {response.status_code}).")
            result = self._parse_jsonrpc_response(response, request_id)
            result_type = result.get("resultType", "complete")
            if result_type != "complete":
                raise MCPHTTPProbeError(
                    "The legacy remote MCP returned an unsupported interactive tool result."
                )
            return self._finish_tool_call(server_id, tool_name, result, current_server, credentials)
        finally:
            if session_id:
                self._delete_legacy_session(
                    connection,
                    credential_headers,
                    negotiated,
                    session_id,
                )

    def call_tool(
        self,
        server_id: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        cancel_event: Any | None = None,
        approved_for_call: bool = False,
    ) -> dict[str, Any]:
        """Invoke an approved remote tool with cooperative chat-cancellation checks."""
        self._check_cancelled(cancel_event)
        if not isinstance(arguments, dict):
            raise MCPHTTPProbeError("Remote MCP tool arguments must be a JSON object.")
        try:
            encoded_arguments = json.dumps(
                arguments,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
        except (TypeError, ValueError) as error:
            raise MCPHTTPProbeError("Remote MCP tool arguments must contain valid JSON values.") from error
        if len(encoded_arguments) > MAX_TOOL_ARGUMENT_BYTES:
            raise MCPHTTPProbeError("Remote MCP tool arguments exceed the 256 KiB safety limit.")

        started_server = self._load_server(server_id)
        try:
            credentials = self.config_service.get_credentials(server_id)
        except CredentialStoreError:
            raise
        except Exception as error:
            raise MCPHTTPProbeError(
                "Saved remote MCP credentials could not be resolved from the operating-system credential store."
            ) from error
        credential_headers = self._headers(credentials)
        destinations = MCPDestinationPolicy.resolve(started_server)
        # Search and indexing tools can take longer than the MCP discovery handshake.
        # The overall deadline remains bounded by total_timeout.
        timeout = httpx.Timeout(
            connect=min(5.0, self.request_timeout),
            read=min(60.0, self.total_timeout),
            write=min(10.0, self.total_timeout),
            pool=min(5.0, self.request_timeout),
        )
        connection = _PinnedHTTPConnection(
            destinations,
            timeout=timeout,
            transport_factory=self.transport_factory,
        )
        deadline = time.monotonic() + self.total_timeout
        try:
            try:
                tools, page_count = self._discover_modern(
                    connection,
                    credential_headers,
                    deadline,
                    cancel_event=cancel_event,
                )
            except _LegacyProtocolFallback as fallback:
                return self._call_legacy_tool(
                    connection,
                    credential_headers,
                    deadline,
                    server_id,
                    started_server,
                    credentials,
                    tool_name,
                    arguments,
                    fallback.protocol_version or LEGACY_PROTOCOL_VERSIONS[0],
                    cancel_event=cancel_event,
                    approved_for_call=approved_for_call,
                )
            self._check_cancelled(cancel_event)
            filtered_tools = self._filter_http_tools(started_server, tools)
            return self._call_modern_tool(
                connection,
                credential_headers,
                deadline,
                server_id,
                started_server,
                credentials,
                tool_name,
                arguments,
                filtered_tools,
                page_count,
                cancel_event=cancel_event,
                approved_for_call=approved_for_call,
            )
        finally:
            connection.close()

    def discover_tools(self, server_id: str) -> MCPHTTPDiscoveryResult:
        started_server = self._load_server(server_id)
        try:
            credentials = self.config_service.get_credentials(server_id)
        except CredentialStoreError:
            raise
        except Exception as error:
            raise MCPHTTPProbeError(
                "Saved remote MCP credentials could not be resolved from the operating-system credential store."
            ) from error

        credential_headers = self._headers(credentials)
        destinations = MCPDestinationPolicy.resolve(started_server)
        timeout = httpx.Timeout(
            connect=min(5.0, self.request_timeout),
            read=self.request_timeout,
            write=min(10.0, self.request_timeout),
            pool=min(5.0, self.request_timeout),
        )
        connection = _PinnedHTTPConnection(
            destinations,
            timeout=timeout,
            transport_factory=self.transport_factory,
        )
        deadline = time.monotonic() + self.total_timeout
        try:
            try:
                tools, page_count = self._discover_modern(
                    connection,
                    credential_headers,
                    deadline,
                )
                protocol_version = LATEST_PROTOCOL_VERSION
                protocol_era = "modern"
            except _LegacyProtocolFallback as fallback:
                requested = fallback.protocol_version or LEGACY_PROTOCOL_VERSIONS[0]
                tools, protocol_version, page_count = self._discover_legacy(
                    connection,
                    credential_headers,
                    deadline,
                    requested,
                )
                protocol_era = "legacy"

            current_server = self._load_server(server_id)
            if not self._same_runtime_definition(started_server, current_server):
                raise MCPHTTPProbeError(
                    "The remote MCP definition or credentials changed during discovery; discard this result and retry."
                )
            try:
                visible = MCPToolPolicy.filter_discoverable_tools(current_server, tools)
            except MCPToolPolicyError as error:
                raise MCPHTTPProbeError(str(error)) from error

            secrets = {
                value
                for values in credentials.values()
                if isinstance(values, Mapping)
                for value in values.values()
                if isinstance(value, str) and value
            }
            safe_tools: list[dict[str, Any]] = []
            for tool in visible:
                try:
                    validate_tool_schema(tool.get("inputSchema"))
                    self._parameter_header_specs(tool)
                except (MCPHTTPProbeError, MCPToolSchemaError):
                    continue
                name = tool.get("name")
                if isinstance(name, str) and any(secret in name for secret in secrets):
                    continue
                safe_tools.append(
                    {
                        key: value if key == "name" else self._redact_value(value, secrets)
                        for key, value in tool.items()
                    }
                )

            return MCPHTTPDiscoveryResult(
                server_id=server_id,
                protocol_version=protocol_version,
                protocol_era=protocol_era,
                tools=safe_tools,
                total_tools=len(tools),
                page_count=page_count,
            )
        finally:
            connection.close()


class _LegacyProtocolFallback(Exception):
    def __init__(self, protocol_version: str | None = None):
        self.protocol_version = protocol_version
        super().__init__("The remote MCP endpoint uses an initialize-based protocol version.")
