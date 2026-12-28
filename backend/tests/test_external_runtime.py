import sys
import tempfile
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from external_runtime import ExternalRuntimeError, ExternalRuntimeManager


class ExternalRuntimeManagerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.manager = ExternalRuntimeManager(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def test_configures_loopback_server_without_exposing_bearer_token(self):
        status = self.manager.configure(
            "NEW_1 local test",
            "http://127.0.0.1:8080/",
            "local-test-token",
        )
        self.assertTrue(status["configured"])
        self.assertEqual(status["base_url"], "http://127.0.0.1:8080")
        self.assertTrue(status["api_key_configured"])
        self.assertNotIn("api_key", status)
        self.assertEqual(
            self.manager.headers(),
            {"Authorization": "Bearer local-test-token"},
        )

    def test_accepts_localhost_and_ipv6_loopback(self):
        self.assertEqual(
            ExternalRuntimeManager.normalize_base_url("http://localhost:1234"),
            "http://localhost:1234",
        )
        self.assertEqual(
            ExternalRuntimeManager.normalize_base_url("http://[::1]:1234"),
            "http://[::1]:1234",
        )

    def test_rejects_nonlocal_or_non_http_addresses(self):
        for address in (
            "https://127.0.0.1:8080",
            "http://example.com:8080",
            "http://192.168.1.10:8080",
            "http://user:pass@127.0.0.1:8080",
            "http://127.0.0.1:8080/v1",
            "http://127.0.0.1:8080?token=x",
        ):
            with self.subTest(address=address):
                with self.assertRaises(ExternalRuntimeError):
                    ExternalRuntimeManager.normalize_base_url(address)

    def test_rejects_header_injection_in_bearer_token(self):
        with self.assertRaises(ExternalRuntimeError):
            self.manager.configure("Local server", "http://127.0.0.1:8080", "good\r\nBad: yes")

    def test_profile_survives_restart_and_can_be_cleared(self):
        self.manager.configure("Local server", "http://127.0.0.1:8080")
        reloaded = ExternalRuntimeManager(self.temporary.name)
        self.assertTrue(reloaded.configured)
        self.assertEqual(reloaded.status()["name"], "Local server")
        self.assertFalse(reloaded.headers())
        self.assertFalse(reloaded.clear()["configured"])


if __name__ == "__main__":
    unittest.main()
