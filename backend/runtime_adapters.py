"""Provider adapters for model inventory and runtime management.

The Workspace API deliberately keeps its existing response shape. This module
owns provider-specific discovery and management HTTP details so future runtime
providers can be added without expanding the FastAPI route handlers.
"""
from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

import httpx


ClientFactory = Callable[..., httpx.AsyncClient]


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


class RuntimeAdapter(Protocol):
    """Small provider contract used by the Workspace backend."""

    api_mode: str
    supports_model_management: bool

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
    ) -> AsyncIterator[dict[str, Any] | RuntimeStreamError]:
        """Yield provider frames, or a typed stream error, without changing the UI contract."""


class _HTTPRuntimeAdapter:
    api_mode = "unknown"
    supports_model_management = False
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


class LMStudioNativeAdapter(_HTTPRuntimeAdapter):
    """LM Studio's native inventory and model-management API."""

    api_mode = "lm_studio_native"
    supports_model_management = True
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
            capabilities = capabilities_value if isinstance(capabilities_value, dict) else {}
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
    ) -> AsyncIterator[dict[str, Any] | RuntimeStreamError]:
        if not isinstance(payload, dict):
            raise TypeError("LM Studio chat payload must be a JSON object.")
        if fallback_payload is not None and not isinstance(fallback_payload, dict):
            raise TypeError("The LM Studio transcript fallback must be a JSON object.")
        async with self._new_client() as client:
            events = self._stream_once(client, "/api/v1/chat", payload)
            first = await anext(events, None)
            if isinstance(first, RuntimeStreamError):
                await events.aclose()
                if (
                    fallback_payload is not None
                    and payload.get("previous_response_id")
                    and is_stale_native_response_error(first.status_code, first.message)
                ):
                    async for event in self._stream_once(
                        client, "/api/v1/chat", fallback_payload
                    ):
                        yield event
                    return
                yield first
                return
            if first is not None:
                yield first
            async for event in events:
                yield event


class OpenAICompatibleAdapter(_HTTPRuntimeAdapter):
    """OpenAI-compatible model discovery and chat-runtime identity."""

    api_mode = "openai_compatible"
    supports_model_management = False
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
                "reasoning": {},
            })
        return models

    async def stream_chat(
        self,
        payload: dict[str, Any],
        *,
        fallback_payload: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any] | RuntimeStreamError]:
        if fallback_payload is not None:
            raise RuntimeCapabilityError(
                "OpenAI-compatible chat does not use LM Studio native response-ID fallback."
            )
        async with self._new_client() as client:
            async for event in self._stream_once(
                client,
                "/v1/chat/completions",
                payload,
                done_marker="[DONE]",
            ):
                yield event


def is_stale_native_response_error(status_code: int, detail: str) -> bool:
    lowered = detail.casefold()
    return status_code in {400, 404} and "previous_response_id" in lowered and any(
        marker in lowered for marker in ("not found", "not exist", "invalid", "unknown")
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
