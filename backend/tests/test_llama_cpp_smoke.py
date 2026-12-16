import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from smoke_test_llama_cpp import resolve_server_url


class LlamaCppSmokeTestConfigurationTests(unittest.TestCase):
    def test_prefers_llama_cpp_specific_server_origin(self):
        with patch.dict(
            os.environ,
            {
                "LLAMA_CPP_BASE_URL": "http://127.0.0.1:9931/",
                "MODEL_SERVER_BASE_URL": "http://127.0.0.1:1234",
            },
            clear=True,
        ):
            self.assertEqual(resolve_server_url(), "http://127.0.0.1:9931")

    def test_uses_workspace_runtime_origin_when_no_specific_url_is_set(self):
        with patch.dict(
            os.environ,
            {"MODEL_SERVER_BASE_URL": "http://192.0.2.10:8080"},
            clear=True,
        ):
            self.assertEqual(resolve_server_url(), "http://192.0.2.10:8080")

    def test_defaults_to_llama_cpp_server_port(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(resolve_server_url(), "http://127.0.0.1:9931")

    def test_rejects_endpoint_paths_instead_of_server_origins(self):
        for value in (
            "http://127.0.0.1:9931/v1",
            "http://127.0.0.1:9931/v1/models",
            "http://127.0.0.1:9931/api/v1/models",
        ):
            with self.subTest(value=value), patch.dict(
                os.environ, {"LLAMA_CPP_BASE_URL": value}, clear=True
            ):
                with self.assertRaisesRegex(ValueError, "server origin only"):
                    resolve_server_url()

    def test_rejects_credentials_query_and_fragment(self):
        for value in (
            "http://user:password@127.0.0.1:9931",
            "http://127.0.0.1:9931?token=secret",
            "http://127.0.0.1:9931#fragment",
        ):
            with self.subTest(value=value), patch.dict(
                os.environ, {"LLAMA_CPP_BASE_URL": value}, clear=True
            ):
                with self.assertRaises(ValueError):
                    resolve_server_url()


if __name__ == "__main__":
    unittest.main()
