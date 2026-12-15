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
    discover_runtime,
)


def mock_client_factory(handler):
    def create_client(**kwargs):
        return httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            **kwargs,
        )
    return create_client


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


if __name__ == "__main__":
    unittest.main()
