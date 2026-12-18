import json
import sys
import tempfile
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from workspace_mcp_integration import (
    WorkspaceMCPIntegrationError,
    save_workspace_controls,
    workspace_controls,
    migrate_legacy_workspace_settings,
)


class WorkspaceMCPIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="workspace-mcp-settings-")
        self.root = Path(self.temporary.name)
        self.project = self.root / "workspace-project"
        self.project.mkdir()
        self.app_data = self.root / "app-data"
        self.server = {
            "id": "workspace-primary",
            "name": "Workspace MCP",
            "transport": "stdio",
            "integration_role": "workspace",
            "cwd": str(self.project),
        }

    def tearDown(self):
        self.temporary.cleanup()

    def test_defaults_to_restricted_safe_mode_and_returns_frontend_contract(self):
        controls = workspace_controls(self.server, self.app_data)
        self.assertFalse(controls["exists"])
        self.assertEqual(controls["permission_mode"], "safe")
        self.assertEqual(controls["access_mode"], "restricted")
        self.assertEqual(Path(controls["allowed_root"]), self.project.resolve())
        self.assertEqual(controls["max_read_lines"], 100)
        self.assertEqual(controls["max_read_chars"], 8000)

    def test_updates_persist_to_the_exact_settings_path_passed_to_server(self):
        controls = save_workspace_controls(self.server, {
            "permission_mode": "operator",
            "access_mode": "restricted",
            "workspace_root": str(self.project),
            "max_read_lines": 700,
            "max_read_chars": 48000,
        }, self.app_data)
        self.assertTrue(controls["exists"])
        self.assertEqual(controls["permission_mode"], "operator")
        self.assertEqual(controls["max_read_lines"], 700)
        self.assertEqual(controls["max_read_chars"], 48000)
        stored = json.loads(Path(controls["settings_path"]).read_text(encoding="utf-8"))
        self.assertEqual(stored["permissionMode"], "operator")
        self.assertEqual(stored["allowedRoot"], str(self.project.resolve()))

    def test_unrestricted_mode_removes_restricted_root_without_losing_workspace_root(self):
        controls = save_workspace_controls(self.server, {
            "access_mode": "unrestricted",
            "workspace_root": str(self.project),
        }, self.app_data)
        self.assertEqual(controls["access_mode"], "unrestricted")
        self.assertIsNone(controls["allowed_root"])
        self.assertEqual(controls["workspace_root"], str(self.project.resolve()))

    def test_migrates_existing_legacy_unified_mcp_settings_without_losing_controls(self):
        legacy = self.root / "legacy-unified-mcp"
        legacy.mkdir()
        (legacy / "package.json").write_text(
            json.dumps({"name": "unified-local-ai-mcp"}), encoding="utf-8"
        )
        (legacy / "server.mjs").write_text("process.stdin.resume()", encoding="utf-8")
        legacy_data = self.root / "legacy-data"
        legacy_data.mkdir()
        legacy_settings = legacy_data / "workspace-settings.json"
        legacy_settings.write_text(json.dumps({
            "schemaVersion": 2,
            "permissionMode": "operator",
            "accessMode": "restricted",
            "workspaceRoot": str(self.project),
            "allowedRoot": str(self.project),
            "maxReadLines": 750,
            "maxReadChars": 64000,
        }), encoding="utf-8")
        legacy_server = {
            "id": "unified-old",
            "transport": "stdio",
            "cwd": str(legacy),
            "args": ["server.mjs"],
            "env": {
                "WORKSPACE_SETTINGS_PATH": str(legacy_settings),
                "WORKSPACE_ROOT": str(self.project),
            },
        }
        migrated = migrate_legacy_workspace_settings(
            legacy_server, self.server, self.app_data
        )
        self.assertTrue(migrated)
        controls = workspace_controls(self.server, self.app_data)
        self.assertEqual(controls["permission_mode"], "operator")
        self.assertEqual(controls["access_mode"], "restricted")
        self.assertEqual(controls["max_read_lines"], 750)
        self.assertEqual(controls["max_read_chars"], 64000)
        self.assertEqual(controls["workspace_root"], str(self.project.resolve()))
        self.assertFalse(migrate_legacy_workspace_settings(
            legacy_server, self.server, self.app_data
        ))

    def test_non_workspace_server_cannot_read_or_write_workspace_controls(self):
        other = dict(self.server, integration_role="memory")
        self.assertIsNone(workspace_controls(other, self.app_data))
        with self.assertRaises(WorkspaceMCPIntegrationError):
            save_workspace_controls(other, {}, self.app_data)

    def test_rejects_out_of_range_limits_and_missing_workspace_folder(self):
        with self.assertRaises(WorkspaceMCPIntegrationError):
            save_workspace_controls(self.server, {"max_read_lines": 20}, self.app_data)
        with self.assertRaises(WorkspaceMCPIntegrationError):
            save_workspace_controls(self.server, {
                "workspace_root": str(self.root / "does-not-exist"),
            }, self.app_data)


if __name__ == "__main__":
    unittest.main()
