"""Provider adapters for model inventory, management, and normalized chat events.

The Workspace API deliberately keeps its existing response shape. This module
owns provider-specific HTTP discovery and stream decoding, then emits a small
provider-neutral RuntimeEvent contract so Workspace handlers do not need to
parse native LM Studio frames or OpenAI-compatible choices/delta chunks.
"""
from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

import httpx


ClientFactory = Callable[..., httpx.AsyncClient]

MAX_OPENAI_TOOL_CALLS = 16
MAX_OPENAI_TOOL_ARGUMENT_BYTES = 64 * 1024
MAX_OPENAI_TOOL_TOTAL_ARGUMENT_BYTES = 256 * 1024


class RuntimeAdapterError(RuntimeError):
    """Base error raised by a runtime adapter."""


class RuntimeAdapterHTTPError(RuntimeAdapterError):
    """An HTTP response returned an unsuccessful status code."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class RuntimeAdapterResponseError(RuntimeAdapterError):
    """A runtime returned JSON that does not match its documented shape."""


class RuntimeCapabilityError(RuntimeAdapterError):
    """The selected provider does not expose the requested capability."""


@dataclass(frozen=True)
class RuntimeStreamError:
    """An unsuccessful stream response, normalized away from HTTP details."""

    message: str
    status_code: int


@dataclass(frozen=True)
class RuntimeEvent:
    """Provider-neutral event emitted by a runtime adapter."""

    kind: str
    data: dict[str, Any]




@dataclass(frozen=True)
class RuntimeCapabilities:
    """Capabilities implemented by the Workspace adapter boundary.

    These describe what Workspace knows how to request or normalize. They do
    not claim that every model served by a provider supports every option.
    Model-specific facts remain in the provider's inventory metadata.
    """

    model_inventory: bool = False
    chat_stream: bool = False
    model_load: bool = False
    model_unload: bool = False
    response_continuation: bool = False
    native_integrations: bool = False
    normalizes_reasoning_events: bool = False
    normalizes_tool_events: bool = False
    chat_tool_calling: bool = False
    chat_options: frozenset[str] = frozenset()
    model_load_options: frozenset[str] = frozenset()

    def as_dict(self) -> dict[str, Any]:
        return {
            "model_inventory": self.model_inventory,
            "chat_stream": self.chat_stream,
            "model_load": self.model_load,
            "model_unload": self.model_unload,
            "response_continuation": self.response_continuation,
            "native_integrations": self.native_integrations,
            "normalizes_reasoning_events": self.normalizes_reasoning_events,
            "normalizes_tool_events": self.normalizes_tool_events,
            "chat_tool_calling": self.chat_tool_calling,
            "chat_options": sorted(self.chat_options),
            "model_load_options": sorted(self.model_load_options),
        }


UNAVAILABLE_RUNTIME_CAPABILITIES = RuntimeCapabilities()

class RuntimeAdapter(Protocol):
    """Small provider contract used by the Workspace backend."""

    api_mode: str
    supports_model_management: bool
    capabilities: RuntimeCapabilities

    async def list_models(self) -> list[dict[str, Any]]:
        """Return the provider inventory in Workspace's normalized model shape."""

    async def request_json(
        self,
        method: str,
        endpoint: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Perform a provider-specific JSON management request."""

    def stream_chat(
        self,
        payload: dict[str, Any],
        *,
        fallback_payload: dict[str, Any] | None = None,
    ) -> AsyncIterator[RuntimeEvent | RuntimeStreamError]:
        """Yield normalized runtime events, or a typed stream error."""


class _HTTPRuntimeAdapter:
    api_mode = "unknown"
    supports_model_management = False
    capabilities = RuntimeCapabilities(
        model_inventory=True,
        chat_stream=True,
    )
    provider_name = "Runtime"

    def __init__(
        self,
        base_url: str,
        headers: Mapping[str, str] | None = None,
        *,
        timeout: httpx.Timeout | float = 5.0,
        client_factory: ClientFactory | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.headers = dict(headers or {})
        self.timeout = timeout
        # Resolve the default at call time so existing tests and host apps can
        # replace httpx.AsyncClient without patching this module separately.
        self._client_factory = client_factory

    def _new_client(self) -> httpx.AsyncClient:
        factory = self._client_factory or httpx.AsyncClient
        return factory(timeout=self.timeout)

    async def _get_json(self, endpoint: str) -> Any:
        async with self._new_client() as client:
            response = await client.get(
                f"{self.base_url}{endpoint}",
                headers=self.headers,
            )
            if response.is_error:
                detail = response.text.strip()
                raise RuntimeAdapterHTTPError(
                    response.status_code,
                    detail or f"{self.provider_name} returned HTTP {response.status_code}.",
                )
            try:
                return response.json()
            except ValueError as error:
                raise RuntimeAdapterResponseError(
                    f"{self.provider_name} returned invalid JSON."
                ) from error

    async def request_json(
        self,
        method: str,
        endpoint: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        raise RuntimeCapabilityError(
            f"{self.provider_name} does not expose native model-management operations."
        )

    async def _stream_once(
        self,
        client: httpx.AsyncClient,
        endpoint: str,
        payload: dict[str, Any],
        *,
        done_marker: str | None = None,
    ) -> AsyncIterator[dict[str, Any] | RuntimeStreamError]:
        async with client.stream(
            "POST",
            f"{self.base_url}{endpoint}",
            headers=self.headers,
            json=payload,
        ) as response:
            if response.is_error:
                body = (await response.aread()).decode("utf-8", errors="replace").strip()
                message = body or f"{self.provider_name} returned HTTP {response.status_code}."
                yield RuntimeStreamError(message, response.status_code)
                return

            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                raw = line.partition(":")[2].strip()
                if done_marker is not None and raw == done_marker:
                    break
                if not raw:
                    continue
                try:
                    event = json.loads(raw)
                except (TypeError, json.JSONDecodeError):
                    continue
                if isinstance(event, dict):
                    yield event


def _text_value(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _normalize_native_frame(frame: dict[str, Any]) -> list[RuntimeEvent]:
    """Translate one LM Studio native SSE frame into provider-neutral events."""
    kind = frame.get("type", "")
    if kind in {"model_load.start", "model_load.progress", "model_load.end"}:
        progress = 0 if kind == "model_load.start" else (
            1 if kind == "model_load.end" else frame.get("progress", 0)
        )
        data = {
            "stage": "model_load",
            "progress": progress,
            "label": "Model loaded" if kind == "model_load.end" else "Loading model",
        }
        if kind == "model_load.end":
            data["duration_seconds"] = frame.get("load_time_seconds")
        return [RuntimeEvent("progress", data)]

    if kind in {
        "prompt_processing.start",
        "prompt_processing.progress",
        "prompt_processing.end",
    }:
        progress = 0 if kind == "prompt_processing.start" else (
            1 if kind == "prompt_processing.end" else frame.get("progress", 0)
        )
        return [RuntimeEvent("progress", {
            "stage": "prompt_processing",
            "progress": progress,
            "label": "Prompt processed" if kind == "prompt_processing.end" else "Processing prompt",
        })]

    if kind == "reasoning.delta":
        content = _text_value(frame.get("content"))
        return [RuntimeEvent("reasoning_delta", {"content": content})] if content else []
    if kind == "message.delta":
        content = _text_value(frame.get("content"))
        return [RuntimeEvent("text_delta", {"content": content})] if content else []

    tool_event_kinds = {
        "tool_call.start": "tool_started",
        "tool_call.arguments": "tool_arguments",
        "tool_call.success": "tool_succeeded",
        "tool_call.failure": "tool_failed",
    }
    if kind in tool_event_kinds:
        metadata = frame.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}
        provider_info = frame.get("provider_info")
        if not isinstance(provider_info, dict):
            provider_info = {}
        tool_name = frame.get("tool") or metadata.get("tool_name") or "Unknown tool"
        data = {
            "tool": tool_name if isinstance(tool_name, str) else "Unknown tool",
            "provider_info": provider_info,
        }
        if kind == "tool_call.arguments":
            data["arguments"] = frame.get("arguments")
        elif kind == "tool_call.success":
            if "arguments" in frame:
                data["arguments"] = frame["arguments"]
            data["output"] = frame.get("output")
        elif kind == "tool_call.failure":
            data["reason"] = frame.get("reason")
            data["metadata"] = metadata
        return [RuntimeEvent(tool_event_kinds[kind], data)]

    if kind == "error":
        error = frame.get("error")
        error_message = error.get("message") if isinstance(error, dict) else None
        message = error_message or frame.get("message") or "The model reported an error."
        return [RuntimeEvent("error", {"message": str(message)})]

    if kind == "chat.end":
        result = frame.get("result")
        if not isinstance(result, dict):
            result = {}
        stats = result.get("stats")
        if not isinstance(stats, dict):
            stats = {}
        outputs = result.get("output")
        if not isinstance(outputs, list):
            outputs = []

        message = "".join(
            _text_value(item.get("content"))
            for item in outputs
            if isinstance(item, dict) and item.get("type") == "message"
        )
        reasoning = "".join(
            _text_value(item.get("content"))
            for item in outputs
            if isinstance(item, dict) and item.get("type") == "reasoning"
        )
        tool_calls = []
        for item in outputs:
            if not isinstance(item, dict) or item.get("type") != "tool_call":
                continue
            provider_info = item.get("provider_info")
            tool_calls.append({
                "tool": item.get("tool") if isinstance(item.get("tool"), str) else "Unknown tool",
                "arguments": item.get("arguments"),
                "output": item.get("output"),
                "provider_info": provider_info if isinstance(provider_info, dict) else {},
            })
        response_id = result.get("response_id")
        return [RuntimeEvent("finished", {
            "response_id": response_id if isinstance(response_id, str) else None,
            "usage": stats,
            "message": message,
            "reasoning": reasoning,
            "tool_calls": tool_calls,
        })]

    return []


def _normalize_openai_frame(frame: dict[str, Any]) -> list[RuntimeEvent]:
    """Translate one OpenAI-compatible chunk into provider-neutral events."""
    normalized: list[RuntimeEvent] = []
    usage = frame.get("usage")
    if isinstance(usage, dict):
        normalized.append(RuntimeEvent("usage", usage))

    choices = frame.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return normalized
    delta = choices[0].get("delta")
    if not isinstance(delta, dict):
        return normalized

    reasoning = delta.get("reasoning") or delta.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        normalized.append(RuntimeEvent("reasoning_delta", {"content": reasoning}))
    content = delta.get("content")
    if isinstance(content, str) and content:
        normalized.append(RuntimeEvent("text_delta", {"content": content}))
    return normalized


async def _normalize_native_frames(
    frames: AsyncIterator[dict[str, Any] | RuntimeStreamError],
    initial: dict[str, Any] | RuntimeStreamError | None = None,
) -> AsyncIterator[RuntimeEvent | RuntimeStreamError]:
    if isinstance(initial, RuntimeStreamError):
        yield initial
        return
    if isinstance(initial, dict):
        for event in _normalize_native_frame(initial):
            yield event
    async for frame in frames:
        if isinstance(frame, RuntimeStreamError):
            yield frame
            return
        for event in _normalize_native_frame(frame):
            yield event


class LMStudioNativeAdapter(_HTTPRuntimeAdapter):
    """LM Studio's native inventory and model-management API."""

    api_mode = "lm_studio_native"
    supports_model_management = True
    capabilities = RuntimeCapabilities(
        model_inventory=True,
        chat_stream=True,
        model_load=True,
        model_unload=True,
        response_continuation=True,
        native_integrations=True,
        normalizes_reasoning_events=True,
        normalizes_tool_events=True,
        chat_options=frozenset({
            "temperature",
            "top_p",
            "top_k",
            "min_p",
            "repeat_penalty",
            "max_output_tokens",
            "reasoning",
            "context_length",
            "system_prompt",
        }),
        model_load_options=frozenset({
            "context_length",
            "eval_batch_size",
            "flash_attention",
            "offload_kv_cache_to_gpu",
        }),
    )
    provider_name = "LM Studio"

    async def list_models(self) -> list[dict[str, Any]]:
        payload = await self._get_json("/api/v1/models")
        if not isinstance(payload, dict):
            raise RuntimeAdapterResponseError(
                "LM Studio native model inventory must be a JSON object."
            )
        raw_models = payload.get("models")
        if raw_models is None:
            raw_models = payload.get("data", [])
        if not isinstance(raw_models, list):
            raise RuntimeAdapterResponseError(
                "LM Studio native model inventory must contain a model array."
            )

        models: list[dict[str, Any]] = []
        for item in raw_models:
            if not isinstance(item, dict):
                continue
            key = item.get("key") or item.get("id")
            if isinstance(key, bool) or not isinstance(key, (str, int)) or not str(key).strip():
                continue
            key = str(key)

            loaded_value = item.get("loaded_instances")
            loaded = (
                [instance for instance in loaded_value if isinstance(instance, dict)]
                if isinstance(loaded_value, list) else []
            )
            quantization_value = item.get("quantization")
            quantization = (
                quantization_value
                if isinstance(quantization_value, (dict, str)) else {}
            )
            capabilities_value = item.get("capabilities")
            capabilities_reported = isinstance(capabilities_value, dict)
            capabilities = capabilities_value if capabilities_reported else {}
            reasoning_value = item.get("reasoning")
            reasoning = reasoning_value if isinstance(reasoning_value, dict) else {}

            display_name = item.get("display_name")
            model_type = item.get("type")
            models.append({
                "id": key,
                "key": key,
                "name": display_name if isinstance(display_name, str) and display_name else key,
                "publisher": item.get("publisher"),
                "type": model_type if isinstance(model_type, str) and model_type else "llm",
                "architecture": item.get("architecture"),
                "quantization": quantization,
                "parameters": item.get("params_string"),
                "size_bytes": item.get("size_bytes"),
                "max_context_length": item.get("max_context_length"),
                "format": item.get("format"),
                "capabilities": capabilities,
                "capabilities_reported": capabilities_reported,
                "reasoning": reasoning,
                "loaded_instances": loaded,
                "is_loaded": len(loaded) > 0,
            })
        return models

    async def request_json(
        self,
        method: str,
        endpoint: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not endpoint.startswith("/api/v1/"):
            raise ValueError("LM Studio management requests must use a native /api/v1 endpoint.")
        async with self._new_client() as client:
            response = await client.request(
                method,
                f"{self.base_url}{endpoint}",
                headers=self.headers,
                json=payload if payload is not None else None,
            )
            if response.is_error:
                detail = response.text.strip()
                raise RuntimeAdapterHTTPError(
                    response.status_code,
                    detail or f"LM Studio returned HTTP {response.status_code}.",
                )
            if not response.content:
                return {}
            try:
                value = response.json()
            except ValueError as error:
                raise RuntimeAdapterResponseError(
                    "LM Studio returned invalid JSON for a management request."
                ) from error
            if not isinstance(value, dict):
                raise RuntimeAdapterResponseError(
                    "LM Studio management responses must be JSON objects."
                )
            return value

    async def stream_chat(
        self,
        payload: dict[str, Any],
        *,
        fallback_payload: dict[str, Any] | None = None,
    ) -> AsyncIterator[RuntimeEvent | RuntimeStreamError]:
        if not isinstance(payload, dict):
            raise TypeError("LM Studio chat payload must be a JSON object.")
        if fallback_payload is not None and not isinstance(fallback_payload, dict):
            raise TypeError("The LM Studio transcript fallback must be a JSON object.")
        async with self._new_client() as client:
            frames = self._stream_once(client, "/api/v1/chat", payload)
            first = await anext(frames, None)
            if isinstance(first, RuntimeStreamError):
                await frames.aclose()
                if (
                    fallback_payload is not None
                    and payload.get("previous_response_id")
                    and is_stale_native_response_error(first.status_code, first.message)
                ):
                    retry_frames = self._stream_once(
                        client, "/api/v1/chat", fallback_payload
                    )
                    async for event in _normalize_native_frames(retry_frames):
                        yield event
                    return
                yield first
                return
            async for event in _normalize_native_frames(frames, initial=first):
                yield event


class OpenAICompatibleAdapter(_HTTPRuntimeAdapter):
    """OpenAI-compatible model discovery and chat-runtime identity."""

    api_mode = "openai_compatible"
    supports_model_management = False
    capabilities = RuntimeCapabilities(
        model_inventory=True,
        chat_stream=True,
        normalizes_reasoning_events=True,
        chat_tool_calling=True,
        chat_options=frozenset({
            "temperature",
            "top_p",
            "max_output_tokens",
            "system_prompt",
        }),
    )
    provider_name = "OpenAI-compatible runtime"

    async def list_models(self) -> list[dict[str, Any]]:
        payload = await self._get_json("/v1/models")
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise RuntimeAdapterResponseError(
                "OpenAI-compatible model inventory must contain a data array."
            )

        models: list[dict[str, Any]] = []
        for item in payload["data"]:
            if not isinstance(item, dict):
                continue
            identifier = item.get("id")
            if isinstance(identifier, bool) or not isinstance(identifier, (str, int)):
                continue
            model_id = str(identifier)
            if not model_id.strip():
                continue
            models.append({
                "id": model_id,
                "key": model_id,
                "name": model_id,
                "type": "llm",
                "is_loaded": True,
                "loaded_instances": [{"id": model_id, "config": {}}],
                "capabilities": {},
                "capabilities_reported": False,
                "reasoning": {},
            })
        return models

    async def stream_chat(
        self,
        payload: dict[str, Any],
        *,
        fallback_payload: dict[str, Any] | None = None,
    ) -> AsyncIterator[RuntimeEvent | RuntimeStreamError]:
        if fallback_payload is not None:
            raise RuntimeCapabilityError(
                "OpenAI-compatible chat does not use LM Studio native response-ID fallback."
            )
        tool_buffers: dict[int, _OpenAIToolCallBuffer] = {}
        overflowed: dict[int, str] = {}
        total_argument_bytes = 0
        async with self._new_client() as client:
            async for frame in self._stream_once(
                client,
                "/v1/chat/completions",
                payload,
                done_marker="[DONE]",
            ):
                if isinstance(frame, RuntimeStreamError):
                    yield frame
                    return
                for event in _normalize_openai_frame(frame):
                    yield event
                added_argument_bytes = _append_openai_tool_call_deltas(
                    frame,
                    tool_buffers,
                    overflowed,
                )
                total_argument_bytes += added_argument_bytes
                if total_argument_bytes > MAX_OPENAI_TOOL_TOTAL_ARGUMENT_BYTES:
                    for buffer in tool_buffers.values():
                        if buffer.arguments and buffer.error is None:
                            buffer.error = "The streamed tool arguments exceed the 256 KiB per-response limit."
                    total_argument_bytes = MAX_OPENAI_TOOL_TOTAL_ARGUMENT_BYTES
        for event in _normalize_openai_tool_call_buffers(tool_buffers, overflowed):
            yield event
        yield RuntimeEvent("finished", {})


@dataclass
class _OpenAIToolCallBuffer:
    call_id: str = ""
    name: str = ""
    arguments: str = ""
    error: str | None = None


def _append_openai_tool_call_deltas(
    frame: dict[str, Any],
    buffers: dict[int, _OpenAIToolCallBuffer],
    overflow: dict[int, str],
) -> int:
    """Append bounded streamed OpenAI function-call fragments by their index."""
    choices = frame.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return 0
    delta = choices[0].get("delta")
    if not isinstance(delta, dict):
        return 0
    raw_calls = delta.get("tool_calls")
    if not isinstance(raw_calls, list):
        return 0

    added_argument_bytes = 0
    for item in raw_calls:
        if not isinstance(item, dict):
            continue
        index = item.get("index")
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            continue
        if index >= MAX_OPENAI_TOOL_CALLS:
            overflow.setdefault(index, str(item.get("id") or f"call_{index}"))
            continue

        buffer = buffers.setdefault(index, _OpenAIToolCallBuffer())
        call_type = item.get("type")
        if call_type is not None and call_type != "function":
            buffer.error = "Only OpenAI function tool calls are supported."
        call_id = item.get("id")
        if isinstance(call_id, str) and call_id:
            if buffer.call_id and buffer.call_id != call_id:
                buffer.error = "The provider changed the tool-call ID while streaming."
            else:
                buffer.call_id = call_id[:256]

        function = item.get("function")
        if not isinstance(function, dict):
            continue
        name_part = function.get("name")
        if isinstance(name_part, str):
            if len(buffer.name) + len(name_part) > 64:
                buffer.error = "The streamed tool name exceeds the 64-character limit."
            elif buffer.error is None:
                buffer.name += name_part
        elif name_part is not None:
            buffer.error = "The provider returned a non-string tool name."

        arguments_part = function.get("arguments")
        if isinstance(arguments_part, str):
            argument_bytes = len(arguments_part.encode("utf-8"))
            added_argument_bytes += argument_bytes
            if (
                len(buffer.arguments.encode("utf-8")) + argument_bytes > MAX_OPENAI_TOOL_ARGUMENT_BYTES
            ):
                buffer.error = "The streamed tool arguments exceed the 64 KiB per-call limit."
            elif buffer.error is None:
                buffer.arguments += arguments_part
        elif arguments_part is not None:
            buffer.error = "The provider returned non-string streamed tool arguments."
    return added_argument_bytes


def _normalize_openai_tool_call_buffers(
    buffers: dict[int, _OpenAIToolCallBuffer],
    overflow: dict[int, str],
) -> list[RuntimeEvent]:
    """Parse complete tool calls only after the provider stream has finished."""
    events: list[RuntimeEvent] = []
    for index, call_id in sorted(overflow.items()):
        events.append(RuntimeEvent(
            "tool_call_rejected",
            {
                "id": call_id,
                "name": "",
                "reason": f"The provider exceeded the {MAX_OPENAI_TOOL_CALLS}-call per-response limit.",
            },
        ))
    for index, buffer in sorted(buffers.items()):
        call_id = buffer.call_id or f"call_{index}"
        reason = buffer.error
        if not reason and not buffer.name:
            reason = "The provider returned a tool call without a function name."
        if not reason and not buffer.arguments:
            reason = "The provider returned a tool call without arguments."
        parsed_arguments: Any = None
        if not reason:
            try:
                parsed_arguments = json.loads(buffer.arguments)
            except (TypeError, ValueError):
                reason = "The provider returned malformed JSON tool arguments."
        if not reason and not isinstance(parsed_arguments, dict):
            reason = "Tool arguments must be a JSON object."

        if reason:
            events.append(RuntimeEvent(
                "tool_call_rejected",
                {"id": call_id, "name": buffer.name, "reason": reason},
            ))
        else:
            events.append(RuntimeEvent(
                "tool_call_requested",
                {"id": call_id, "name": buffer.name, "arguments": parsed_arguments},
            ))
    return events


def is_stale_native_response_error(status_code: int, detail: str) -> bool:
    lowered = detail.casefold()
    return status_code in {400, 404} and "previous_response_id" in lowered and any(
        marker in lowered for marker in ("not found", "not exist", "invalid", "unknown")
    )


class NativeInferenceAdapter(OpenAICompatibleAdapter):
    """Experimental native engine API profile without MCP/tool-call support."""

    api_mode = "native_inference"
    provider_name = "Custom Inference Engine"
    capabilities = RuntimeCapabilities(
        model_inventory=True,
        chat_stream=True,
        normalizes_reasoning_events=False,
        chat_tool_calling=False,
        chat_options=frozenset({
            "temperature", "top_p", "top_k", "max_output_tokens", "system_prompt",
        }),
    )


def create_runtime_adapter(
    api_mode: str,
    base_url: str,
    headers: Mapping[str, str] | None = None,
    *,
    timeout: httpx.Timeout | float,
    client_factory: ClientFactory | None = None,
) -> RuntimeAdapter:
    """Construct the adapter selected by a previously discovered snapshot."""
    adapters: dict[str, type[_HTTPRuntimeAdapter]] = {
        "lm_studio_native": LMStudioNativeAdapter,
        "openai_compatible": OpenAICompatibleAdapter,
        "native_inference": NativeInferenceAdapter,
    }
    adapter_type = adapters.get(api_mode)
    if adapter_type is None:
        raise RuntimeCapabilityError(f"Unsupported runtime API mode: {api_mode}.")
    return adapter_type(
        base_url,
        headers,
        timeout=timeout,
        client_factory=client_factory,
    )


@dataclass(frozen=True)
class RuntimeDiscovery:
    """The selected adapter and inventory, or the final discovery error."""

    adapter: RuntimeAdapter | None
    models: list[dict[str, Any]]
    error: str | None = None

    @property
    def connected(self) -> bool:
        return self.adapter is not None


async def discover_runtime(
    base_url: str,
    headers: Mapping[str, str] | None = None,
    *,
    timeout: httpx.Timeout | float = 5.0,
    client_factory: ClientFactory | None = None,
) -> RuntimeDiscovery:
    """Prefer LM Studio native discovery, then fall back to OpenAI compatibility."""
    native = LMStudioNativeAdapter(
        base_url,
        headers,
        timeout=timeout,
        client_factory=client_factory,
    )
    try:
        return RuntimeDiscovery(native, await native.list_models())
    except (httpx.HTTPError, RuntimeAdapterError, ValueError):
        # The fallback is intentional: compatible chat remains useful when
        # the native endpoint is absent or returns an unsupported response.
        pass

    compatible = OpenAICompatibleAdapter(
        base_url,
        headers,
        timeout=timeout,
        client_factory=client_factory,
    )
    try:
        return RuntimeDiscovery(compatible, await compatible.list_models())
    except (httpx.HTTPError, RuntimeAdapterError, ValueError) as error:
        return RuntimeDiscovery(
            None,
            [],
            str(error) or "The model server did not return a readable model list.",
        )
