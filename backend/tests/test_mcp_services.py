import os
import sys
import tempfile
import unittest
from pathlib import Path

TEST_BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TEST_BACKEND))

from mcp_services import (  # noqa: E402
    MCPConfigConflictError,
    MCPConfigError,
    MCPConfigRepository,
    MCPConfigService,
    MCPServerValidator,
)


class MCPServerValidatorTests(unittest.TestCase):
    def test_normalizes_stdio_definition_and_keeps_secrets_private(self):
        record = MCPServerValidator.normalize({
            "id": "Local Filesystem",
            "name": " Local Filesystem ",
            "transport": "stdio",
            "command": "node",
            "args": ["server.mjs"],
            "cwd": "C:/mcp/filesystem",
            "env": {"FILESYSTEM_TOKEN": "private-value"},
        })

        self.assertEqual(record["id"], "local-filesystem")
        self.assertEqual(record["name"], "Local Filesystem")
        self.assertEqual(record["args"], ["server.mjs"])
        self.assertEqual(record["env"]["FILESYSTEM_TOKEN"], "private-value")

    def test_normalizes_loopback_http_endpoint(self):
        record = MCPServerValidator.normalize({
            "name": "Local MCP",
            "transport": "http",
            "url": "http://localhost:8080/mcp",
        })
        self.assertEqual(record["transport"], "http")
        self.assertEqual(record["url"], "http://localhost:8080/mcp")

    def test_rejects_missing_stdio_command(self):
        with self.assertRaisesRegex(MCPConfigError, "Command is required"):
            MCPServerValidator.normalize({"name": "Missing command"})

    def test_rejects_credentials_embedded_in_endpoint_url(self):
        with self.assertRaisesRegex(MCPConfigError, "Do not put credentials"):
            MCPServerValidator.normalize({
                "name": "Remote MCP",
                "transport": "http",
                "url": "https://user:password@example.com/mcp",
            })

    def test_rejects_remote_http_credentials(self):
        with self.assertRaisesRegex(MCPConfigError, "require HTTPS"):
            MCPServerValidator.normalize({
                "name": "Remote MCP",
                "transport": "http",
                "url": "http://example.com/mcp",
                "headers": {"Authorization": "Bearer secret"},
            })

    def test_rejects_remote_http_token_query_parameter(self):
        with self.assertRaisesRegex(MCPConfigError, "require HTTPS"):
            MCPServerValidator.normalize({
                "name": "Remote MCP",
                "transport": "http",
                "url": "http://example.com/mcp?api_key=secret",
            })

    def test_rejects_invalid_header_names_and_line_breaks(self):
        for headers in (
            {"Bad Header": "value"},
            {"Authorization": "Bearer secret\r\nX-Injected: yes"},
        ):
            with self.subTest(headers=headers), self.assertRaises(MCPConfigError):
                MCPServerValidator.normalize({
                    "name": "Remote MCP",
                    "transport": "http",
                    "url": "https://example.com/mcp",
                    "headers": headers,
                })

    def test_rejects_non_boolean_enabled_flag(self):
        with self.assertRaisesRegex(MCPConfigError, "Enabled must be a boolean"):
            MCPServerValidator.normalize({
                "name": "MCP",
                "command": "node",
                "enabled": "false",
            })


class MCPConfigRepositoryTests(unittest.TestCase):
    def test_load_missing_file_returns_empty_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = MCPConfigRepository(Path(directory) / "missing" / "servers.json")
            self.assertEqual(repository.load(), {"schema_version": 1, "servers": []})

    def test_round_trip_and_private_file_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "servers.json"
            repository = MCPConfigRepository(path)
            data = {
                "schema_version": 99,
                "servers": [{
                    "id": "local",
                    "name": "Local",
                    "transport": "stdio",
                    "enabled": True,
                    "command": "node",
                    "args": [],
                    "env": {"ACCESS_TOKEN": "secret"},
                }],
            }

            repository.save(data)
            loaded = repository.load()
            self.assertEqual(loaded["schema_version"], 1)
            self.assertEqual(loaded["servers"][0]["env"]["ACCESS_TOKEN"], "secret")
            self.assertEqual(list(Path(directory).glob("*.tmp")), [])
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_rejects_corrupt_configuration_without_overwriting_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "servers.json"
            path.write_text("{ invalid", encoding="utf-8")
            repository = MCPConfigRepository(path)

            with self.assertRaisesRegex(MCPConfigError, "Could not read"):
                repository.load()
            self.assertEqual(path.read_text(encoding="utf-8"), "{ invalid")

    def test_rejects_non_object_server_records(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "servers.json"
            path.write_text('{"servers":["not-an-object"]}', encoding="utf-8")
            with self.assertRaisesRegex(MCPConfigError, "list of server objects"):
                MCPConfigRepository(path).load()

    def test_rejects_symlinked_configuration_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "target.json"
            target.write_text('{"servers":[]}', encoding="utf-8")
            link = root / "servers.json"
            try:
                link.symlink_to(target)
            except OSError as exc:
                if getattr(exc, "winerror", None) in {5, 1314} or getattr(exc, "errno", None) in {1, 13, 95}:
                    self.skipTest("This environment does not permit creating file symlinks.")
                raise

            with self.assertRaisesRegex(MCPConfigError, "regular file"):
                MCPConfigRepository(link).load()


class MCPConfigServiceTests(unittest.TestCase):
    def test_crud_preserves_secrets_on_partial_update_and_redacts_api_records(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MCPConfigService(MCPConfigRepository(Path(directory) / "servers.json"))
            created = service.create_server({
                "name": "Local Tools",
                "transport": "stdio",
                "command": "node",
                "args": ["server.mjs", "--token", "private-arg"],
                "env": {"API_TOKEN": "private-env"},
            })

            self.assertEqual(created["name"], "Local Tools")
            self.assertTrue(created["has_env"])
            self.assertNotIn("command", created)
            self.assertNotIn("args", created)
            self.assertNotIn("env", created)
            self.assertNotIn("private-arg", repr(created))
            self.assertNotIn("private-env", repr(created))

            updated = service.update_server(created["id"], {"enabled": False})
            self.assertFalse(updated["enabled"])
            stored = service.repository.load()["servers"][0]
            self.assertEqual(stored["env"]["API_TOKEN"], "private-env")
            self.assertEqual(stored["args"][-1], "private-arg")

            self.assertEqual(service.list_servers(), [updated])
            service.delete_server(created["id"])
            self.assertEqual(service.list_servers(), [])

    def test_duplicate_ids_and_id_changes_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MCPConfigService(MCPConfigRepository(Path(directory) / "servers.json"))
            created = service.create_server({
                "id": "same",
                "name": "First",
                "transport": "stdio",
                "command": "node",
            })
            with self.assertRaises(MCPConfigConflictError):
                service.create_server({
                    "id": "same",
                    "name": "Second",
                    "transport": "stdio",
                    "command": "node",
                })
            with self.assertRaises(MCPConfigConflictError):
                service.update_server(created["id"], {"id": "changed", "name": "Changed"})

    def test_missing_server_update_and_delete_raise_key_error(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MCPConfigService(MCPConfigRepository(Path(directory) / "servers.json"))
            with self.assertRaises(KeyError):
                service.update_server("missing", {"name": "Missing"})
            with self.assertRaises(KeyError):
                service.delete_server("missing")


if __name__ == "__main__":
    unittest.main()
