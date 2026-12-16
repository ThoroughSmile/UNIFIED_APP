import sys
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from llama_runtime import RUNTIME_ASSETS, RUNTIME_RELEASE


class ManagedLlamaCppSmokeConfigurationTests(unittest.TestCase):
    def test_windows_x64_runtime_asset_is_pinned_and_verifiable(self):
        asset = RUNTIME_ASSETS[("Windows", "x86_64")]
        self.assertIn(RUNTIME_RELEASE, asset["url"])
        self.assertEqual(len(asset["sha256"]), 64)
        self.assertEqual(asset["format"], "zip")
        self.assertEqual(asset["binary"], "llama-server.exe")

    def test_linux_x64_runtime_asset_is_pinned_and_verifiable(self):
        asset = RUNTIME_ASSETS[("Linux", "x86_64")]
        self.assertIn(RUNTIME_RELEASE, asset["url"])
        self.assertEqual(len(asset["sha256"]), 64)
        self.assertEqual(asset["format"], "tar.gz")
        self.assertEqual(asset["binary"], "llama-server")


if __name__ == "__main__":
    unittest.main()
