"""Bounded routing of explicitly approved MCP tools into model function calls."""
from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from mcp_policy import MCPToolPolicy, MCPToolPolicyError
from mcp_schema import MCPToolSchemaError, validate_tool_arguments, validate_tool_schema


MAX_MODEL_TOOLS = 64
MAX_TOOL_SCHEMA_BYTES = 32 * 1024
MAX_TOOL_CATALOG_BYTES = 128 * 1024
MAX_TOOL_DESCRIPTION_LENGTH = 4_000
MAX_TOOL_RESULT_BYTES = 64 * 1024


class MCPToolOrchestrationError(RuntimeError):
    """The model-facing MCP tool catalog or routing request is invalid."""


def _mcp_error_text(result: Mapping[str, Any]) -> str:
    """Extract human-readable MCP error text without coercing objects to strings."""
    content = result.get("content")
    messages: list[str] = []
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, Mapping):
                continue
            value = block.get("text")
            if isinstance(value, str) and value.strip():
                messages.append(value.strip())
            elif isinstance(value, Mapping):
                nested = value.get("message")
                if isinstance(nested, str) and nested.strip():
                    messages.append(nested.strip())
    if messages:
        return "\n".join(messages)[:600]
    message = result.get("message")
    if isinstance(message, str) and message.strip():
        return message.strip()[:600]
    return "The MCP server reported that this tool call failed without a readable error message."


@dataclass(frozen=True)
class MCPToolTarget:
    server_id: str
    server_name: str
    tool_name: str
    transport: str = "stdio"
    input_schema: dict[str, Any] | None = None

    @property
    def display_name(self) -> str:
        return f"{self.server_name} / {self.tool_name}" if self.server_name else self.tool_name


@dataclass(frozen=True)
class MCPToolCatalog:
    """One chat-turn snapshot of tools the user approved and currently connected."""

    definitions: list[dict[str, Any]]
    targets: dict[str, MCPToolTarget]


class MCPToolOrchestrator:
    """Expose approved tools on healthy stdio sessions or discovered HTTP servers.

    Each catalog is a per-chat snapshot. Both transports recheck server state,
    current inventory, and explicit approval when a tool is actually invoked.
    """

    def __init__(self, config_service: Any, connection_registry: Any, discovery_service: Any):
        self.config_service = config_service
        self.connection_registry = connection_registry
        self.discovery_service = discovery_service

    @staticmethod
    def _slug(value: str, limit: int) -> str:
        slug = re.sub(r"[^A-Za-z0-9_-]+", "_", value).strip("_-").lower()
        return (slug or "tool")[:limit]

    @classmethod
    def _function_name(cls, server_id: str, tool_name: str) -> str:
        # The alias is internal to a chat turn. Human-readable server/tool names
        # already exist in the tool description and UI, so repeat only a compact
        # stable identifier in the model-facing function name.
        digest = hashlib.sha256(f"{server_id}\0{tool_name}".encode("utf-8")).hexdigest()[:16]
        return f"mcp_{digest}"

    def build_catalog(self) -> MCPToolCatalog:
        """Build an OpenAI function catalog from connected, explicitly approved tools."""
        try:
            status_rows = self.connection_registry.list_status()
            config = self.config_service.repository.load()
        except Exception as error:
            raise MCPToolOrchestrationError(
                "MCP state could not be verified; no MCP tools will be offered to the model."
            ) from error

        servers = config.get("servers") if isinstance(config, Mapping) else None
        if not isinstance(servers, list):
            raise MCPToolOrchestrationError("The MCP server configuration is invalid.")

        connected: set[str] = set()
        for row in status_rows if isinstance(status_rows, list) else []:
            if not isinstance(row, Mapping):
                continue
            if row.get("connected") is True and isinstance(row.get("server_id"), str):
                connected.add(row["server_id"])

        definitions: list[dict[str, Any]] = []
        targets: dict[str, MCPToolTarget] = {}
        total_bytes = 0

        for server in servers:
            if not isinstance(server, Mapping):
                continue
            server_id = server.get("id")
            transport = server.get("transport")
            if (
                not isinstance(server_id, str)
                or server.get("enabled") is not True
                or transport not in {"stdio", "http"}
            ):
                continue

            cached = None
            if transport == "stdio":
                if server_id not in connected:
                    continue
                try:
                    cached = self.connection_registry.discovery_result(server_id)
                except Exception:
                    continue
                if cached is None:
                    continue

            try:
                # Remote HTTP discovery is request-scoped; it does not require
                # or pretend to establish a persistent connection.
                discovery = self.discovery_service.test_server(
                    server_id,
                    cached_discovery=cached,
                )
            except Exception:
                # A single unavailable or stale server must never expose tools.
                continue

            safe_tools = discovery.get("tools") if isinstance(discovery, Mapping) else None
            if not isinstance(safe_tools, list):
                continue
            server_name = ""
            server_meta = discovery.get("server")
            if isinstance(server_meta, Mapping) and isinstance(server_meta.get("name"), str):
                server_name = server_meta["name"]

            for tool in safe_tools:
                if not isinstance(tool, Mapping):
                    continue
                tool_name = tool.get("name")
                if not isinstance(tool_name, str):
                    continue
                try:
                    MCPToolPolicy.authorize_tool_call(server, tool_name, safe_tools, for_discovery=True)
                except MCPToolPolicyError:
                    continue

                raw_schema = tool.get("inputSchema")
                schema: dict[str, Any] = (
                    dict(raw_schema) if isinstance(raw_schema, Mapping)
                    else {"type": "object", "properties": {}}
                )
                try:
                    schema = validate_tool_schema(schema)
                except MCPToolSchemaError:
                    continue
                try:
                    schema_bytes = json.dumps(
                        schema,
                        ensure_ascii=False,
                        allow_nan=False,
                        separators=(",", ":"),
                    ).encode("utf-8")
                except (TypeError, ValueError):
                    continue
                if len(schema_bytes) > MAX_TOOL_SCHEMA_BYTES:
                    continue

                description = tool.get("description")
                if not isinstance(description, str):
                    description = ""
                description = description[:MAX_TOOL_DESCRIPTION_LENGTH]
                alias = self._function_name(server_id, tool_name)
                target = MCPToolTarget(server_id, server_name, tool_name, transport, schema)
                if alias in targets and targets[alias] != target:
                    raise MCPToolOrchestrationError(
                        "Two MCP tools produced the same model-facing function name."
                    )

                definition = {
                    "type": "function",
                    "function": {
                        "name": alias,
                        "description": description,
                        "parameters": schema,
                    },
                }
                encoded = json.dumps(
                    definition,
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                ).encode("utf-8")
                if len(definitions) >= MAX_MODEL_TOOLS:
                    raise MCPToolOrchestrationError(
                        f"The connected MCP configuration exceeds the {MAX_MODEL_TOOLS}-tool model limit."
                    )
                total_bytes += len(encoded)
                if total_bytes > MAX_TOOL_CATALOG_BYTES:
                    raise MCPToolOrchestrationError(
                        "The approved MCP tool catalog exceeds the 128 KiB model-request limit."
                    )
                definitions.append(definition)
                targets[alias] = target

        return MCPToolCatalog(definitions=definitions, targets=targets)

    def find_relevant_tools(
        self,
        catalog: MCPToolCatalog,
        query: str,
        *,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """Return the best approved tool definitions for a short natural-language query."""
        if not isinstance(catalog, MCPToolCatalog) or not isinstance(query, str):
            return []
        normalized_query = query.casefold()
        # Explicitly negated operations are not task intent. For example,
        # "Search this file; do not read it" must prefer search rather than read.
        normalized_query = re.sub(
            r"\b(?:do\s+not|don't|dont|never|avoid|not)\s+"
            r"(?:read|reading|open|opening|inspect|inspecting|search|searching|"
            r"find|finding|edit|editing|write|writing|delete|deleting)\b",
            " ",
            normalized_query,
        )
        normalized_query = re.sub(
            r"\bwithout\s+(?:reading|opening|inspecting|searching|finding|"
            r"editing|writing|deleting)\b",
            " ",
            normalized_query,
        )
        query_words = set(re.findall(r"[a-z0-9]{2,}", normalized_query))
        stop_words = {
            "about", "and", "are", "can", "could", "for", "from", "get", "give",
            "hello", "help", "hey", "hi", "how", "into", "just", "me", "please",
            "that", "the", "this", "to", "want", "what", "with", "would", "you",
            "your", "thanks", "thank",
        }
        query_words.difference_update(stop_words)
        if not query_words:
            return []

        synonyms = {
            "find": {"search", "lookup", "locate"},
            "search": {"find", "lookup", "locate"},
            "lookup": {"find", "search", "locate"},
            "read": {"open", "inspect", "view", "fetch"},
            "open": {"read", "inspect", "view"},
            "write": {"create", "edit", "save", "update"},
            "save": {"write", "create", "edit"},
            "edit": {"modify", "update", "write"},
            "delete": {"remove", "erase"},
            "remove": {"delete", "erase"},
            "web": {"internet", "online", "website", "current", "latest", "news"},
            "internet": {"web", "online", "website", "search"},
            "website": {"web", "internet", "online", "search"},
            "latest": {"recent", "current", "news", "search", "web"},
            "recent": {"latest", "current", "news", "search", "web"},
            "current": {"latest", "recent", "search", "web", "lookup"},
            "news": {"latest", "recent", "search", "web"},
            "weather": {"forecast", "current", "search", "web"},
            "forecast": {"weather", "current", "search", "web"},
            "time": {"current", "lookup", "search"},
            "online": {"web", "internet", "website", "search"},
        }

        def words(value: str) -> set[str]:
            return set(re.findall(r"[a-z0-9]{2,}", value.casefold()))

        ranked: list[tuple[int, int, dict[str, Any]]] = []
        for position, definition in enumerate(catalog.definitions):
            function = definition.get("function") if isinstance(definition, Mapping) else None
            if not isinstance(function, Mapping):
                continue
            alias = function.get("name")
            target = catalog.targets.get(alias) if isinstance(alias, str) else None
            if target is None:
                continue

            name_words = words(target.tool_name.replace("_", " "))
            server_words = words(target.server_name)
            description_words = words(str(function.get("description") or ""))
            schema_text = json.dumps(
                function.get("parameters") or {}, ensure_ascii=False, separators=(",", ":")
            )
            schema_words = words(schema_text)
            score = 0
            for term in query_words:
                related = {term, *synonyms.get(term, set())}
                if name_words.intersection(related):
                    score += 7
                elif any(
                    candidate.startswith(term) or term.startswith(candidate)
                    for candidate in name_words
                    for term in related
                    if len(candidate) >= 4 and len(term) >= 4
                ):
                    score += 4
                if description_words.intersection(related):
                    score += 3
                if server_words.intersection(related):
                    score += 2
                if schema_words.intersection(related):
                    score += 1

            if score >= 4:
                ranked.append((score, position, dict(definition)))

        ranked.sort(key=lambda item: (-item[0], item[1]))
        safe_limit = max(1, min(int(limit), 5))
        return [definition for _score, _position, definition in ranked[:safe_limit]]

    def execute(
        self,
        catalog: MCPToolCatalog,
        function_name: str,
        arguments: dict[str, Any],
        *,
        cancel_event: threading.Event | None = None,
        approved_for_call: bool = False,
    ) -> dict[str, Any]:
        """Route a model function name to the registry's re-authorized tool call."""
        if not isinstance(catalog, MCPToolCatalog):
            raise MCPToolOrchestrationError("The MCP tool catalog is unavailable.")
        target = catalog.targets.get(function_name)
        if target is None:
            raise MCPToolOrchestrationError("The requested MCP function is not in the approved tool catalog.")
        if not isinstance(arguments, dict):
            raise MCPToolOrchestrationError("MCP function arguments must be a JSON object.")
        try:
            validate_tool_arguments(target.input_schema, arguments)
        except MCPToolSchemaError as error:
            raise MCPToolOrchestrationError(str(error)) from error
        if cancel_event is not None and cancel_event.is_set():
            raise MCPToolOrchestrationError("The MCP tool call was cancelled before dispatch.")
        try:
            call_options = {"cancel_event": cancel_event}
            if approved_for_call:
                call_options["approved_for_call"] = True
            if target.transport == "http":
                result = self.discovery_service.call_tool(
                    target.server_id,
                    target.tool_name,
                    arguments,
                    **call_options,
                )
            else:
                result = self.connection_registry.call_tool(
                    target.server_id,
                    target.tool_name,
                    arguments,
                    **call_options,
                )

            # MCP tool errors are returned in a normal JSON-RPC result with
            # isError=true. They must become failed tool events, not successful
            # outputs containing an opaque error object.
            tool_result = result.get("result") if isinstance(result, Mapping) else None
            if isinstance(tool_result, Mapping) and tool_result.get("isError") is True:
                raise MCPToolOrchestrationError(_mcp_error_text(tool_result))
            if isinstance(result, Mapping) and result.get("isError") is True:
                raise MCPToolOrchestrationError(_mcp_error_text(result))
            return result
        except MCPToolOrchestrationError:
            raise
        except Exception:
            # Let the caller present a generic failure; do not pass transport or
            # process diagnostics to the model as if they were tool output.
            raise

    @staticmethod
    def result_for_model(result: Mapping[str, Any]) -> str:
        """Return useful MCP content without repeating app-only routing metadata."""
        model_result: Any = result

        # Both local and remote invocation paths wrap the MCP result with routing
        # metadata for the app. The model already knows the function name and call
        # ID from the assistant tool-call message, so do not send that wrapper back.
        nested_result = result.get("result")
        if (
            isinstance(result.get("server_id"), str)
            and isinstance(result.get("tool"), str)
            and isinstance(nested_result, Mapping)
        ):
            model_result = nested_result

        # A single plain-text MCP block is already the complete user-facing result.
        # Passing it as text avoids JSON quoting/escaping (especially escaped newlines)
        # while retaining structured, annotated, and multi-part results as JSON.
        content: str
        if isinstance(model_result, Mapping):
            blocks = model_result.get("content")
            only_result_fields = (
                set(model_result).issubset({"content", "isError", "resultType"})
                and model_result.get("resultType") in (None, "complete")
            )
            if (
                only_result_fields
                and model_result.get("isError") is not True
                and isinstance(blocks, list)
                and len(blocks) == 1
                and isinstance(blocks[0], Mapping)
                and set(blocks[0]) == {"type", "text"}
                and blocks[0].get("type") == "text"
                and isinstance(blocks[0].get("text"), str)
            ):
                content = blocks[0]["text"]
            else:
                try:
                    content = json.dumps(
                        model_result,
                        ensure_ascii=False,
                        allow_nan=False,
                        separators=(",", ":"),
                    )
                except (TypeError, ValueError) as error:
                    raise MCPToolOrchestrationError(
                        "The MCP tool result could not be serialized."
                    ) from error
        else:
            try:
                content = json.dumps(
                    model_result,
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                )
            except (TypeError, ValueError) as error:
                raise MCPToolOrchestrationError(
                    "The MCP tool result could not be serialized."
                ) from error

        encoded = content.encode("utf-8")
        if len(encoded) <= MAX_TOOL_RESULT_BYTES:
            return content
        preview = encoded[: MAX_TOOL_RESULT_BYTES // 2].decode("utf-8", errors="ignore")
        return json.dumps(
            {
                "truncated": True,
                "notice": "The MCP tool result exceeded the model context limit; only a preview is included.",
                "preview": preview,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
