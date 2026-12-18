"""End-to-end tests for the real Workspace MCP through the app's stdio stack."""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from mcp_connections import MCPConnectionRegistry
from mcp_processes import MCPProcessSupervisor
from mcp_services import MCPConfigRepository, MCPConfigService
from mcp_stdio import MCPStdioProbe


BACKEND_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_ROOT = BACKEND_ROOT / "tests" / "fixtures" / "workspace_mcp"


class EmptyCredentialStore:
    def set_secret(self, reference, value):
        raise AssertionError("This fixture does not need credentials.")

    def get_secret(self, reference):
        return None

    def delete_secret(self, reference):
        return None


@unittest.skipUnless(shutil.which("node") or shutil.which("node.exe"), "Node.js is required for the Workspace MCP integration test.")
class WorkspaceMcpEndToEndTests(unittest.TestCase):
    def test_search_runs_through_app_supervisor_stdio_registry_and_workspace_server(self):
        node = shutil.which("node") or shutil.which("node.exe")
        self.assertTrue((FIXTURE_ROOT / "server.mjs").is_file())
        self.assertTrue((FIXTURE_ROOT / "workspace.mjs").is_file())
        self.assertTrue((FIXTURE_ROOT / "workspace-core.mjs").is_file())

        with tempfile.TemporaryDirectory(prefix="workspace-mcp-e2e-") as temporary:
            root = Path(temporary)
            workspace = root / "selected-workspace"
            app_data = root / "app-data"
            workspace.mkdir()
            app_data.mkdir()

            for index in range(1200):
                (workspace / f"project-{index:04d}.txt").write_text(
                    f"ordinary project documentation {index}\\n",
                    encoding="utf-8",
                )
            (workspace / "zz-final-search-target.txt").write_text(
                "end to end search sentinel\\n",
                encoding="utf-8",
            )

            config_service = MCPConfigService(
                MCPConfigRepository(root / "mcp_servers.json"),
                EmptyCredentialStore(),
            )
            server = config_service.create_server({
                "name": "Workspace MCP end-to-end fixture",
                "transport": "stdio",
                "command": node,
                "args": ["server.mjs"],
                "cwd": str(FIXTURE_ROOT),
                "integration_role": "workspace",
                "allowed_tools": ["search"],
            })

            settings_path = (
                app_data / "mcp-workspace" / server["id"] / "workspace-settings.json"
            )
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            settings_path.write_text(
                json.dumps({
                    "schemaVersion": 2,
                    "accessMode": "restricted",
                    "allowedRoot": str(workspace),
                    "workspaceRoot": str(workspace),
                    "permissionMode": "safe",
                    "maxReadLines": 100,
                    "maxReadChars": 8000,
                }),
                encoding="utf-8",
            )

            supervisor = MCPProcessSupervisor(app_data_dir=app_data)
            probe = MCPStdioProbe(
                config_service,
                supervisor,
                request_timeout=60.0,
                total_timeout=60.0,
            )
            registry = MCPConnectionRegistry(config_service, probe)
            try:
                status = registry.connect(server["id"])
                self.assertTrue(status.connected)
                self.assertEqual(status.tool_count, 3)

                response = registry.call_tool(
                    server["id"],
                    "search",
                    {"query": "end to end search sentinel", "path": "."},
                )

                result = response["result"]
                self.assertFalse(result.get("isError", False))
                output = result["content"][0]["text"]
                self.assertIn(
                    "zz-final-search-target.txt:1: end to end search sentinel",
                    output,
                )
                self.assertIn("Searched 1201 files.", output)
                self.assertTrue(registry.status(server["id"]).connected)
            finally:
                registry.disconnect_all()
                supervisor.stop_all()


if __name__ == "__main__":
    unittest.main()
