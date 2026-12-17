import json
import sys
import tempfile
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from unified_mcp_tools import (
    memory_available,
    save_workspace_controls,
    unified_workspace_location,
    workspace_controls,
)


class UnifiedMCPBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="unified-mcp-bridge-")
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name) / "unified-mcp"
        self.project.mkdir()
        (self.project / "package.json").write_text(
            json.dumps({"name": "unified-local-ai-mcp", "type": "module"}),
            encoding="utf-8",
        )
        (self.project / "server.mjs").write_text("// test server\n", encoding="utf-8")
        self.workspace = Path(self.temp.name) / "allowed-workspace"
        self.workspace.mkdir()
        self.server = {
            "id": "unified",
            "transport": "stdio",
            "command": "node",
            "args": ["server.mjs"],
            "cwd": str(self.project),
            "env": {},
        }

    def test_only_recognizes_the_actual_unified_mcp_package(self):
        self.assertIsNotNone(unified_workspace_location(self.server))
        other = dict(self.server)
        (self.project / "package.json").write_text(
            json.dumps({"name": "some-other-mcp"}),
            encoding="utf-8",
        )
        self.assertIsNone(unified_workspace_location(other))

    def test_reads_and_persists_safe_operator_and_directory_controls(self):
        defaults = workspace_controls(self.server)
        self.assertIsNotNone(defaults)
        self.assertEqual(defaults["permission_mode"], "safe")
        self.assertEqual(defaults["access_mode"], "restricted")

        updated = save_workspace_controls(
            self.server,
            {
                "permission_mode": "operator",
                "access_mode": "restricted",
                "workspace_root": str(self.workspace),
                "max_read_lines": 600,
                "max_read_chars": 36000,
            },
        )
        self.assertEqual(updated["permission_mode"], "operator")
        self.assertEqual(updated["access_mode"], "restricted")
        self.assertEqual(Path(updated["allowed_root"]), self.workspace.resolve())

        settings = json.loads(Path(updated["settings_path"]).read_text(encoding="utf-8"))
        self.assertEqual(settings["permissionMode"], "operator")
        self.assertEqual(settings["accessMode"], "restricted")
        self.assertEqual(settings["workspaceRoot"], str(self.workspace.resolve()))

    def test_unrestricted_mode_removes_the_restricted_folder(self):
        updated = save_workspace_controls(
            self.server,
            {
                "permission_mode": "safe",
                "access_mode": "unrestricted",
                "workspace_root": str(self.workspace),
            },
        )
        self.assertEqual(updated["access_mode"], "unrestricted")
        self.assertIsNone(updated["allowed_root"])

    def test_memory_is_available_only_when_store_file_exists(self):
        self.assertFalse(memory_available(self.server))
        (self.project / "memory-store.mjs").write_text("// memory store\n", encoding="utf-8")
        self.assertTrue(memory_available(self.server))

    def test_memory_file_deletion_action_calls_store_guarded_delete_function(self):
        (self.project / "memory-store.mjs").write_text(
            "export function deleteMemoryFile(fileName) { return { deleted: true, fileName }; }\n",
            encoding="utf-8",
        )
        from unified_mcp_tools import run_memory
        result = run_memory(self.server, "delete_file", {"fileName": "Custom.sqlite"})
        self.assertEqual(result, {"deleted": True, "fileName": "Custom.sqlite"})


    def test_memory_file_deletion_fallback_supports_older_store_exports(self):
        memory_dir = self.project / "MemoryFiles"
        memory_dir.mkdir()
        target = memory_dir / "Custom.sqlite"
        target.write_text("database fixture", encoding="utf-8")
        for suffix in ("-wal", "-shm", "-journal"):
            Path(str(target) + suffix).write_text("sidecar fixture", encoding="utf-8")
        (self.project / "memory-store.mjs").write_text(
            """
import path from 'node:path';
import { fileURLToPath } from 'node:url';
const root = path.join(path.dirname(fileURLToPath(import.meta.url)), 'MemoryFiles');
let activeMemoryFile = 'Custom.sqlite';
export const DEFAULT_MEMORY_FILES = [
  { fileName: 'Save File 1.sqlite' },
  { fileName: 'Save File 2.sqlite' },
  { fileName: 'Save File 3.sqlite' },
];
export function validateMemoryFileName(name) {
  if (typeof name !== 'string' || !/^[A-Za-z0-9 ._-]+\\.sqlite$/i.test(name)) throw new Error('Invalid file name');
  return name;
}
export function resolveMemoryFile(name) { return path.join(root, validateMemoryFileName(name)); }
export function openMemoryDatabase(filePath) { return { close() {} }; }
export function readSettings() { return { activeMemoryFile }; }
export function writeSettings(settings) { activeMemoryFile = settings.activeMemoryFile; return settings; }
""",
            encoding="utf-8",
        )
        from unified_mcp_tools import run_memory
        result = run_memory(self.server, "delete_file", {"fileName": "Custom.sqlite"})
        self.assertTrue(result["deleted"])
        self.assertEqual(result["activeMemoryFile"], "Save File 1.sqlite")
        self.assertFalse(target.exists())
        for suffix in ("-wal", "-shm", "-journal"):
            self.assertFalse(Path(str(target) + suffix).exists())


if __name__ == "__main__":
    unittest.main()
