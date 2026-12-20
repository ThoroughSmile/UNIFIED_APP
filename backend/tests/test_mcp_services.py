import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from pathlib import Path


TEST_BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TEST_BACKEND))

from fastapi.testclient import TestClient
import app as workspace_module
from memory_store import MemoryStore  # noqa: E402
from mcp_services import (  # noqa: E402
    MCPConfigConflictError,
    MCPConfigError,
    MCPConfigRepository,
    MCPConfigService,
    MCPServerValidator,
    OSKeyringCredentialStore,
    CredentialStoreError,
    public_server_record,
)




class UnavailableCredentialStore:
    def set_secret(self, reference, value):
        raise CredentialStoreError("Secure credential storage is unavailable.")

    def get_secret(self, reference):
        raise CredentialStoreError("Secure credential storage is unavailable.")

    def delete_secret(self, reference):
        raise CredentialStoreError("Secure credential storage is unavailable.")


class MemoryCredentialStore:
    def __init__(self):
        self.items = {}

    def set_secret(self, reference, value):
        self.items[reference] = value

    def get_secret(self, reference):
        return self.items.get(reference)

    def delete_secret(self, reference):
        self.items.pop(reference, None)


class NativeKeyringSelectionTests(unittest.TestCase):
    def test_rejects_untrusted_or_null_keyring_backends(self):
        fake_backend_type = type("Keyring", (), {"__module__": "keyring.backends.null", "priority": 1})
        module = type("FakeKeyring", (), {"get_keyring": staticmethod(lambda: fake_backend_type())})()
        store = OSKeyringCredentialStore(keyring_module=module, platform="win32")

        with self.assertRaisesRegex(CredentialStoreError, "Insecure or third-party"):
            store.set_secret("ref", "value")

    def test_accepts_native_windows_credential_manager_backend(self):
        backend_type = type(
            "WinVaultKeyring",
            (),
            {
                "__module__": "keyring.backends.Windows",
                "priority": 1,
            },
        )
        values = {}
        module = type(
            "FakeKeyring",
            (),
            {
                "get_keyring": staticmethod(lambda: backend_type()),
                "set_password": staticmethod(lambda service, username, value: values.__setitem__(username, value)),
                "get_password": staticmethod(lambda service, username: values.get(username)),
                "delete_password": staticmethod(lambda service, username: values.pop(username, None)),
            },
        )()
        store = OSKeyringCredentialStore(keyring_module=module, platform="win32")

        store.set_secret("ref", "credential")
        self.assertEqual(store.get_secret("ref"), "credential")
        store.delete_secret("ref")
        self.assertIsNone(store.get_secret("ref"))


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
        self.assertEqual(record["_secret_env"]["FILESYSTEM_TOKEN"], "private-value")

    def test_normalizes_loopback_http_endpoint(self):
        record = MCPServerValidator.normalize({
            "name": "Local MCP",
            "transport": "http",
            "url": "http://localhost:8080/mcp",
        })
        self.assertEqual(record["transport"], "http")
        self.assertEqual(record["url"], "http://localhost:8080/mcp")
        self.assertNotIn("headers", record)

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
        with self.assertRaisesRegex(MCPConfigError, "must use HTTPS"):
            MCPServerValidator.normalize({
                "name": "Remote MCP",
                "transport": "http",
                "url": "http://example.com/mcp",
                "headers": {"Authorization": "Bearer secret"},
            })

    def test_rejects_remote_http_token_query_parameter(self):
        with self.assertRaisesRegex(MCPConfigError, "Token-like query parameters cannot be stored"):
            MCPServerValidator.normalize({
                "name": "Remote MCP",
                "transport": "http",
                "url": "http://example.com/mcp?api_key=secret",
            })

    def test_remote_http_is_rejected_even_without_credentials(self):
        with self.assertRaisesRegex(MCPConfigError, "must use HTTPS"):
            MCPServerValidator.normalize({
                "name": "Remote MCP",
                "transport": "http",
                "url": "http://example.com/mcp",
            })

    def test_private_network_access_requires_explicit_opt_in_for_ip_literals(self):
        with self.assertRaisesRegex(MCPConfigError, "Enable private-network access"):
            MCPServerValidator.normalize({
                "name": "LAN MCP",
                "transport": "http",
                "url": "https://192.168.1.50/mcp",
            })

        record = MCPServerValidator.normalize({
            "name": "LAN MCP",
            "transport": "http",
            "url": "https://192.168.1.50/mcp",
            "allow_private_network": True,
        })
        self.assertTrue(record["allow_private_network"])

        for address in ("169.254.169.254", "192.0.2.10", "224.0.0.1"):
            with self.subTest(address=address), self.assertRaises(MCPConfigError):
                MCPServerValidator.normalize({
                    "name": "Unsafe MCP",
                    "transport": "http",
                    "url": f"https://{address}/mcp",
                    "allow_private_network": True,
                })

    def test_allow_private_network_must_be_boolean_and_is_http_only(self):
        with self.assertRaisesRegex(MCPConfigError, "must be a boolean"):
            MCPServerValidator.normalize({
                "name": "Remote MCP",
                "transport": "http",
                "url": "https://example.com/mcp",
                "allow_private_network": "true",
            })

        with self.assertRaisesRegex(MCPConfigError, "only applicable to remote HTTP"):
            MCPServerValidator.normalize({
                "name": "Local MCP",
                "transport": "stdio",
                "command": "node",
                "allow_private_network": True,
            })

    def test_transport_managed_headers_cannot_be_overridden(self):
        for name in ("Host", "MCP-Protocol-Version", "Mcp-Method", "Origin", "Content-Length"):
            with self.subTest(name=name), self.assertRaisesRegex(MCPConfigError, "managed by the MCP transport"):
                MCPServerValidator.normalize({
                    "name": "Remote MCP",
                    "transport": "http",
                    "url": "https://example.com/mcp",
                    "headers": {name: "attacker-controlled"},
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


    def test_rejects_secret_flags_in_stdio_arguments(self):
        for args in (["server.mjs", "--api-key", "secret"], ["--token=secret"]):
            with self.subTest(args=args), self.assertRaisesRegex(MCPConfigError, "Credential-like command arguments"):
                MCPServerValidator.normalize({
                    "name": "MCP",
                    "transport": "stdio",
                    "command": "node",
                    "args": args,
                })

    def test_rejects_token_like_query_parameters_even_over_https(self):
        with self.assertRaisesRegex(MCPConfigError, "Token-like query parameters cannot be stored"):
            MCPServerValidator.normalize({
                "name": "Remote MCP",
                "transport": "http",
                "url": "https://example.com/mcp?access_token=secret",
            })

    def test_rejects_non_boolean_enabled_flag(self):
        with self.assertRaisesRegex(MCPConfigError, "Enabled must be a boolean"):
            MCPServerValidator.normalize({
                "name": "MCP",
                "command": "node",
                "enabled": "false",
            })


    def test_allowed_tool_names_are_validated_and_normalized(self):
        record = MCPServerValidator.normalize({
            "name": "Local MCP",
            "command": "node",
            "allowed_tools": ["read_file", "search_files"],
        })
        self.assertEqual(record["allowed_tools"], ["read_file", "search_files"])

        for invalid in (None, "read_file", [""], [" padded "], ["duplicate", "duplicate"], [42], ["x" * 161]):
            with self.subTest(invalid=invalid), self.assertRaises(MCPConfigError):
                MCPServerValidator.normalize({
                    "name": "Invalid Policy",
                    "command": "node",
                    "allowed_tools": invalid,
                })

    def test_per_tool_approval_values_are_validated_and_normalized(self):
        record = MCPServerValidator.normalize({
            "name": "Local MCP",
            "command": "node",
            "tool_approvals": {"read_file": "allow", "delete_file": "ask", "search_files": "off"},
        })
        self.assertEqual(record["tool_approvals"], {
            "read_file": "allow", "delete_file": "ask", "search_files": "off",
        })

        for invalid in (
            None,
            [],
            {"read_file": "sometimes"},
            {" padded ": "allow"},
            {"read_file": 1},
            {"x" * 161: "ask"},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(MCPConfigError):
                MCPServerValidator.normalize({
                    "name": "Invalid Policy",
                    "command": "node",
                    "tool_approvals": invalid,
                })

    def test_per_tool_approval_values_are_validated_and_normalized(self):
        record = MCPServerValidator.normalize({
            "name": "Local MCP",
            "command": "node",
            "tool_approvals": {"read_file": "allow", "delete_file": "ask", "search_files": "off"},
        })
        self.assertEqual(record["tool_approvals"], {
            "read_file": "allow", "delete_file": "ask", "search_files": "off",
        })

        for invalid in (None, [], {"read_file": "sometimes"}, {" padded ": "allow"}, {"read_file": 1}, {"x" * 161: "ask"}):
            with self.subTest(invalid=invalid), self.assertRaises(MCPConfigError):
                MCPServerValidator.normalize({
                    "name": "Invalid Policy",
                    "command": "node",
                    "tool_approvals": invalid,
                })

    def test_disabled_tool_names_are_validated_and_normalized(self):
        record = MCPServerValidator.normalize({
            "name": "Local MCP",
            "command": "node",
            "disabled_tools": ["delete_file", "write_file"],
        })
        self.assertEqual(record["disabled_tools"], ["delete_file", "write_file"])

        for invalid in (
            None,
            "delete_file",
            [""],
            [" padded "],
            ["duplicate", "duplicate"],
            [42],
            ["x" * 161],
        ):
            with self.subTest(invalid=invalid), self.assertRaises(MCPConfigError):
                MCPServerValidator.normalize({
                    "name": "Invalid Policy",
                    "command": "node",
                    "disabled_tools": invalid,
                })

    def test_first_party_integration_roles_are_validated_and_public(self):
        memory = MCPServerValidator.normalize({
            "name": "Memory MCP", "transport": "stdio", "command": "node",
            "args": ["server.mjs"], "integration_role": "memory",
        })
        self.assertEqual(memory["integration_role"], "memory")
        self.assertEqual(public_server_record(memory)["integration_role"], "memory")
        with self.assertRaisesRegex(MCPConfigError, "must be memory or workspace"):
            MCPServerValidator.normalize({
                "name": "Invalid", "command": "node", "integration_role": "combined",
            })
        with self.assertRaisesRegex(MCPConfigError, "must use local stdio"):
            MCPServerValidator.normalize({
                "name": "Remote Memory", "transport": "http",
                "url": "https://example.com/mcp", "integration_role": "memory",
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
                    "credential_refs": {"env": {"ACCESS_TOKEN": "opaque-reference"}},
                }],
            }

            repository.save(data)
            loaded = repository.load()
            self.assertEqual(loaded["schema_version"], 1)
            self.assertNotIn("env", loaded["servers"][0])
            self.assertEqual(loaded["servers"][0]["credential_refs"]["env"]["ACCESS_TOKEN"], "opaque-reference")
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


    def test_rejects_plaintext_credentials_when_reading_or_saving_config(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "servers.json"
            repository = MCPConfigRepository(path)
            path.write_text(
                '{"servers":[{"id":"local","env":{"API_TOKEN":"plaintext"}}]}',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(MCPConfigError, "Plaintext MCP credentials"):
                repository.load()
            with self.assertRaisesRegex(MCPConfigError, "Plaintext MCP credentials"):
                repository.save({"servers": [{"id": "local", "headers": {"Authorization": "secret"}}]})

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
    def test_tool_deny_list_persists_and_is_returned_as_public_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = MCPConfigRepository(Path(directory) / "servers.json")
            service = MCPConfigService(repository, MemoryCredentialStore())
            created = service.create_server({
                "name": "Local Tools",
                "transport": "stdio",
                "command": "node",
                "disabled_tools": ["delete_file"],
                "allowed_tools": ["read_file"],
            })

            self.assertEqual(created["disabled_tools"], ["delete_file"])
            self.assertEqual(created["allowed_tools"], ["read_file"])
            stored = repository.load()["servers"][0]
            self.assertEqual(stored["disabled_tools"], ["delete_file"])
            self.assertEqual(stored["allowed_tools"], ["read_file"])

            updated = service.update_server(created["id"], {"enabled": False})
            self.assertFalse(updated["enabled"])
            self.assertEqual(updated["disabled_tools"], ["delete_file"])
            self.assertEqual(updated["allowed_tools"], ["read_file"])

    def test_crud_preserves_secrets_on_partial_update_and_redacts_api_records(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MCPConfigService(MCPConfigRepository(Path(directory) / "servers.json"), MemoryCredentialStore())
            created = service.create_server({
                "name": "Local Tools",
                "transport": "stdio",
                "command": "node",
                "args": ["server.mjs", "--mode", "private-arg"],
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
            self.assertNotIn("env", stored)
            self.assertNotIn("private-env", repr(stored))
            self.assertEqual(service.get_credentials(created["id"])["env"]["API_TOKEN"], "private-env")
            self.assertEqual(stored["args"][-1], "private-arg")

            self.assertEqual(service.list_servers(), [updated])
            service.delete_server(created["id"])
            self.assertEqual(service.list_servers(), [])


    def test_http_headers_are_stored_outside_the_json_config(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = MCPConfigRepository(Path(directory) / "servers.json")
            credentials = MemoryCredentialStore()
            service = MCPConfigService(repository, credentials)
            created = service.create_server({
                "name": "Remote Service",
                "transport": "http",
                "url": "https://mcp.example.com/mcp",
                "headers": {"Authorization": "Bearer secret-header"},
            })

            self.assertTrue(created["has_headers"])
            persisted = (Path(directory) / "servers.json").read_text(encoding="utf-8")
            self.assertNotIn("secret-header", persisted)
            self.assertEqual(
                service.get_credentials(created["id"])["headers"]["Authorization"],
                "Bearer secret-header",
            )

    def test_replacing_or_clearing_credentials_removes_old_keyring_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            credentials = MemoryCredentialStore()
            service = MCPConfigService(MCPConfigRepository(Path(directory) / "servers.json"), credentials)
            created = service.create_server({
                "name": "Local Tools",
                "transport": "stdio",
                "command": "node",
                "env": {"API_TOKEN": "old-secret"},
            })
            old_reference = service.repository.load()["servers"][0]["credential_refs"]["env"]["API_TOKEN"]

            service.update_server(created["id"], {"env": {"API_TOKEN": "new-secret"}})
            self.assertNotIn(old_reference, credentials.items)
            self.assertEqual(service.get_credentials(created["id"])["env"]["API_TOKEN"], "new-secret")

            new_reference = service.repository.load()["servers"][0]["credential_refs"]["env"]["API_TOKEN"]
            service.update_server(created["id"], {"env": {}})
            self.assertNotIn(new_reference, credentials.items)
            self.assertEqual(service.get_credentials(created["id"])["env"], {})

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


class MCPApiRouteTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="workspace-mcp-api-")
        self.original_service = workspace_module.mcp_config_service
        self.original_memory_store = workspace_module.memory_store
        self.original_connection_registry = workspace_module.mcp_connection_registry
        self.original_default_data_dir = workspace_module.DEFAULT_DATA_DIR
        # Workspace controls persist under DEFAULT_DATA_DIR. Keep API tests fully
        # hermetic so a user's real settings cannot affect test server IDs or
        # return misleading validation failures.
        workspace_module.DEFAULT_DATA_DIR = Path(self.temp_dir.name) / "app-data"
        workspace_module.memory_store = MemoryStore(Path(self.temp_dir.name) / "memory")
        workspace_module.mcp_config_service = MCPConfigService(
            MCPConfigRepository(Path(self.temp_dir.name) / "servers.json"), MemoryCredentialStore()
        )
        self.client_context = TestClient(workspace_module.app, base_url="http://127.0.0.1:8000")
        self.client = self.client_context.__enter__()

    def tearDown(self):
        self.client_context.__exit__(None, None, None)
        workspace_module.mcp_config_service = self.original_service
        workspace_module.memory_store = self.original_memory_store
        workspace_module.mcp_connection_registry = self.original_connection_registry
        workspace_module.DEFAULT_DATA_DIR = self.original_default_data_dir
        self.temp_dir.cleanup()

    def test_routes_create_list_patch_and_delete_without_returning_secrets(self):
        created = self.client.post("/api/mcp/servers", json={
            "name": "Local Tools",
            "transport": "stdio",
            "command": "node",
            "args": ["server.mjs", "--mode", "private-argument"],
            "env": {"API_TOKEN": "private-environment-value"},
        })
        self.assertEqual(created.status_code, 200)
        server = created.json()["server"]
        self.assertTrue(server["has_env"])
        self.assertNotIn("command", server)
        self.assertNotIn("args", server)
        self.assertNotIn("env", server)
        self.assertNotIn("private-argument", created.text)
        self.assertNotIn("private-environment-value", created.text)

        listed = self.client.get("/api/mcp/servers")
        self.assertEqual(listed.status_code, 200)
        listed_record = listed.json()["servers"][0]
        for key, value in server.items():
            self.assertEqual(listed_record[key], value)
        self.assertEqual(listed_record["memory_supported"], False)
        self.assertIsNone(listed_record["workspace_controls"])
        self.assertNotIn("private-environment-value", listed.text)

        updated = self.client.patch(f"/api/mcp/servers/{server['id']}", json={"enabled": False})
        self.assertEqual(updated.status_code, 200)
        self.assertFalse(updated.json()["server"]["enabled"])
        stored = workspace_module.mcp_config_service.repository.load()["servers"][0]
        self.assertNotIn("env", stored)
        self.assertNotIn("private-environment-value", repr(stored))
        self.assertIn("credential_refs", stored)
        self.assertEqual(
            workspace_module.mcp_config_service.get_credentials(server["id"])["env"]["API_TOKEN"],
            "private-environment-value",
        )

        deleted = self.client.delete(f"/api/mcp/servers/{server['id']}")
        self.assertEqual(deleted.status_code, 200)
        self.assertTrue(deleted.json()["deleted"])
        self.assertEqual(self.client.get("/api/mcp/servers").json()["servers"], [])

    def test_secret_writes_fail_closed_when_os_credential_store_is_unavailable(self):
        workspace_module.mcp_config_service = MCPConfigService(
            MCPConfigRepository(Path(self.temp_dir.name) / "unavailable.json"),
            UnavailableCredentialStore(),
        )
        response = self.client.post("/api/mcp/servers", json={
            "name": "Protected MCP",
            "transport": "stdio",
            "command": "node",
            "env": {"API_TOKEN": "must-not-hit-disk"},
        })
        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            workspace_module.mcp_config_service.repository.load()["servers"],
            [],
        )
        config_path = Path(self.temp_dir.name) / "unavailable.json"
        self.assertFalse(config_path.exists())

    def test_routes_return_conflict_for_duplicate_ids(self):
        payload = {
            "id": "same-id",
            "name": "First MCP",
            "transport": "stdio",
            "command": "node",
        }
        self.assertEqual(self.client.post("/api/mcp/servers", json=payload).status_code, 200)
        duplicate = dict(payload, name="Second MCP")
        response = self.client.post("/api/mcp/servers", json=duplicate)
        self.assertEqual(response.status_code, 409)

    def test_routes_reject_insecure_remote_credentials(self):
        response = self.client.post("/api/mcp/servers", json={
            "name": "Remote MCP",
            "transport": "http",
            "url": "http://example.com/mcp",
            "headers": {"Authorization": "Bearer secret"},
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn("must use HTTPS", response.json()["detail"])

    def test_workspace_mode_change_refreshes_the_connected_mcp_tool_inventory(self):
        created = self.client.post("/api/mcp/servers", json={
            "name": "Workspace MCP",
            "transport": "stdio",
            "command": "node",
            "args": ["server.mjs"],
            "cwd": self.temp_dir.name,
            "integration_role": "workspace",
        })
        self.assertEqual(created.status_code, 200)
        server_id = created.json()["server"]["id"]

        class RecordingRegistry:
            def __init__(self):
                self.calls = []

            def status(self, requested_id):
                self.calls.append(("status", requested_id))
                return SimpleNamespace(connected=True)

            def disconnect(self, requested_id):
                self.calls.append(("disconnect", requested_id))

            def connect(self, requested_id):
                self.calls.append(("connect", requested_id))

            def disconnect_all(self):
                self.calls.append(("disconnect_all", None))

        registry = RecordingRegistry()
        workspace_module.mcp_connection_registry = registry
        response = self.client.post(
            f"/api/mcp/servers/{server_id}/workspace-controls",
            json={
                "permission_mode": "operator",
                "access_mode": "restricted",
                "workspace_root": self.temp_dir.name,
                "max_read_lines": 400,
                "max_read_chars": 24000,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["connection_refreshed"])
        self.assertIsNone(response.json()["connection_refresh_error"])
        self.assertEqual(
            registry.calls,
            [("status", server_id), ("disconnect", server_id), ("connect", server_id)],
        )

    def test_memory_mcp_routes_use_app_owned_profiles_and_keep_response_contract(self):
        created = self.client.post("/api/mcp/servers", json={
            "name": "Memory MCP",
            "transport": "stdio",
            "command": "node",
            "args": ["server.mjs"],
            "cwd": self.temp_dir.name,
            "integration_role": "memory",
        })
        self.assertEqual(created.status_code, 200)
        server = created.json()["server"]
        self.assertEqual(server["integration_role"], "memory")

        listed = self.client.get("/api/mcp/servers").json()["servers"]
        memory_server = next(item for item in listed if item["id"] == server["id"])
        self.assertTrue(memory_server["memory_supported"])

        state_response = self.client.get("/api/memory/state", params={"server_id": server["id"]})
        self.assertEqual(state_response.status_code, 200)
        state = state_response.json()["state"]
        self.assertEqual(state["activeMemoryFile"], "Save File 1.sqlite")
        self.assertEqual(len(state["files"]), 3)

        saved = self.client.post("/api/memory/memories", json={
            "server_id": server["id"],
            "fileName": "Save File 1.sqlite",
            "category": "project",
            "scope": "MCP rebuild",
            "title": "Shared store",
            "content": "The app and Memory MCP use the same SQLite profile database.",
            "source": "manual",
        })
        self.assertEqual(saved.status_code, 200)
        entries = self.client.get("/api/memory/memories", params={
            "server_id": server["id"], "fileName": "Save File 1.sqlite",
        })
        self.assertEqual(entries.status_code, 200)
        self.assertEqual(entries.json()["memories"][0]["title"], "Shared store")

    def test_importing_memory_mcp_copies_legacy_sqlite_profiles_and_active_selection(self):
        legacy_project = Path(self.temp_dir.name) / "legacy-unified-mcp"
        legacy_project.mkdir()
        (legacy_project / "package.json").write_text(
            json.dumps({"name": "unified-local-ai-mcp"}), encoding="utf-8"
        )
        (legacy_project / "server.mjs").write_text("process.stdin.resume()", encoding="utf-8")
        (legacy_project / "memory-store.mjs").write_text("export const legacy = true;", encoding="utf-8")
        legacy_data = Path(self.temp_dir.name) / "legacy-data"
        legacy_home = legacy_data / "memory"
        legacy_files = legacy_home / "MemoryFiles"
        legacy_files.mkdir(parents=True)
        connection = sqlite3.connect(legacy_files / "Projects.sqlite")
        connection.executescript("""
            CREATE TABLE memories (
                id INTEGER PRIMARY KEY,
                category TEXT NOT NULL,
                scope TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL COLLATE NOCASE,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'manual',
                UNIQUE(category, scope, title)
            );
            INSERT INTO memories(category, scope, title, content, created_at, updated_at, source)
            VALUES ('project', 'migration', 'Existing user data', 'Import the existing saved entry.', '2026-01-01', '2026-01-02', 'manual');
        """)
        connection.close()
        (legacy_home / "memory-settings.json").write_text(
            json.dumps({"schemaVersion": 3, "activeMemoryFile": "Projects.sqlite"}),
            encoding="utf-8",
        )

        workspace_module.mcp_config_service.create_server({
            "name": "Legacy Unified MCP",
            "transport": "stdio",
            "command": "node",
            "args": ["server.mjs"],
            "cwd": str(legacy_project),
            "env": {"UNIFIED_MCP_DATA_DIR": str(legacy_data)},
        })

        new_project = Path(self.temp_dir.name) / "new-memory-mcp"
        new_project.mkdir()
        (new_project / "package.json").write_text(json.dumps({
            "name": "ai-workspace-memory-mcp",
            "main": "server.mjs",
            "aiWorkspace": {"integration": "memory"},
        }), encoding="utf-8")
        (new_project / "server.mjs").write_text("process.stdin.resume()", encoding="utf-8")

        with patch("mcp_directory.shutil.which", return_value="node"):
            response = self.client.post(
                "/api/mcp/servers/import-directory",
                json={"path": str(new_project)},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["memory_profiles_migrated"])
        self.assertEqual(response.json()["memory_profiles"], ["Projects.sqlite"])
        memory_server_id = response.json()["server"]["id"]

        state = self.client.get("/api/memory/state", params={"server_id": memory_server_id})
        self.assertEqual(state.status_code, 200, state.text)
        self.assertEqual(state.json()["state"]["activeMemoryFile"], "Save File 2.sqlite")
        memories = self.client.get("/api/memory/memories", params={
            "server_id": memory_server_id, "fileName": "Save File 2.sqlite",
        })
        self.assertEqual(memories.status_code, 200, memories.text)
        self.assertEqual(memories.json()["memories"][0]["title"], "Existing user data")
        self.assertTrue((legacy_files / "Projects.sqlite").exists())

    def test_memory_api_refuses_servers_without_memory_integration_role(self):
        created = self.client.post("/api/mcp/servers", json={
            "name": "Generic MCP", "transport": "stdio", "command": "node",
        })
        server_id = created.json()["server"]["id"]
        response = self.client.get("/api/memory/state", params={"server_id": server_id})
        self.assertEqual(response.status_code, 404)

    def test_routes_return_not_found_for_missing_server(self):
        response = self.client.delete("/api/mcp/servers/missing")
        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
