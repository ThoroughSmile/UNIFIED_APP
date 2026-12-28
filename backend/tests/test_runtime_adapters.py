import json
import sys
import unittest
from pathlib import Path

import httpx

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from runtime_adapters import (
    LMStudioNativeAdapter,
    OpenAICompatibleAdapter,
    RuntimeAdapterHTTPError,
    RuntimeCapabilityError,
    RuntimeEvent,
    RuntimeStreamError,
    discover_runtime,
)


def mock_client_factory(handler):
    def create_client(**kwargs):
        return httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            **kwargs,
        )
    return create_client


class RuntimeCapabilityContractTests(unittest.IsolatedAsyncioTestCase):
    def test_native_and_compatible_adapters_report_only_implemented_capabilities(self):
        native = LMStudioNativeAdapter("http://runtime.test").capabilities.as_dict()
        compatible = OpenAICompatibleAdapter("http://runtime.test").capabilities.as_dict()

        self.assertTrue(native["model_inventory"])
        self.assertTrue(native["chat_stream"])
        self.assertTrue(native["model_load"])
        self.assertTrue(native["model_unload"])
        self.assertTrue(native["response_continuation"])
        self.assertTrue(native["native_integrations"])
        self.assertTrue(native["normalizes_reasoning_events"])
        self.assertTrue(native["normalizes_tool_events"])
        self.assertEqual(
            set(native["model_load_options"]),
            {"context_length", "eval_batch_size", "flash_attention", "offload_kv_cache_to_gpu"},
        )
        self.assertEqual(
            set(native["chat_options"]),
            {
                "temperature", "top_p", "top_k", "min_p", "repeat_penalty",
                "max_output_tokens", "reasoning", "context_length", "system_prompt",
            },
        )

        self.assertTrue(compatible["model_inventory"])
        self.assertTrue(compatible["chat_stream"])
        self.assertFalse(compatible["model_load"])
        self.assertFalse(compatible["model_unload"])
        self.assertFalse(compatible["response_continuation"])
        self.assertFalse(compatible["native_integrations"])
        self.assertTrue(compatible["normalizes_reasoning_events"])
        self.assertFalse(compatible["normalizes_tool_events"])
        self.assertTrue(compatible["chat_tool_calling"])
        self.assertFalse(native["chat_tool_calling"])
        self.assertEqual(
            set(compatible["chat_options"]),
            {"temperature", "top_p", "max_output_tokens", "system_prompt"},
        )
        self.assertEqual(compatible["model_load_options"], [])

    async def test_model_capability_provenance_distinguishes_reported_from_missing(self):
        async def handler(_request):
            return httpx.Response(200, json={"models": [
                {"key": "reported", "capabilities": {"vision": False}},
                {"key": "not-reported"},
            ]})

        adapter = LMStudioNativeAdapter(
            "http://runtime.test",
            client_factory=mock_client_factory(handler),
        )
        models = await adapter.list_models()

        self.assertEqual(models[0]["capabilities"], {"vision": False})
        self.assertTrue(models[0]["capabilities_reported"])
        self.assertEqual(models[1]["capabilities"], {})
        self.assertFalse(models[1]["capabilities_reported"])

        compatible = OpenAICompatibleAdapter("http://runtime.test")
        self.assertFalse(compatible.capabilities.model_load)


class RuntimeAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_adapter_normalizes_inventory_without_losing_supported_metadata(self):
        async def handler(request):
            self.assertEqual(request.url.path, "/api/v1/models")
            self.assertEqual(request.headers.get("Authorization"), "Bearer test-token")
            return httpx.Response(200, json={"models": [
                {
                    "key": "publisher/qwen-test",
                    "display_name": "Qwen test",
                    "type": "llm",
                    "quantization": "Q4_K_M",
                    "loaded_instances": [{"id": "loaded-1"}, "invalid"],
                    "capabilities": {"vision": False},
                    "reasoning": {"default": "on"},
                },
                {"id": "bad-model", "loaded_instances": 42,
                 "capabilities": "invalid", "reasoning": []},
                {"id": {"unexpected": "object"}},
                None,
            ]})

        adapter = LMStudioNativeAdapter(
            "http://runtime.test/",
            {"Authorization": "Bearer test-token"},
            client_factory=mock_client_factory(handler),
        )
        models = await adapter.list_models()

        self.assertEqual(len(models), 2)
        self.assertEqual(models[0]["id"], "publisher/qwen-test")
        self.assertEqual(models[0]["name"], "Qwen test")
        self.assertEqual(models[0]["quantization"], "Q4_K_M")
        self.assertEqual(models[0]["loaded_instances"], [{"id": "loaded-1"}])
        self.assertTrue(models[0]["is_loaded"])
        self.assertEqual(models[0]["capabilities"], {"vision": False})
        self.assertEqual(models[0]["reasoning"], {"default": "on"})
        self.assertEqual(models[1]["loaded_instances"], [])
        self.assertFalse(models[1]["is_loaded"])
        self.assertEqual(models[1]["capabilities"], {})
        self.assertEqual(models[1]["reasoning"], {})
        self.assertEqual(models[1]["quantization"], {})

    async def test_discovery_falls_back_to_openai_compatible_inventory(self):
        async def handler(request):
            if request.url.path == "/api/v1/models":
                return httpx.Response(200, json=["unexpected", "array"])
            if request.url.path == "/v1/models":
                return httpx.Response(200, json={"data": [
                    {"id": "qwen-test"},
                    {"id": 42},
                    {"id": ""},
                    {"id": None},
                    "invalid",
                ]})
            return httpx.Response(404)

        discovery = await discover_runtime(
            "http://runtime.test",
            client_factory=mock_client_factory(handler),
        )

        self.assertTrue(discovery.connected)
        self.assertIsInstance(discovery.adapter, OpenAICompatibleAdapter)
        self.assertEqual(discovery.adapter.api_mode, "openai_compatible")
        self.assertFalse(discovery.adapter.supports_model_management)
        self.assertEqual([model["id"] for model in discovery.models], ["qwen-test", "42"])
        self.assertTrue(discovery.models[0]["is_loaded"])

    async def test_discovery_reports_unavailable_when_both_inventories_are_invalid(self):
        async def handler(request):
            if request.url.path == "/api/v1/models":
                return httpx.Response(404, text="native endpoint unavailable")
            if request.url.path == "/v1/models":
                return httpx.Response(200, json={"data": {"id": "not-an-array"}})
            return httpx.Response(404)

        discovery = await discover_runtime(
            "http://runtime.test",
            client_factory=mock_client_factory(handler),
        )

        self.assertFalse(discovery.connected)
        self.assertIsNone(discovery.adapter)
        self.assertEqual(discovery.models, [])
        self.assertIn("data array", discovery.error)

    async def test_native_management_request_preserves_http_status_and_response(self):
        async def handler(request):
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.path, "/api/v1/models/load")
            self.assertEqual(request.headers.get("Authorization"), "Bearer secret")
            self.assertEqual(await request.aread(), b'{"model":"qwen-test"}')
            return httpx.Response(200, json={"success": True, "instance_id": "loaded-1"})

        adapter = LMStudioNativeAdapter(
            "http://runtime.test",
            {"Authorization": "Bearer secret"},
            client_factory=mock_client_factory(handler),
        )
        result = await adapter.request_json(
            "POST",
            "/api/v1/models/load",
            {"model": "qwen-test"},
        )
        self.assertEqual(result, {"success": True, "instance_id": "loaded-1"})

    async def test_native_management_http_errors_remain_distinguishable(self):
        async def handler(_request):
            return httpx.Response(409, text="model already loaded")

        adapter = LMStudioNativeAdapter(
            "http://runtime.test",
            client_factory=mock_client_factory(handler),
        )
        with self.assertRaises(RuntimeAdapterHTTPError) as caught:
            await adapter.request_json("POST", "/api/v1/models/load", {"model": "qwen-test"})

        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(caught.exception.detail, "model already loaded")

    async def test_openai_compatible_adapter_rejects_native_management_operations(self):
        adapter = OpenAICompatibleAdapter("http://runtime.test")
        with self.assertRaises(RuntimeCapabilityError):
            await adapter.request_json("POST", "/api/v1/models/load", {"model": "qwen-test"})

    async def test_native_management_adapter_rejects_non_native_endpoints(self):
        adapter = LMStudioNativeAdapter("http://runtime.test")
        with self.assertRaises(ValueError):
            await adapter.request_json("POST", "/v1/models", None)


    async def test_native_stream_ignores_non_object_frames_and_preserves_valid_events(self):
        async def handler(_request):
            body = (
                "data: []\n\n"
                "data: \"not-an-object\"\n\n"
                "data: {invalid json\n\n"
                'data: {"type":"message.delta","content":"valid native frame"}\n\n'
            )
            return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

        adapter = LMStudioNativeAdapter(
            "http://runtime.test",
            client_factory=mock_client_factory(handler),
        )
        events = [event async for event in adapter.stream_chat({"model": "qwen-test", "input": "test"})]

        self.assertEqual(
            events,
            [RuntimeEvent("text_delta", {"content": "valid native frame"})],
        )

    async def test_native_stream_retries_stale_previous_response_id_once(self):
        requests = []

        async def handler(request):
            payload = json.loads(await request.aread())
            requests.append(payload)
            if payload.get("previous_response_id"):
                return httpx.Response(404, text='{"error":"previous_response_id not found"}')
            return httpx.Response(
                200,
                content='data: {"type":"message.delta","content":"rebuilt transcript answer"}\n\n',
                headers={"content-type": "text/event-stream"},
            )

        adapter = LMStudioNativeAdapter(
            "http://runtime.test",
            client_factory=mock_client_factory(handler),
        )
        primary = {
            "model": "qwen-test",
            "input": "follow-up",
            "previous_response_id": "stale-response",
        }
        fallback = {
            "model": "qwen-test",
            "input": "earlier question\n\nEarlier answer\n\nCurrent question",
        }
        events = [
            event async for event in adapter.stream_chat(primary, fallback_payload=fallback)
        ]

        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0]["previous_response_id"], "stale-response")
        self.assertNotIn("previous_response_id", requests[1])
        self.assertEqual(requests[1]["input"], fallback["input"])
        self.assertEqual(
            events,
            [RuntimeEvent("text_delta", {"content": "rebuilt transcript answer"})],
        )

    async def test_native_stream_returns_non_stale_http_error_without_retry(self):
        requests = []

        async def handler(_request):
            requests.append(True)
            return httpx.Response(503, text="runtime is starting")

        adapter = LMStudioNativeAdapter(
            "http://runtime.test",
            client_factory=mock_client_factory(handler),
        )
        events = [
            event async for event in adapter.stream_chat(
                {"model": "qwen-test", "previous_response_id": "stale"},
                fallback_payload={"model": "qwen-test", "input": "rebuilt"},
            )
        ]

        self.assertEqual(len(requests), 1)
        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], RuntimeStreamError)
        self.assertEqual(events[0].status_code, 503)
        self.assertEqual(events[0].message, "runtime is starting")

    async def test_openai_stream_stops_at_done_and_ignores_non_object_frames(self):
        async def handler(_request):
            body = (
                "data: []\n\n"
                'data: {"choices":[{"delta":{"content":"compatible answer"}}]}\n\n'
                "data: [DONE]\n\n"
                'data: {"choices":[{"delta":{"content":"must not be emitted"}}]}\n\n'
            )
            return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

        adapter = OpenAICompatibleAdapter(
            "http://runtime.test",
            client_factory=mock_client_factory(handler),
        )
        events = [event async for event in adapter.stream_chat({"model": "qwen-test", "messages": []})]

        self.assertEqual(len(events), 2)
        self.assertEqual(events[0], RuntimeEvent("text_delta", {"content": "compatible answer"}))
        self.assertEqual(events[1], RuntimeEvent("finished", {}))


    async def test_native_stream_maps_progress_tool_and_aggregate_frames(self):
        async def handler(_request):
            frames = [
                {"type": "prompt_processing.start"},
                {"type": "model_load.end", "load_time_seconds": 1.25},
                {"type": "reasoning.delta", "content": "internal"},
                {"type": "tool_call.start", "tool": "search", "provider_info": {"plugin_id": "mcp/project"}},
                {"type": "tool_call.arguments", "tool": "search", "arguments": {"query": "readme"}},
                {"type": "tool_call.success", "tool": "search", "arguments": {"query": "readme"}, "output": "found"},
                {"type": "chat.end", "result": {
                    "response_id": "resp-1",
                    "stats": {"input_tokens": 5, "total_output_tokens": 8},
                    "output": [
                        {"type": "message", "content": "answer"},
                        {"type": "reasoning", "content": "internal"},
                        {"type": "tool_call", "tool": "search", "arguments": {"query": "readme"}, "output": "found"},
                    ],
                }},
            ]
            body = "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames)
            return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

        adapter = LMStudioNativeAdapter(
            "http://runtime.test",
            client_factory=mock_client_factory(handler),
        )
        events = [event async for event in adapter.stream_chat({"model": "qwen-test", "input": "test"})]

        self.assertEqual([event.kind for event in events], [
            "progress", "progress", "reasoning_delta", "tool_started",
            "tool_arguments", "tool_succeeded", "finished",
        ])
        self.assertEqual(events[0].data, {
            "stage": "prompt_processing", "progress": 0, "label": "Processing prompt",
        })
        self.assertEqual(events[1].data["duration_seconds"], 1.25)
        self.assertEqual(events[3].data["provider_info"], {"plugin_id": "mcp/project"})
        self.assertEqual(events[-1].data["response_id"], "resp-1")
        self.assertEqual(events[-1].data["usage"]["input_tokens"], 5)
        self.assertEqual(events[-1].data["message"], "answer")
        self.assertEqual(events[-1].data["reasoning"], "internal")
        self.assertEqual(events[-1].data["tool_calls"][0]["output"], "found")

    async def test_openai_stream_normalizes_fragmented_function_tool_calls(self):
        async def handler(request):
            payload = json.loads(request.content)
            self.assertEqual(payload["tools"][0]["type"], "function")
            frames = [
                {"choices": [{"delta": {"tool_calls": [{
                    "index": 0,
                    "id": "call-123",
                    "type": "function",
                    "function": {"name": "mcp_ab", "arguments": '{"query"'},
                }]}}]},
                {"choices": [{"delta": {"tool_calls": [{
                    "index": 0,
                    "function": {"name": "cd", "arguments": ':"sample"}'},
                }]}, "finish_reason": "tool_calls"}]},
            ]
            body = "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames)
            return httpx.Response(200, content=body + "data: [DONE]\n\n", headers={"content-type": "text/event-stream"})

        adapter = OpenAICompatibleAdapter(
            "http://runtime.test",
            client_factory=mock_client_factory(handler),
        )
        events = [event async for event in adapter.stream_chat({
            "model": "qwen-test",
            "messages": [],
            "tools": [{
                "type": "function",
                "function": {
                    "name": "mcp_abcd",
                    "description": "Test function",
                    "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
                },
            }],
            "tool_choice": "auto",
        })]

        calls = [event for event in events if event.kind == "tool_call_requested"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].data, {
            "id": "call-123",
            "name": "mcp_abcd",
            "arguments": {"query": "sample"},
        })
        self.assertEqual(events[-1], RuntimeEvent("finished", {}))

    async def test_openai_stream_rejects_malformed_tool_call_arguments(self):
        async def handler(_request):
            frame = {"choices": [{"delta": {"tool_calls": [{
                "index": 0,
                "id": "call-bad",
                "type": "function",
                "function": {"name": "mcp_bad", "arguments": "{not json"},
            }]}}]}
            body = "data: " + json.dumps(frame) + "\n\n" + "data: [DONE]\n\n"
            return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

        adapter = OpenAICompatibleAdapter(
            "http://runtime.test",
            client_factory=mock_client_factory(handler),
        )
        events = [event async for event in adapter.stream_chat({"model": "qwen-test", "messages": []})]

        rejected = [event for event in events if event.kind == "tool_call_rejected"]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0].data["id"], "call-bad")
        self.assertIn("malformed JSON", rejected[0].data["reason"])
        self.assertEqual(events[-1].kind, "finished")

    async def test_openai_stream_rejects_oversized_tool_call_arguments(self):
        async def handler(_request):
            frame = {"choices": [{"delta": {"tool_calls": [{
                "index": 0,
                "id": "call-large",
                "type": "function",
                "function": {"name": "mcp_large", "arguments": "x" * (64 * 1024 + 1)},
            }]}}]}
            body = "data: " + json.dumps(frame) + "\n\n" + "data: [DONE]\n\n"
            return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

        adapter = OpenAICompatibleAdapter(
            "http://runtime.test",
            client_factory=mock_client_factory(handler),
        )
        events = [event async for event in adapter.stream_chat({"model": "qwen-test", "messages": []})]

        rejected = [event for event in events if event.kind == "tool_call_rejected"]
        self.assertEqual(len(rejected), 1)
        self.assertIn("64 KiB", rejected[0].data["reason"])

    async def test_openai_stream_maps_usage_reasoning_and_text_to_common_events(self):
        async def handler(_request):
            frame = {
                "usage": {"prompt_tokens": 7, "completion_tokens": 11},
                "choices": [{
                    "delta": {
                        "reasoning": "thinking",
                        "content": "visible",
                    },
                }],
            }
            body = "data: " + json.dumps(frame) + "\n\n" + "data: [DONE]\n\n"
            return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

        adapter = OpenAICompatibleAdapter(
            "http://runtime.test",
            client_factory=mock_client_factory(handler),
        )
        events = [event async for event in adapter.stream_chat({"model": "qwen-test", "messages": []})]

        self.assertEqual([event.kind for event in events], [
            "usage", "reasoning_delta", "text_delta", "finished",
        ])
        self.assertEqual(events[0].data, {"prompt_tokens": 7, "completion_tokens": 11})
        self.assertEqual(events[1].data, {"content": "thinking"})
        self.assertEqual(events[2].data, {"content": "visible"})

    async def test_openai_stream_normalizes_http_failures(self):
        async def handler(_request):
            return httpx.Response(429, text="too many requests")

        adapter = OpenAICompatibleAdapter(
            "http://runtime.test",
            client_factory=mock_client_factory(handler),
        )
        events = [event async for event in adapter.stream_chat({"model": "qwen-test", "messages": []})]

        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], RuntimeStreamError)
        self.assertEqual(events[0].status_code, 429)
        self.assertEqual(events[0].message, "too many requests")


if __name__ == "__main__":
    unittest.main()


class WorkspaceRuntimeAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_discovers_models_and_engine_declared_capabilities(self):
        def handler(request: httpx.Request):
            if request.url.path == "/workspace/v1/models":
                return httpx.Response(200, json={"models": [{
                    "id": "models/sample.gguf",
                    "name": "Sample Model",
                    "type": "llm",
                    "loaded": True,
                    "format": "gguf",
                    "max_context_length": 65536,
                    "capabilities": ["chat"],
                }]})
            if request.url.path == "/workspace/v1/capabilities":
                return httpx.Response(200, json={
                    "protocol": "workspace_runtime_v1",
                    "protocol_version": 1,
                    "tasks": ["chat", "embeddings"],
                    "input_modalities": ["text", "image"],
                    "output_modalities": ["text", "vector"],
                    "streaming": True,
                    "tool_calling": False,
                    "chat_options": ["temperature", "top_p", "max_output_tokens"],
                    "model_load_options": ["context_length", "threads"],
                })
            return httpx.Response(404)

        from runtime_adapters import WorkspaceRuntimeAdapter
        adapter = WorkspaceRuntimeAdapter(
            "http://engine.test",
            client_factory=mock_client_factory(handler),
        )
        models = await adapter.list_models()
        caps = await adapter.discover_capabilities()
        self.assertEqual(models[0]["id"], "models/sample.gguf")
        self.assertTrue(models[0]["is_loaded"])
        self.assertEqual(models[0]["max_context_length"], 65536)
        self.assertEqual(caps.tasks, frozenset({"chat", "embeddings"}))
        self.assertEqual(caps.input_modalities, frozenset({"text", "image"}))
        self.assertIn("max_output_tokens", caps.chat_options)
        self.assertFalse(caps.chat_tool_calling)

    async def test_streams_generic_chat_request_and_preserves_native_events(self):
        requests = []
        frames = [
            {"type": "progress", "stage": "prompt_processing", "progress": 0, "estimated": True},
            {"type": "progress", "stage": "prompt_processing", "progress": 1, "estimated": True},
            {"type": "text_delta", "content": "Hello"},
            {"type": "usage", "prompt_tokens": 14, "completion_tokens": 1, "timing_precision": "first_token_estimate"},
            {"type": "finished", "message": "Hello", "finish_reason": "stop"},
            {"type": "done"},
        ]
        content = "".join(
            "data: " + json.dumps(frame, separators=(",", ":")) + "\n\n"
            for frame in frames
        ).encode()

        def handler(request: httpx.Request):
            if request.url.path == "/workspace/v1/infer":
                requests.append(json.loads(request.content))
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=content)
            return httpx.Response(404)

        from runtime_adapters import WorkspaceRuntimeAdapter
        adapter = WorkspaceRuntimeAdapter(
            "http://engine.test",
            client_factory=mock_client_factory(handler),
        )
        events = [
            event async for event in adapter.stream_chat({
                "model": "models/sample.gguf",
                "messages": [{"role": "user", "content": "Say hello."}],
                "temperature": 0.2,
                "top_p": 0.8,
                "max_tokens": 48,
                "min_p": 0.05,
                "mirostat_tau": 5.0,
                "reasoning_effort": "none",
                "stream": True,
            })
        ]
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["task"], "chat")
        self.assertEqual(requests[0]["model"], "models/sample.gguf")
        self.assertEqual(requests[0]["input"]["messages"][0]["content"], "Say hello.")
        self.assertEqual(requests[0]["parameters"]["max_output_tokens"], 48)
        self.assertEqual(requests[0]["parameters"]["temperature"], 0.2)
        self.assertEqual(requests[0]["parameters"]["min_p"], 0.05)
        self.assertEqual(requests[0]["parameters"]["mirostat_tau"], 5.0)
        self.assertEqual(requests[0]["parameters"]["thinking_mode"], "off")
        finished = [event for event in events if event.kind == "finished"]
        self.assertEqual(len(finished), 1)
        self.assertEqual(finished[0].data["message"], "Hello")
        self.assertIn("text_delta", [event.kind for event in events])
        usage = next(event.data for event in events if event.kind == "usage")
        self.assertEqual(usage["timing_precision"], "first_token_estimate")

    async def test_stream_infer_does_not_require_chat_completion_structure(self):
        requests = []
        frames = [
            {"type": "embedding", "vector": [0.1, 0.2, 0.3]},
            {"type": "done"},
        ]
        content = "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames).encode()

        def handler(request: httpx.Request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=content)

        from runtime_adapters import WorkspaceRuntimeAdapter
        adapter = WorkspaceRuntimeAdapter(
            "http://engine.test",
            client_factory=mock_client_factory(handler),
        )
        events = [
            event async for event in adapter.stream_infer(
                "embeddings", "encoder-1", {"text": "sample"}, {"normalize": True}
            )
        ]
        self.assertEqual(requests[0]["task"], "embeddings")
        self.assertEqual(requests[0]["input"]["text"], "sample")
        self.assertEqual(events[0].kind, "provider_event")
        self.assertEqual(events[0].data["event_type"], "embedding")

    async def test_converts_openai_bridge_tool_schemas_to_neutral_workspace_tools(self):
        requests = []
        frames = [
            {"type": "tool_call", "call_id": "call-1", "tool": "lookup", "arguments": {"q": "test"}},
            {"type": "done"},
        ]
        content = "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames).encode()

        def handler(request: httpx.Request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=content)

        from runtime_adapters import WorkspaceRuntimeAdapter
        adapter = WorkspaceRuntimeAdapter(
            "http://engine.test",
            client_factory=mock_client_factory(handler),
        )
        events = [
            event async for event in adapter.stream_chat({
                "model": "sample",
                "messages": [{"role": "user", "content": "look this up"}],
                "tools": [{
                    "type": "function",
                    "function": {
                        "name": "lookup",
                        "description": "Look up a value.",
                        "parameters": {
                            "type": "object",
                            "properties": {"q": {"type": "string"}},
                            "required": ["q"],
                        },
                    },
                }],
                "tool_choice": "auto",
            })
        ]
        tool = requests[0]["input"]["tools"][0]
        self.assertEqual(tool["name"], "lookup")
        self.assertIn("input_schema", tool)
        self.assertNotIn("function", tool)
        self.assertEqual(requests[0]["parameters"]["tool_policy"], "auto")
        call = next(event for event in events if event.kind == "tool_call_requested")
        self.assertEqual(call.data["id"], "call-1")
        self.assertEqual(call.data["name"], "lookup")
        self.assertEqual(call.data["arguments"]["q"], "test")

    async def test_rejects_capabilities_with_unknown_protocol(self):
        def handler(_request: httpx.Request):
            return httpx.Response(200, json={"protocol": "wrong"})
        from runtime_adapters import WorkspaceRuntimeAdapter
        adapter = WorkspaceRuntimeAdapter(
            "http://engine.test",
            client_factory=mock_client_factory(handler),
        )
        with self.assertRaisesRegex(RuntimeError, "did not return Workspace Runtime capabilities"):
            await adapter.discover_capabilities()
