import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from mcp_directory import MCPDirectoryError, discover_mcp_server_directory


class MCPDirectoryDiscoveryTests(unittest.TestCase):
    def test_detects_node_server_from_package_start_script(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "sample-mcp"
            root.mkdir()
            (root / "package.json").write_text(
                json.dumps({"name": "sample-mcp", "scripts": {"start": "node build/index.js"}}),
                encoding="utf-8",
            )
            with patch("mcp_directory.shutil.which", return_value="/usr/bin/npm"):
                result = discover_mcp_server_directory(str(root))
            self.assertEqual(result["name"], "sample-mcp")
            self.assertEqual(result["command"], "/usr/bin/npm")
            self.assertEqual(result["args"], ["run", "start"])
            self.assertEqual(result["cwd"], str(root.resolve()))

    def test_detects_python_server_and_uses_local_virtual_environment(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            scripts = root / ".venv" / ("Scripts" if os.name == "nt" else "bin")
            scripts.mkdir(parents=True)
            python = scripts / ("python.exe" if os.name == "nt" else "python")
            python.write_bytes(b"MZ" if os.name == "nt" else bytes((0x7F, 0x45, 0x4C, 0x46)))
            server = root / "server.py"
            server.write_text("pass", encoding="utf-8")
            result = discover_mcp_server_directory(str(root))
            self.assertEqual(result["command"], str(python.resolve()))
            self.assertEqual(result["args"], [str(server.resolve())])

    def test_uses_system_python_when_project_has_no_virtual_environment(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            server = root / "server.py"
            server.write_text("pass", encoding="utf-8")
            python_command = "C:/Python/python.exe" if os.name == "nt" else "/usr/bin/python3"
            with patch("mcp_directory.shutil.which", return_value=python_command):
                result = discover_mcp_server_directory(str(root))
            self.assertEqual(result["command"], python_command)
            self.assertEqual(result["args"], [str(server.resolve())])

    def test_rejects_folder_without_recognizable_server_entry(self):
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(MCPDirectoryError, "could not identify"):
                discover_mcp_server_directory(temporary)

    def test_rejects_file_instead_of_folder(self):
        with tempfile.TemporaryDirectory() as temporary:
            file_path = Path(temporary) / "server.py"
            file_path.write_text("pass", encoding="utf-8")
            with self.assertRaisesRegex(MCPDirectoryError, "Select a folder"):
                discover_mcp_server_directory(str(file_path))

    def test_detects_first_party_integration_role_from_package_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "package.json").write_text(json.dumps({
                "name": "ai-workspace-memory-mcp",
                "main": "server.mjs",
                "aiWorkspace": {"integration": "memory"},
            }), encoding="utf-8")
            (root / "server.mjs").write_text("process.stdin.resume()", encoding="utf-8")
            with patch("mcp_directory.shutil.which", return_value="/usr/bin/node"):
                result = discover_mcp_server_directory(str(root))
            self.assertEqual(result["integration_role"], "memory")
            self.assertEqual(result["args"], [str((root / "server.mjs").resolve())])

    def test_ignores_unknown_first_party_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "package.json").write_text(json.dumps({
                "name": "third-party-mcp",
                "main": "server.mjs",
                "aiWorkspace": {"integration": "unknown"},
            }), encoding="utf-8")
            (root / "server.mjs").write_text("process.stdin.resume()", encoding="utf-8")
            with patch("mcp_directory.shutil.which", return_value="/usr/bin/node"):
                result = discover_mcp_server_directory(str(root))
            self.assertNotIn("integration_role", result)


if __name__ == "__main__":
    unittest.main()
