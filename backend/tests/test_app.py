import asyncio
import io
import json
import os
import sqlite3
import stat
import threading
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

PROJECT_ROOT = Path(__file__).resolve().parents[2]
TEMP_DIR = tempfile.TemporaryDirectory(prefix="workspace-tests-", ignore_cleanup_errors=True)
DATABASE_FILE = Path(TEMP_DIR.name) / "workspace.sqlite3"

# Seed the database in the previous release's format to verify automatic migration.
with sqlite3.connect(DATABASE_FILE) as connection:
    connection.execute(
        """
        CREATE TABLE conversations (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE messages (
            id TEXT PRIMARY KEY,
            conversation_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            metrics_json TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
        )
        """
    )
    connection.execute(
        "INSERT INTO conversations VALUES (?, ?, ?, ?)",
        ("old-conversation", "Earlier chat", "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
    )
    connection.execute(
        "INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?)",
        ("old-message", "old-conversation", "user", "Existing saved message", None, "2026-01-01T00:00:00+00:00"),
    )

os.environ["WORKSPACE_DB_PATH"] = str(DATABASE_FILE)
sys.path.insert(0, str(PROJECT_ROOT / "backend"))

# The app's runtime managers load persistent provider selection, installed
# engines, process state, models, MCP settings, and logs during module import.
# Point every platform's app-data resolver at disposable test storage before
# importing app.py. Never let an ordinary test run read or mutate the user's
# real LocalAppData / XDG / home-based Workspace profile.
TEST_APP_DATA_ROOT = Path(TEMP_DIR.name).resolve() / "application-data"
_TEST_APP_DATA_ENVIRONMENT = {
    "LOCALAPPDATA": str(TEST_APP_DATA_ROOT / "windows-local"),
    "XDG_DATA_HOME": str(TEST_APP_DATA_ROOT / "xdg-data"),
    "HOME": str(TEST_APP_DATA_ROOT / "home"),
}
_ORIGINAL_APP_DATA_ENVIRONMENT = {
    key: os.environ.get(key) for key in _TEST_APP_DATA_ENVIRONMENT
}
for _key, _value in _TEST_APP_DATA_ENVIRONMENT.items():
    Path(_value).mkdir(parents=True, exist_ok=True)
    os.environ[_key] = _value

try:
    from fastapi.testclient import TestClient
    import app as workspace_module
    from app import app, finish_resource_tracking, merge_stream_aggregate, start_resource_tracking
    from mcp_discovery import MCPDiscoveryService
    from mcp_services import MCPConfigRepository, MCPConfigService
    from mcp_connections import MCPConnectionStatus
    from mcp_orchestration import MCPToolCatalog, MCPToolTarget
    from runtime_adapters import RuntimeEvent
finally:
    for _key, _original_value in _ORIGINAL_APP_DATA_ENVIRONMENT.items():
        if _original_value is None:
            os.environ.pop(_key, None)
        else:
            os.environ[_key] = _original_value


ORIGINAL_ASYNC_CLIENT = httpx.AsyncClient


class WorkspaceApiTests(unittest.TestCase):
    def test_app_runtime_managers_use_disposable_data_and_preserve_host_environment(self):
        test_root = Path(TEMP_DIR.name).resolve()
        app_data = workspace_module.DEFAULT_DATA_DIR.resolve()
        self.assertTrue(
            app_data.is_relative_to(test_root),
            f"Workspace runtime data escaped its disposable test directory: {app_data}",
        )
        self.assertEqual(
            workspace_module.native_inference_runtime_manager.selected_provider,
            "native_inference",
            "The clean test profile must start with the custom inference provider.",
        )
        for key, original_value in _ORIGINAL_APP_DATA_ENVIRONMENT.items():
            self.assertEqual(
                os.environ.get(key),
                original_value,
                f"The test import did not restore the caller's {key} environment value.",
            )

    def test_custom_provider_stops_a_recovered_llama_process(self):
        with (
            patch.object(workspace_module.native_inference_runtime_manager, "_provider", "native_inference"),
            patch.object(workspace_module.llama_runtime_manager, "status", return_value={"running": True}),
            patch.object(workspace_module.llama_runtime_manager, "stop") as stop,
        ):
            workspace_module._stop_recovered_llama_if_custom_selected()
        stop.assert_called_once_with()

    def test_desktop_shutdown_is_disabled_without_a_host_token(self):
        previous_token = workspace_module.DESKTOP_SHUTDOWN_TOKEN
        workspace_module.DESKTOP_SHUTDOWN_TOKEN = ""
        try:
            response = self.client.post(
                "/api/desktop/shutdown",
                headers={"X-Workspace-Desktop-Token": "anything"},
            )
            self.assertEqual(response.status_code, 404)
        finally:
            workspace_module.DESKTOP_SHUTDOWN_TOKEN = previous_token

    def test_desktop_shutdown_requires_token_and_sets_server_exit(self):
        previous_token = workspace_module.DESKTOP_SHUTDOWN_TOKEN
        previous_server = getattr(app.state, "uvicorn_server", None)
        fake_server = SimpleNamespace(should_exit=False)
        workspace_module.DESKTOP_SHUTDOWN_TOKEN = "test-desktop-token"
        app.state.uvicorn_server = fake_server
        try:
            rejected = self.client.post(
                "/api/desktop/shutdown",
                headers={"X-Workspace-Desktop-Token": "wrong-token"},
            )
            self.assertEqual(rejected.status_code, 403)
            self.assertFalse(fake_server.should_exit)

            accepted = self.client.post(
                "/api/desktop/shutdown",
                headers={"X-Workspace-Desktop-Token": "test-desktop-token"},
            )
            self.assertEqual(accepted.status_code, 200)
            self.assertEqual(accepted.json(), {"status": "shutting_down"})
            self.assertTrue(fake_server.should_exit)
        finally:
            workspace_module.DESKTOP_SHUTDOWN_TOKEN = previous_token
            if previous_server is None:
                if hasattr(app.state, "uvicorn_server"):
                    delattr(app.state, "uvicorn_server")
            else:
                app.state.uvicorn_server = previous_server

    @classmethod
    def setUpClass(cls):
        cls.client_context = TestClient(app, base_url="http://127.0.0.1:8000")
        cls.client = cls.client_context.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client_context.__exit__(None, None, None)
        TEMP_DIR.cleanup()

    def test_empty_assistant_placeholders_are_accepted_but_empty_user_messages_are_rejected(self):
        placeholder = workspace_module.ChatMessage(role="assistant", content="")
        self.assertEqual(placeholder.content, "")
        with self.assertRaises(ValueError):
            workspace_module.ChatMessage(role="user", content="   ")

    def test_chat_request_defaults_to_fast_answer_mode(self):
        request = workspace_module.ChatRequest(
            model="models/qwen35-0.8b",
            messages=[{"role": "user", "content": "hello"}],
        )
        self.assertEqual(request.thinking_mode, "off")
        body = workspace_module.build_chat_request_body(
            request,
            [message.model_dump() for message in request.messages],
            {"chat_options": ["temperature", "thinking_mode"]},
        )
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": False})

    def test_chat_stream_preserves_engine_measured_timing_precision(self):
        snapshot = {
            "connected": True,
            "api_mode": "workspace_runtime_v1",
            "base_url": "http://127.0.0.1:9940",
            "runtime_capabilities": {
                "chat_tool_calling": False,
                "chat_options": [
                    "temperature", "top_p", "top_k", "max_output_tokens", "seed", "repeat_penalty",
                ],
            },
        }
        usage = {
            "prompt_tokens": 11,
            "completion_tokens": 3,
            "total_tokens": 14,
            "timings": {
                "prompt_ms": 25.0,
                "predicted_ms": 40.0,
                "prompt_per_second": 440.0,
                "predicted_per_second": 75.0,
            },
            "timing_precision": "engine_measured",
        }

        class FakeAdapter:
            async def stream_chat(self, _payload, *, fallback_payload=None):
                yield RuntimeEvent("progress", {
                    "stage": "prompt_processing", "progress": 0, "estimated": False,
                })
                yield RuntimeEvent("reasoning_delta", {"content": "Brief internal reasoning."})
                await asyncio.sleep(0.02)
                yield RuntimeEvent("progress", {
                    "stage": "prompt_processing", "progress": 1, "estimated": False,
                })
                yield RuntimeEvent("text_delta", {"content": "Hello there."})
                yield RuntimeEvent("usage", usage)
                yield RuntimeEvent("finished", {
                    "message": "Hello there.",
                    "usage": usage,
                })

        async def fake_snapshot():
            return snapshot

        with (
            patch.object(workspace_module, "get_runtime_snapshot", fake_snapshot),
            patch.object(
                workspace_module,
                "create_snapshot_runtime_adapter",
                return_value=FakeAdapter(),
            ),
        ):
            response = self.client.post(
                "/api/chat/stream",
                json={
                    "model": "models/qwen35-0.8b",
                    "messages": [{"role": "user", "content": "hello"}],
                    "temperature": 0.1,
                    "max_output_tokens": 2048,
                },
            )

        self.assertEqual(response.status_code, 200, response.text)
        events = [
            json.loads(block.split("data:", 1)[1].strip())
            for block in response.text.split("\n\n")
            if "data:" in block
        ]
        metrics = next(event["metrics"] for event in events if event.get("type") == "metrics")
        self.assertEqual(metrics["timing_precision"], "engine_measured")
        self.assertFalse(metrics["prompt_processing_estimated"])
        self.assertGreater(metrics["prompt_tokens_per_second"], 0)
        self.assertEqual(metrics["tokens_per_second"], 75.0)
        self.assertGreater(metrics["time_to_first_visible_token_ms"], metrics["time_to_first_token_ms"])
        self.assertTrue(any(event.get("type") == "delta" for event in events))

    def test_chat_stream_replaces_conflicting_partial_text_with_final_answer(self):
        snapshot = {
            "connected": True,
            "api_mode": "workspace_runtime_v1",
            "base_url": "http://127.0.0.1:9940",
            "runtime_capabilities": {
                "chat_tool_calling": False,
                "chat_options": [
                    "temperature", "top_p", "top_k", "max_output_tokens", "seed", "repeat_penalty",
                ],
            },
        }
        usage = {
            "prompt_tokens": 14,
            "completion_tokens": 4,
            "total_tokens": 18,
            "timing_precision": "engine_measured",
        }

        class FakeAdapter:
            async def stream_chat(self, _payload, *, fallback_payload=None):
                yield RuntimeEvent("text_delta", {
                    "content": "PROMPT TOKENS=14\nGENERATION SPEED=22 tok/s",
                })
                yield RuntimeEvent("usage", usage)
                yield RuntimeEvent("finished", {
                    "message": "The answer is 42.",
                    "usage": usage,
                })

        async def fake_snapshot():
            return snapshot

        with (
            patch.object(workspace_module, "get_runtime_snapshot", fake_snapshot),
            patch.object(
                workspace_module,
                "create_snapshot_runtime_adapter",
                return_value=FakeAdapter(),
            ),
        ):
            response = self.client.post(
                "/api/chat/stream",
                json={
                    "model": "models/qwen35-0.8b",
                    "messages": [{"role": "user", "content": "What is the answer?"}],
                    "temperature": 0.1,
                    "max_output_tokens": 2048,
                },
            )

        self.assertEqual(response.status_code, 200, response.text)
        events = [
            json.loads(block.split("data:", 1)[1].strip())
            for block in response.text.split("\n\n")
            if "data:" in block
        ]
        replacements = [event for event in events if event.get("type") == "replace"]
        self.assertEqual(len(replacements), 1)
        self.assertEqual(replacements[0]["content"], "The answer is 42.")
        first_partial = next(
            index for index, event in enumerate(events)
            if event.get("type") == "delta" and "PROMPT TOKENS" in event.get("content", "")
        )
        replacement_index = events.index(replacements[0])
        self.assertLess(first_partial, replacement_index)
        self.assertEqual(
            events[replacement_index]["content"],
            "The answer is 42.",
        )

    def test_chat_stream_reports_error_when_runtime_finishes_without_visible_answer(self):
        snapshot = {
            "connected": True,
            "api_mode": "workspace_runtime_v1",
            "base_url": "http://127.0.0.1:9940",
            "runtime_capabilities": {
                "chat_tool_calling": False,
                "chat_options": ["temperature", "top_p", "max_output_tokens"],
            },
        }

        class FakeAdapter:
            async def stream_chat(self, _payload, *, fallback_payload=None):
                yield RuntimeEvent("usage", {
                    "prompt_tokens": 14,
                    "completion_tokens": 12,
                    "total_tokens": 26,
                })
                yield RuntimeEvent("finished", {
                    "message": "",
                    "usage": {"prompt_tokens": 14, "completion_tokens": 12},
                })

        async def fake_snapshot():
            return snapshot

        with (
            patch.object(workspace_module, "get_runtime_snapshot", fake_snapshot),
            patch.object(
                workspace_module,
                "create_snapshot_runtime_adapter",
                return_value=FakeAdapter(),
            ),
        ):
            response = self.client.post(
                "/api/chat/stream",
                json={
                    "model": "models/qwen35-0.8b",
                    "messages": [{"role": "user", "content": "Answer the question."}],
                    "temperature": 0.1,
                    "max_output_tokens": 2048,
                },
            )

        self.assertEqual(response.status_code, 200, response.text)
        events = [
            json.loads(block.split("data:", 1)[1].strip())
            for block in response.text.split("\n\n")
            if "data:" in block
        ]
        errors = [event for event in events if event.get("type") == "error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("no visible answer text", errors[0]["message"].lower())

    def test_model_library_routes_separate_hide_restore_and_permanent_delete(self):
        hidden_model = {"id": "nested/model-Q4.gguf", "name": "Model Q4", "is_hidden": True}
        with (
            patch.object(workspace_module.llama_runtime_manager, "list_hidden_models", return_value=[hidden_model]),
            patch.object(workspace_module.llama_runtime_manager, "hide_model") as hide,
            patch.object(workspace_module.llama_runtime_manager, "restore_model") as restore,
            patch.object(workspace_module.llama_runtime_manager, "delete_model_file") as delete_file,
            patch.object(workspace_module.llama_runtime_manager, "status", return_value={"running": False}),
        ):
            listed = self.client.get("/api/models/hidden")
            self.assertEqual(listed.status_code, 200)
            self.assertEqual(listed.json()["models"], [hidden_model])

            hidden = self.client.post("/api/models/nested%2Fmodel-Q4.gguf/hide")
            self.assertEqual(hidden.status_code, 200)
            self.assertTrue(hidden.json()["file_kept"])
            hide.assert_called_once_with("nested/model-Q4.gguf")

            restored = self.client.post("/api/models/nested%2Fmodel-Q4.gguf/restore")
            self.assertEqual(restored.status_code, 200)
            restore.assert_called_once_with("nested/model-Q4.gguf")

            deleted = self.client.delete("/api/models/nested%2Fmodel-Q4.gguf")
            self.assertEqual(deleted.status_code, 200)
            delete_file.assert_called_once_with("nested/model-Q4.gguf")

    def test_workspace_api_rejects_non_loopback_hosts_and_origins(self):
        allowed = self.client.get("/api/health")
        self.assertEqual(allowed.status_code, 200)

        remote_host = self.client.get(
            "/api/health",
            headers={"Host": "attacker.example:8000"},
        )
        self.assertEqual(remote_host.status_code, 403)

        remote_origin = self.client.get(
            "/api/health",
            headers={
                "Host": "127.0.0.1:8000",
                "Origin": "http://attacker.example:5173",
            },
        )
        self.assertEqual(remote_origin.status_code, 403)

        wrong_origin_port = self.client.get(
            "/api/health",
            headers={
                "Host": "127.0.0.1:8000",
                "Origin": "http://localhost:9999",
            },
        )
        self.assertEqual(wrong_origin_port.status_code, 403)

        frontend_origin = self.client.get(
            "/api/health",
            headers={
                "Host": "127.0.0.1:8000",
                "Origin": "http://127.0.0.1:5173",
            },
        )
        self.assertEqual(frontend_origin.status_code, 200)

        tauri_windows_origin = self.client.get(
            "/api/health",
            headers={
                "Host": "127.0.0.1:8000",
                "Origin": "http://tauri.localhost",
            },
        )
        self.assertEqual(tauri_windows_origin.status_code, 200)

        tauri_unix_origin = self.client.get(
            "/api/health",
            headers={
                "Host": "127.0.0.1:8000",
                "Origin": "tauri://localhost",
            },
        )
        self.assertEqual(tauri_unix_origin.status_code, 200)

        tauri_preflight = self.client.options(
            "/api/health",
            headers={
                "Host": "127.0.0.1:8000",
                "Origin": "http://tauri.localhost",
                "Access-Control-Request-Method": "GET",
            },
        )
        self.assertEqual(tauri_preflight.status_code, 200)
        self.assertEqual(
            tauri_preflight.headers.get("access-control-allow-origin"),
            "http://tauri.localhost",
        )

    def test_local_workspace_request_validator_rejects_bad_hosts_and_origins(self):
        validate = workspace_module.is_allowed_local_request
        self.assertTrue(validate("127.0.0.1:8000"))
        self.assertTrue(validate("localhost:8000", "http://127.0.0.1:5173"))
        self.assertTrue(validate("[::1]:8000", "http://localhost:8000"))
        self.assertTrue(validate("127.0.0.1:8000", "http://tauri.localhost"))
        self.assertTrue(validate("127.0.0.1:8000", "tauri://localhost"))
        self.assertFalse(validate("127.0.0.1:8000", "http://tauri.localhost:8000"))
        self.assertFalse(validate("attacker.example:8000"))
        self.assertFalse(validate("127.0.0.1:9999"))
        self.assertFalse(validate("127.0.0.1:8000", "https://localhost:5173"))
        self.assertFalse(validate("127.0.0.1:8000", "http://attacker.example:5173"))
        self.assertFalse(validate("127.0.0.1:8000", "http://localhost:9999"))

    @unittest.skipIf(os.name == "nt", "Windows uses inherited account ACLs.")
    def test_workspace_database_files_use_private_posix_permissions(self):
        with tempfile.TemporaryDirectory(prefix="workspace-private-db-permissions-") as folder:
            data_dir = Path(folder) / "data"
            data_dir.mkdir()
            data_dir.chmod(0o755)
            database_path = data_dir / "workspace.sqlite3"
            with (
                patch.object(workspace_module, "DATABASE_PATH", database_path),
                patch.object(workspace_module, "DEFAULT_DATA_DIR", data_dir),
            ):
                with workspace_module.db_connection() as connection:
                    connection.execute("CREATE TABLE IF NOT EXISTS permission_test (id INTEGER)")
                self.assertEqual(stat.S_IMODE(data_dir.stat().st_mode) & 0o077, 0)
                self.assertEqual(stat.S_IMODE(database_path.stat().st_mode) & 0o077, 0)
                for suffix in ("-wal", "-shm", "-journal"):
                    sidecar = Path(f"{database_path}{suffix}")
                    if sidecar.exists():
                        self.assertEqual(stat.S_IMODE(sidecar.stat().st_mode) & 0o077, 0)
    def test_workspace_database_rejects_symlinks_without_touching_target(self):
        with tempfile.TemporaryDirectory(prefix="workspace-database-symlink-") as folder:
            root = Path(folder)
            outside = root / "outside.sqlite3"
            outside.write_bytes(b"external database must remain untouched")
            linked = root / "workspace.sqlite3"
            try:
                linked.symlink_to(outside)
            except OSError as exc:
                if getattr(exc, "winerror", None) in {5, 1314} or getattr(exc, "errno", None) in {1, 13, 95}:
                    self.skipTest("This environment does not permit creating file symlinks.")
                raise

            with patch.object(workspace_module, "DATABASE_PATH", linked):
                with self.assertRaisesRegex(
                    RuntimeError,
                    "Workspace database must be a regular file, not a symbolic link",
                ):
                    with workspace_module.db_connection():
                        pass

            self.assertEqual(outside.read_bytes(), b"external database must remain untouched")

    def test_workspace_database_sidecars_reject_symlinks(self):
        with tempfile.TemporaryDirectory(prefix="workspace-database-sidecar-") as folder:
            root = Path(folder)
            outside = root / "external-sidecar"
            outside.write_bytes(b"external sidecar must remain untouched")
            database_path = root / "workspace.sqlite3"
            linked_sidecars = [Path(f"{database_path}{suffix}") for suffix in ("-wal", "-shm", "-journal")]
            try:
                for sidecar in linked_sidecars:
                    sidecar.symlink_to(outside)
            except OSError as exc:
                for sidecar in linked_sidecars:
                    sidecar.unlink(missing_ok=True)
                if getattr(exc, "winerror", None) in {5, 1314} or getattr(exc, "errno", None) in {1, 13, 95}:
                    self.skipTest("This environment does not permit creating file symlinks.")
                raise

            with patch.object(workspace_module, "DATABASE_PATH", database_path):
                with self.assertRaisesRegex(RuntimeError, "database sidecar"):
                    with workspace_module.db_connection():
                        pass
            self.assertEqual(outside.read_bytes(), b"external sidecar must remain untouched")

    def test_workspace_database_rejects_symlinked_parent_directory(self):
        with tempfile.TemporaryDirectory(prefix="workspace-database-parent-link-") as folder:
            root = Path(folder)
            outside = root / "outside"
            outside.mkdir()
            external_database = outside / "workspace.sqlite3"
            external_database.write_bytes(b"external database must remain untouched")
            linked_directory = root / "database-home"
            try:
                linked_directory.symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                if getattr(exc, "winerror", None) in {5, 1314} or getattr(exc, "errno", None) in {1, 13, 95}:
                    self.skipTest("This environment does not permit creating directory symlinks.")
                raise
            with patch.object(
                workspace_module,
                "DATABASE_PATH",
                linked_directory / "workspace.sqlite3",
            ):
                with self.assertRaisesRegex(RuntimeError, "database directory must be a real directory"):
                    with workspace_module.db_connection():
                        pass
            self.assertEqual(external_database.read_bytes(), b"external database must remain untouched")
    def test_existing_conversations_survive_schema_migration(self):
        response = self.client.get("/api/conversations/old-conversation")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["messages"][0]["content"], "Existing saved message")
        self.assertEqual(payload["messages"][0]["reasoning"], "")

    def test_conversation_messages_and_reasoning_are_persisted(self):
        created = self.client.post("/api/conversations", json={"title": "Persistence test"})
        self.assertEqual(created.status_code, 201)
        conversation_id = created.json()["id"]

        saved = self.client.post(
            f"/api/conversations/{conversation_id}/messages",
            json={
                "role": "assistant",
                "content": "Visible answer",
                "reasoning": "Separate reasoning text",
                "metrics": {"total_output_tokens": 22},
            },
        )
        self.assertEqual(saved.status_code, 201)

        loaded = self.client.get(f"/api/conversations/{conversation_id}")
        self.assertEqual(loaded.status_code, 200)
        message = loaded.json()["messages"][0]
        self.assertEqual(message["content"], "Visible answer")
        self.assertEqual(message["reasoning"], "Separate reasoning text")
        self.assertEqual(message["metrics"]["total_output_tokens"], 22)

    def test_conversations_can_be_searched_by_title_or_message_content(self):
        first = self.client.post("/api/conversations", json={"title": "Research notes"})
        second = self.client.post("/api/conversations", json={"title": "Game ideas"})
        first_id = first.json()["id"]
        second_id = second.json()["id"]
        self.client.post(
            f"/api/conversations/{second_id}/messages",
            json={"role": "user", "content": "Find the cobalt dragon."},
        )

        by_title = self.client.get("/api/conversations", params={"q": "RESEARCH"})
        self.assertEqual([item["id"] for item in by_title.json()["conversations"]], [first_id])
        by_message = self.client.get("/api/conversations", params={"q": "cobalt dragon"})
        self.assertEqual([item["id"] for item in by_message.json()["conversations"]], [second_id])
        all_items = self.client.get("/api/conversations", params={"q": "  "})
        self.assertGreaterEqual(len(all_items.json()["conversations"]), 2)

    def test_conversation_can_be_renamed_and_blank_titles_are_rejected(self):
        created = self.client.post("/api/conversations", json={"title": "Before rename"})
        conversation_id = created.json()["id"]

        renamed = self.client.patch(
            f"/api/conversations/{conversation_id}",
            json={"title": "  Better title  "},
        )
        self.assertEqual(renamed.status_code, 200)
        self.assertEqual(renamed.json()["title"], "Better title")

        blank = self.client.patch(
            f"/api/conversations/{conversation_id}",
            json={"title": "   "},
        )
        self.assertEqual(blank.status_code, 422)

        missing = self.client.patch(
            "/api/conversations/not-a-real-id",
            json={"title": "Missing"},
        )
        self.assertEqual(missing.status_code, 404)

    def test_deleting_conversation_removes_its_messages(self):
        created = self.client.post("/api/conversations", json={"title": "Delete me"})
        conversation_id = created.json()["id"]
        self.client.post(
            f"/api/conversations/{conversation_id}/messages",
            json={"role": "user", "content": "This message should cascade."},
        )

        deleted = self.client.delete(f"/api/conversations/{conversation_id}")
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.json()["success"], True)
        self.assertEqual(
            self.client.get(f"/api/conversations/{conversation_id}").status_code,
            404,
        )

        repeated = self.client.delete(f"/api/conversations/{conversation_id}")
        self.assertEqual(repeated.status_code, 404)

    def test_builtin_test_suite_is_seeded(self):
        response = self.client.get("/api/lab/tests")
        self.assertEqual(response.status_code, 200)
        tests = response.json()["tests"]
        self.assertGreaterEqual(len(tests), 5)
        self.assertTrue(any(test["id"] == "builtin-reasoning" for test in tests))

    def test_custom_test_can_be_saved_and_deleted(self):
        created = self.client.post(
            "/api/lab/tests",
            json={
                "name": "My custom test",
                "category": "Custom",
                "prompt": "Return the word passed.",
                "system_prompt": "",
            },
        )
        self.assertEqual(created.status_code, 201)
        test_id = created.json()["id"]

        listed = self.client.get("/api/lab/tests").json()["tests"]
        self.assertTrue(any(test["id"] == test_id for test in listed))

        deleted = self.client.delete(f"/api/lab/tests/{test_id}")
        self.assertEqual(deleted.status_code, 200)

    def test_custom_test_can_be_edited_but_builtin_tests_are_read_only(self):
        created = self.client.post(
            "/api/lab/tests",
            json={
                "name": "Original prompt",
                "category": "Custom",
                "prompt": "Original prompt text",
                "system_prompt": "Original system",
            },
        )
        self.assertEqual(created.status_code, 201)
        test_id = created.json()["id"]

        updated = self.client.patch(
            f"/api/lab/tests/{test_id}",
            json={
                "name": "  Revised prompt  ",
                "category": "Coding",
                "prompt": "Revised prompt text",
                "system_prompt": "Revised system",
            },
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["name"], "Revised prompt")
        self.assertEqual(updated.json()["category"], "Coding")
        self.assertEqual(updated.json()["prompt"], "Revised prompt text")
        self.assertEqual(updated.json()["system_prompt"], "Revised system")

        builtin = self.client.patch(
            "/api/lab/tests/builtin-quick-response",
            json={
                "name": "Changed built in",
                "category": "Custom",
                "prompt": "Changed",
                "system_prompt": "",
            },
        )
        self.assertEqual(builtin.status_code, 400)

        missing = self.client.patch(
            "/api/lab/tests/not-a-real-id",
            json={
                "name": "Missing",
                "category": "Custom",
                "prompt": "Prompt",
                "system_prompt": "",
            },
        )
        self.assertEqual(missing.status_code, 404)

    def test_custom_test_rejects_whitespace_only_names_and_prompts(self):
        empty_name = self.client.post(
            "/api/lab/tests",
            json={"name": "   ", "category": "Custom", "prompt": "Valid prompt", "system_prompt": ""},
        )
        self.assertEqual(empty_name.status_code, 422)

        empty_prompt = self.client.post(
            "/api/lab/tests",
            json={"name": "Valid name", "category": "Custom", "prompt": "   ", "system_prompt": ""},
        )
        self.assertEqual(empty_prompt.status_code, 422)

        created = self.client.post(
            "/api/lab/tests",
            json={"name": "Editable", "category": "Custom", "prompt": "A valid prompt", "system_prompt": ""},
        )
        self.assertEqual(created.status_code, 201)
        test_id = created.json()["id"]

        updated = self.client.patch(
            f"/api/lab/tests/{test_id}",
            json={"name": "Editable", "category": "Custom", "prompt": "   ", "system_prompt": ""},
        )
        self.assertEqual(updated.status_code, 422)

    def test_builtin_tests_cannot_be_deleted(self):
        response = self.client.delete("/api/lab/tests/builtin-quick-response")
        self.assertEqual(response.status_code, 400)

    def test_cancelled_model_lab_stream_saves_partial_run(self):
        class FakeStreamResponse:
            is_error = False

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

            async def aiter_lines(self):
                event = {"choices": [{"index": 0, "delta": {"content": "partial answer before stop"}}]}
                yield "data: " + json.dumps(event)

        class FakeAsyncClient:
            def __init__(self, *_args, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

            def stream(self, *_args, **_kwargs):
                return FakeStreamResponse()

        async def fake_snapshot():
            return {
                "connected": True,
                "api_mode": "openai_compatible",
                "base_url": "http://127.0.0.1:9931",
                "models": [{
                    "id": "test/model",
                    "name": "Cancellation test model",
                    "type": "llm",
                    "is_loaded": True,
                    "loaded_instances": [],
                    "reasoning": {},
                }],
            }

        async def consume_until_disconnect():
            response = await workspace_module.run_lab_test(
                workspace_module.LabRunRequest(
                    model="test/model",
                    prompt="Cancellation persistence test prompt",
                )
            )
            iterator = response.body_iterator
            first_event = await iterator.__anext__()
            await iterator.aclose()
            return first_event

        with (
            patch.object(workspace_module, "get_runtime_snapshot", new=fake_snapshot),
            patch.object(workspace_module.httpx, "AsyncClient", FakeAsyncClient),
        ):
            first_event = asyncio.run(consume_until_disconnect())

        self.assertIn("partial answer before stop", str(first_event))
        runs = self.client.get("/api/lab/runs").json()["runs"]
        saved = next(
            run for run in runs
            if run["prompt"] == "Cancellation persistence test prompt"
        )
        self.assertEqual(saved["status"], "cancelled")
        self.assertEqual(saved["response_text"], "partial answer before stop")
        self.assertIn("total_duration_ms", saved["metrics"])

    def test_native_final_aggregate_fills_a_missing_stream_suffix(self):
        merged, missing = merge_stream_aggregate("partial", "partial response")
        self.assertEqual(merged, "partial response")
        self.assertEqual(missing, " response")

    def test_native_final_aggregate_does_not_duplicate_complete_streams(self):
        merged, missing = merge_stream_aggregate("complete response", "complete response")
        self.assertEqual(merged, "complete response")
        self.assertEqual(missing, "")

    def test_native_final_aggregate_fills_an_empty_stream(self):
        merged, missing = merge_stream_aggregate("", "complete response")
        self.assertEqual(merged, "complete response")
        self.assertEqual(missing, "complete response")

    def test_workspace_runtime_status_reports_managed_llama_cpp_and_local_models(self):
        runtime = {
            "provider": "llama.cpp",
            "runtime_version": "b13382",
            "installed": True,
            "running": True,
            "ready": True,
            "managed_by_workspace": True,
            "can_start": False,
            "can_stop": True,
            "active_model": "qwen-test.gguf",
            "base_url": "http://127.0.0.1:43210",
            "pid": 1234,
            "load_config": {"context_length": 4096, "threads": 4, "backend": "cpu"},
            "message": None,
        }
        models = [{
            "id": "qwen-test.gguf",
            "key": "qwen-test.gguf",
            "name": "qwen-test",
            "type": "llm",
            "is_loaded": True,
            "loaded_instances": [{"id": "qwen-test.gguf", "config": runtime["load_config"]}],
            "size_bytes": 1024,
        }]
        with (
            patch.object(workspace_module.native_inference_runtime_manager, "_provider", "llama_cpp"),
            patch.object(workspace_module.llama_runtime_manager, "status", return_value=runtime),
            patch.object(workspace_module.llama_runtime_manager, "list_models", return_value=models),
        ):
            response = self.client.get("/api/status")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["connected"])
        self.assertEqual(payload["api_mode"], "openai_compatible")
        self.assertTrue(payload["supports_model_management"])
        self.assertEqual(payload["runtime"]["provider"], "llama.cpp")
        self.assertEqual(payload["models"][0]["id"], "qwen-test.gguf")
        self.assertTrue(payload["models"][0]["is_loaded"])
        self.assertEqual(payload["base_url"], "http://127.0.0.1:43210")

    def test_runtime_install_endpoint_uses_workspace_runtime_manager(self):
        status = {
            "provider": "llama.cpp",
            "runtime_version": "b13382",
            "installed": True,
            "running": False,
            "ready": False,
            "managed_by_workspace": False,
            "can_start": True,
            "can_stop": False,
            "active_model": None,
            "base_url": None,
            "pid": None,
            "load_config": {},
            "message": None,
        }
        with patch.object(
            workspace_module.llama_runtime_manager,
            "install_runtime",
            return_value=status,
        ) as install:
            response = self.client.post("/api/runtime/install")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["installed"])
        install.assert_called_once_with()

    def test_model_download_endpoint_adds_a_huggingface_model(self):
        model = {
            "id": "qwen-test.gguf",
            "key": "qwen-test.gguf",
            "name": "qwen-test",
            "type": "llm",
            "size_bytes": 128,
            "is_loaded": False,
            "loaded_instances": [],
        }
        url = "https://huggingface.co/example/model/resolve/main/qwen-test.gguf"
        with patch.object(
            workspace_module.llama_runtime_manager,
            "download_model",
            return_value=model,
        ) as downloader:
            response = self.client.post("/api/models/download", json={"url": url})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["model"]["id"], "qwen-test.gguf")
        downloader.assert_called_once_with(url)

    def test_mcp_directory_import_builds_a_server_from_selected_folder(self):
        with tempfile.TemporaryDirectory(prefix="workspace-mcp-selected-folder-") as selected_folder:
            definition = {
                "id": "local-server",
                "name": "Sample MCP",
                "transport": "stdio",
                "enabled": True,
                "command": "python",
                "args": ["server.py"],
                "cwd": selected_folder,
            }
            with (
                patch("app.discover_mcp_server_directory", return_value=definition) as discover,
                patch.object(
                    workspace_module.mcp_config_service,
                    "create_server",
                    return_value=definition,
                ) as create,
            ):
                response = self.client.post(
                    "/api/mcp/servers/import-directory",
                    json={"path": selected_folder},
                )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["server"]["name"], "Sample MCP")
            discover.assert_called_once_with(selected_folder)
            create.assert_called_once_with(definition)

    def test_model_rename_endpoint_updates_display_name_without_changing_model_id(self):
        renamed = {
            "id": "nested/model.gguf",
            "name": "Friendly model",
            "path": "nested/model.gguf",
            "is_renamed": True,
        }
        with patch.object(
            workspace_module.llama_runtime_manager,
            "rename_model",
            return_value=renamed,
        ) as rename:
            response = self.client.post(
                "/api/models/rename",
                json={"model": "nested/model.gguf", "name": "Friendly model"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["model"], renamed)
        rename.assert_called_once_with("nested/model.gguf", "Friendly model")

    def test_model_import_endpoint_adds_gguf_to_workspace_library(self):
        model = {
            "id": "qwen-test.gguf",
            "key": "qwen-test.gguf",
            "name": "qwen-test",
            "type": "llm",
            "size_bytes": 128,
            "is_loaded": False,
            "loaded_instances": [],
        }
        with patch.object(
            workspace_module.llama_runtime_manager,
            "import_model",
            return_value=model,
        ) as importer:
            response = self.client.post(
                "/api/models/import",
                files={"file": ("qwen-test.gguf", b"GGUF" + b"0" * 124, "application/octet-stream")},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["model"]["id"], "qwen-test.gguf")
        importer.assert_called_once()
        self.assertEqual(importer.call_args.args[1], "qwen-test.gguf")

    def test_chat_attachment_endpoint_extracts_utf8_text(self):
        response = self.client.post(
            "/api/chat/attachments/extract",
            files={"file": ("notes.md", b"# Notes" + bytes([10]) + b"Useful project context.", "text/markdown")},
        )
        self.assertEqual(response.status_code, 200)
        attachment = response.json()["attachment"]
        self.assertEqual(attachment["name"], "notes.md")
        self.assertEqual(attachment["text"], "# Notes" + chr(10) + "Useful project context.")
        self.assertEqual(attachment["extracted_characters"], len(attachment["text"]))

    def test_chat_attachment_endpoint_extracts_word_document_text(self):
        document = io.BytesIO()
        word_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:body><w:p><w:r><w:t>Workspace document text</w:t></w:r></w:p>'
            '<w:p><w:r><w:t>Second paragraph</w:t></w:r></w:p></w:body></w:document>'
        )
        with zipfile.ZipFile(document, "w") as archive:
            archive.writestr("word/document.xml", word_xml)
        response = self.client.post(
            "/api/chat/attachments/extract",
            files={"file": ("project.docx", document.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["attachment"]["text"],
            "Workspace document text" + chr(10) + "Second paragraph",
        )

    def test_chat_attachment_endpoint_rejects_unsupported_image_files(self):
        response = self.client.post(
            "/api/chat/attachments/extract",
            files={"file": ("screenshot.png", b"not-an-image", "image/png")},
        )
        self.assertEqual(response.status_code, 415)

    def test_model_load_starts_workspace_managed_llama_server(self):
        runtime = {
            "provider": "llama.cpp", "runtime_version": "b13382",
            "installed": True, "running": False, "ready": False,
            "managed_by_workspace": False, "can_start": True,
            "can_stop": False, "active_model": None, "base_url": None,
            "pid": None, "load_config": {}, "message": None,
        }
        loaded = {
            "model_id": "qwen-test.gguf",
            "load_time_seconds": 3.2,
            "load_config": {"context_length": 4096, "threads": 4, "backend": "cpu"},
            "already_loaded": False,
        }
        with (
            patch.object(workspace_module.native_inference_runtime_manager, "_provider", "llama_cpp"),
            patch.object(workspace_module.llama_runtime_manager, "status", return_value=runtime),
            patch.object(workspace_module.llama_runtime_manager, "start_model", return_value=loaded) as start,
        ):
            response = self.client.post("/api/models/load", json={
                "model": "qwen-test.gguf",
                "context_length": 4096,
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["result"]["model_id"], "qwen-test.gguf")
        start.assert_called_once()
        self.assertEqual(start.call_args.args[0], "qwen-test.gguf")
        self.assertEqual(start.call_args.kwargs["context_length"], 4096)

    def test_custom_runtime_load_cancel_route_uses_lifecycle_coordinator(self):
        with (
            patch.object(workspace_module.native_inference_runtime_manager, "_provider", "native_inference"),
            patch.object(
                workspace_module.runtime_lifecycle_coordinator,
                "cancel",
                return_value={"cancelling": True, "message": "Stopping custom model load."},
            ) as cancel,
        ):
            response = self.client.post("/api/models/load/cancel")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["cancelling"])
        cancel.assert_called_once_with("native_inference")

    def test_load_progress_route_dispatches_to_both_runtime_providers(self):
        with (
            patch.object(workspace_module.native_inference_runtime_manager, "_provider", "native_inference"),
            patch.object(
                workspace_module.native_inference_runtime_manager,
                "load_progress",
                return_value={"active": True, "stage": "downloading", "message": "Downloading weights"},
            ) as native_progress,
        ):
            native_response = self.client.get("/api/runtime/load-progress")
        self.assertEqual(native_response.status_code, 200, native_response.text)
        self.assertEqual(native_response.json()["stage"], "downloading")
        native_progress.assert_called_once_with()

        with (
            patch.object(workspace_module.native_inference_runtime_manager, "_provider", "llama_cpp"),
            patch.object(
                workspace_module.llama_runtime_manager,
                "load_progress",
                return_value={"active": True, "stage": "starting_engine", "message": "Loading GGUF"},
            ) as llama_progress,
        ):
            llama_response = self.client.get("/api/runtime/load-progress")
        self.assertEqual(llama_response.status_code, 200, llama_response.text)
        self.assertEqual(llama_response.json()["stage"], "starting_engine")
        llama_progress.assert_called_once_with()

    def test_model_unload_stops_only_the_active_workspace_managed_model(self):
        runtime = {
            "provider": "llama.cpp", "runtime_version": "b13382",
            "installed": True, "running": True, "ready": True,
            "managed_by_workspace": True, "can_start": False,
            "can_stop": True, "active_model": "qwen-test.gguf",
            "base_url": "http://127.0.0.1:43210", "pid": 1234,
            "load_config": {"context_length": 4096}, "message": None,
        }
        stopped = {**runtime, "running": False, "ready": False, "managed_by_workspace": False}
        with (
            patch.object(workspace_module.native_inference_runtime_manager, "_provider", "llama_cpp"),
            patch.object(workspace_module.llama_runtime_manager, "status", return_value=runtime),
            patch.object(workspace_module.llama_runtime_manager, "stop", return_value=stopped) as stop,
        ):
            response = self.client.post("/api/models/unload", json={"instance_id": "qwen-test.gguf"})
        self.assertEqual(response.status_code, 200)
        stop.assert_called_once_with()

    def test_model_unload_rejects_non_active_model(self):
        runtime = {
            "provider": "llama.cpp", "runtime_version": "b13382",
            "installed": True, "running": True, "ready": True,
            "managed_by_workspace": True, "can_start": False,
            "can_stop": True, "active_model": "qwen-test.gguf",
            "base_url": "http://127.0.0.1:43210", "pid": 1234,
            "load_config": {}, "message": None,
        }
        with (
            patch.object(workspace_module.native_inference_runtime_manager, "_provider", "llama_cpp"),
            patch.object(workspace_module.llama_runtime_manager, "status", return_value=runtime),
        ):
            response = self.client.post("/api/models/unload", json={"instance_id": "other.gguf"})
        self.assertEqual(response.status_code, 409)

    def test_model_lab_supports_llama_cpp_sampling_parameters(self):
        request = workspace_module.LabRunRequest(
            model="qwen-test.gguf",
            prompt="Test capability checks",
            top_k=40,
            min_p=0.1,
            repeat_penalty=1.2,
            reasoning="high",
            context_length=8192,
        )
        capabilities = {
            "chat_options": [
                "temperature", "top_p", "top_k", "min_p",
                "repeat_penalty", "max_output_tokens", "system_prompt",
            ],
        }
        unsupported = workspace_module.unsupported_lab_settings(request, capabilities)
        self.assertEqual(unsupported, ["reasoning", "context_length"])

    def test_system_resource_metrics_are_returned(self):
        metrics = finish_resource_tracking(start_resource_tracking())
        self.assertIn("system_ram_before_gb", metrics)
        self.assertIn("system_ram_peak_gb", metrics)
        self.assertIn("system_cpu_average_percent", metrics)
        self.assertGreaterEqual(metrics["system_ram_peak_percent"], 0)




class MCPDiscoveryApiTests(unittest.TestCase):
    class MemoryCredentialStore:
        def __init__(self):
            self.values = {}

        def set_secret(self, reference, value):
            self.values[reference] = value

        def get_secret(self, reference):
            return self.values.get(reference)

        def delete_secret(self, reference):
            self.values.pop(reference, None)

    class FakeProbe:
        def __init__(self, result):
            self.result = result
            self.calls = []

        def discover_tools(self, server_id):
            self.calls.append(server_id)
            return self.result

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="workspace-mcp-discovery-api-")
        self.addCleanup(self.temp_dir.cleanup)
        self.config_service = MCPConfigService(
            MCPConfigRepository(Path(self.temp_dir.name) / "servers.json"),
            self.MemoryCredentialStore(),
        )
        self.client_context = TestClient(app, base_url="http://127.0.0.1:8000")
        self.client = self.client_context.__enter__()
        self.addCleanup(self.client_context.__exit__, None, None, None)

    def _install_service(self, server, tools):
        discovery = SimpleNamespace(
            server_id=server["id"],
            protocol_version="2025-11-25",
            protocol_era="legacy" if server["transport"] == "http" else None,
            tools=tools,
            total_tools=len(tools),
            page_count=1,
        )
        stdio = self.FakeProbe(discovery)
        http = self.FakeProbe(discovery)
        service = MCPDiscoveryService(self.config_service, stdio, http)
        self.addCleanup(patch.stopall)
        patcher = patch.object(workspace_module, "mcp_discovery_service", service)
        patcher.start()
        self.addCleanup(patcher.stop)
        return stdio, http

    def test_test_route_dispatches_stdio_and_returns_redacted_public_metadata(self):
        server = self.config_service.create_server({
            "name": "Local Files",
            "transport": "stdio",
            "command": "node",
            "args": ["server.mjs"],
            "env": {"API_TOKEN": "Bearer api-test-secret"},
        })
        stdio, http = self._install_service(server, [{
            "name": "read_file",
            "description": "Uses Bearer api-test-secret",
            "inputSchema": {"type": "object", "properties": {
                "token": {"type": "string", "description": "api-test-secret"},
            }},
            "internal_debug": "do-not-return",
        }])

        response = self.client.post(f"/api/mcp/servers/{server['id']}/test")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(stdio.calls, [server["id"]])
        self.assertEqual(http.calls, [])
        result = response.json()
        self.assertEqual(result["server"], {
            "id": server["id"],
            "name": "Local Files",
            "transport": "stdio",
        })
        self.assertEqual(result["visible_tools"], 1)
        self.assertNotIn("command", response.text)
        self.assertNotIn("server.mjs", response.text)
        self.assertNotIn("api-test-secret", response.text)
        self.assertNotIn("internal_debug", response.text)
        self.assertIn("[REDACTED]", response.text)

    def test_test_route_dispatches_http_and_includes_protocol_era(self):
        server = self.config_service.create_server({
            "name": "Remote Search",
            "transport": "http",
            "url": "https://mcp.example.test/mcp",
        })
        _, http = self._install_service(server, [{"name": "search"}])

        response = self.client.post(f"/api/mcp/servers/{server['id']}/test")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(http.calls, [server["id"]])
        self.assertEqual(response.json()["protocol_era"], "legacy")
        self.assertNotIn("mcp.example.test", response.text)

    def test_test_route_rejects_missing_and_disabled_servers(self):
        server = self.config_service.create_server({
            "name": "Disabled MCP",
            "transport": "stdio",
            "command": "node",
        })
        self.config_service.update_server(server["id"], {"enabled": False})
        _, _ = self._install_service(server, [])

        missing = self.client.post("/api/mcp/servers/missing/test")
        disabled = self.client.post(f"/api/mcp/servers/{server['id']}/test")

        self.assertEqual(missing.status_code, 404)
        self.assertEqual(disabled.status_code, 409)


class MCPConnectionApiTests(unittest.TestCase):
    class FakeRegistry:
        def __init__(self, config_service):
            self.config_service = config_service
            self.disconnected = []
            self.connected = []
            self.active = set()
            self.cached_discovery = None
            self.tool_calls = []

        def call_tool(self, server_id, tool_name, arguments):
            call = {"server_id": server_id, "tool": tool_name, "arguments": arguments}
            self.tool_calls.append(call)
            return {"server_id": server_id, "tool": tool_name, "result": {"content": []}}

        def connect(self, server_id):
            self.connected.append(server_id)
            self.active.add(server_id)
            return MCPConnectionStatus(
                server_id=server_id,
                connected=True,
                transport="stdio",
                protocol_version="2025-11-25",
                protocol_era="legacy",
                tool_count=2,
                connected_at="2026-12-15T12:00:00+00:00",
            )

        def disconnect(self, server_id):
            self.disconnected.append(server_id)
            self.active.discard(server_id)
            return MCPConnectionStatus(
                server_id=server_id,
                connected=False,
                transport="stdio",
            )

        def status(self, server_id):
            return MCPConnectionStatus(
                server_id=server_id,
                connected=server_id in self.active,
                transport="stdio",
            )

        def list_status(self):
            return [
                self.connect_status(server)
                for server in self.config_service.list_servers()
            ]

        @staticmethod
        def connect_status(server):
            return MCPConnectionStatus(
                server_id=server["id"],
                connected=False,
                transport=server["transport"],
                reason="server_disabled" if not server["enabled"] else None,
            ).as_dict()

        def discovery_result(self, server_id):
            return self.cached_discovery

        def disconnect_all(self):
            return {}

    class MemoryCredentialStore:
        def __init__(self):
            self.values = {}

        def set_secret(self, reference, value):
            self.values[reference] = value

        def get_secret(self, reference):
            return self.values.get(reference)

        def delete_secret(self, reference):
            self.values.pop(reference, None)

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="workspace-mcp-connection-api-")
        self.addCleanup(self.temp_dir.cleanup)
        self.config_service = MCPConfigService(
            MCPConfigRepository(Path(self.temp_dir.name) / "servers.json"),
            self.MemoryCredentialStore(),
        )
        self.registry = self.FakeRegistry(self.config_service)
        self.config_patcher = patch.object(workspace_module, "mcp_config_service", self.config_service)
        self.registry_patcher = patch.object(workspace_module, "mcp_connection_registry", self.registry)
        self.config_patcher.start()
        self.registry_patcher.start()
        self.client_context = TestClient(app, base_url="http://127.0.0.1:8000")
        self.client = self.client_context.__enter__()

    def tearDown(self):
        self.client_context.__exit__(None, None, None)
        self.registry_patcher.stop()
        self.config_patcher.stop()

    def _create_server(self):
        return self.config_service.create_server({
            "name": "API stdio fixture",
            "transport": "stdio",
            "command": "python",
            "args": ["server.py"],
        })

    def test_connection_status_and_lifecycle_endpoints(self):
        server = self._create_server()

        connected = self.client.post(f"/api/mcp/servers/{server['id']}/connect")
        listed = self.client.get("/api/mcp/connections")
        disconnected = self.client.delete(f"/api/mcp/connections/{server['id']}")

        self.assertEqual(connected.status_code, 200)
        self.assertTrue(connected.json()["connection"]["connected"])
        self.assertEqual(connected.json()["connection"]["tool_count"], 2)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(len(listed.json()["connections"]), 1)
        self.assertEqual(disconnected.status_code, 200)
        self.assertFalse(disconnected.json()["connection"]["connected"])
        self.assertEqual(self.registry.connected, [server["id"]])
        self.assertEqual(self.registry.disconnected, [server["id"]])

    def test_tool_permission_route_persists_approval_and_reconnects_active_session(self):
        server = self._create_server()
        self.registry.connect(server["id"])
        discovery = SimpleNamespace(
            config_service=self.config_service,
            test_server=lambda server_id, cached_discovery=None: {
                "tools": [{"name": "fixture_read"}],
            },
        )
        with patch.object(workspace_module, "mcp_discovery_service", discovery):
            response = self.client.post(
                f"/api/mcp/servers/{server['id']}/tools/fixture_read/permission",
                json={"enabled": True},
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["approved"])
        self.assertEqual(response.json()["server"]["allowed_tools"], ["fixture_read"])
        self.assertEqual(self.registry.disconnected, [])
        self.assertEqual(self.registry.connected, [server["id"], server["id"]])
        self.assertTrue(self.registry.status(server["id"]).connected)
        self.assertTrue(response.json()["connection"]["connected"])
        self.assertEqual(
            self.config_service.repository.load()["servers"][0]["allowed_tools"],
            ["fixture_read"],
        )

    def test_tool_call_route_forwards_arguments_to_the_registry(self):
        server = self._create_server()
        response = self.client.post(
            f"/api/mcp/servers/{server['id']}/tools/fixture_read/call",
            json={"arguments": {"query": "sample"}},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.registry.tool_calls, [{
            "server_id": server["id"],
            "tool": "fixture_read",
            "arguments": {"query": "sample"},
        }])


    def test_http_tool_call_route_dispatches_to_request_scoped_probe(self):
        server = self.config_service.create_server({
            "name": "Remote HTTP fixture",
            "transport": "http",
            "url": "http://127.0.0.1:8765/mcp",
            "allowed_tools": ["remote_lookup"],
        })
        calls = []

        def load_server(server_id):
            self.assertEqual(server_id, server["id"])
            return server

        def call_tool(server_id, tool_name, arguments):
            calls.append((server_id, tool_name, arguments))
            return {"server_id": server_id, "tool": tool_name, "result": {"ok": True}}

        discovery = SimpleNamespace(
            config_service=self.config_service,
            _load_server=load_server,
            call_tool=call_tool,
        )
        with patch.object(workspace_module, "mcp_discovery_service", discovery):
            response = self.client.post(
                f"/api/mcp/servers/{server['id']}/tools/remote_lookup/call",
                json={"arguments": {"query": "sample"}},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, [
            (server["id"], "remote_lookup", {"query": "sample"}),
        ])
        self.assertEqual(self.registry.tool_calls, [])

    def test_server_updates_reconnect_active_sessions_and_delete_stops_them(self):
        server = self._create_server()
        self.registry.connect(server["id"])

        updated = self.client.patch(
            f"/api/mcp/servers/{server['id']}",
            json={"name": "Updated stdio fixture"},
        )

        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["server"]["name"], "Updated stdio fixture")
        self.assertTrue(updated.json()["connection"]["connected"])
        self.assertEqual(self.registry.connected, [server["id"], server["id"]])
        self.assertEqual(self.registry.disconnected, [])
        self.assertTrue(self.registry.status(server["id"]).connected)

        deleted = self.client.delete(f"/api/mcp/servers/{server['id']}")

        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(self.registry.disconnected, [server["id"]])
        self.assertFalse(self.registry.status(server["id"]).connected)

    def test_server_update_does_not_start_an_inactive_session(self):
        server = self._create_server()

        updated = self.client.patch(
            f"/api/mcp/servers/{server['id']}",
            json={"name": "Updated inactive fixture"},
        )

        self.assertEqual(updated.status_code, 200)
        self.assertFalse(updated.json()["connection"]["connected"])
        self.assertEqual(self.registry.connected, [])
        self.assertEqual(self.registry.disconnected, [])



class MCPChatOrchestrationTests(unittest.TestCase):
    def setUp(self):
        self.client_context = TestClient(app, base_url="http://127.0.0.1:8000")
        self.client = self.client_context.__enter__()
        self.addCleanup(self.client_context.__exit__, None, None, None)

    def test_mcp_catalog_discovery_runs_off_the_async_event_loop_thread(self):
        caller_thread = threading.get_ident()

        class RecordingOrchestrator:
            worker_thread = None

            def build_catalog(inner_self):
                inner_self.worker_thread = threading.get_ident()
                return MCPToolCatalog(definitions=[], targets={})

        orchestrator = RecordingOrchestrator()
        snapshot = {
            "connected": True,
            "api_mode": "openai_compatible",
            "base_url": "http://127.0.0.1:1234",
            "models": [],
            "integrations": [],
            "runtime_capabilities": {},
        }
        request = workspace_module.ChatRequest(
            model="fixture-model",
            messages=[workspace_module.ChatMessage(role="user", content="hello")],
        )

        with (
            patch.object(workspace_module, "get_runtime_snapshot", new=AsyncMock(return_value=snapshot)),
            patch.object(workspace_module, "mcp_tool_orchestrator", orchestrator),
            patch.object(workspace_module, "create_runtime_adapter", return_value=object()),
        ):
            response = asyncio.run(workspace_module.chat_stream(request))

        self.assertIsNotNone(response)
        self.assertIsNotNone(orchestrator.worker_thread)
        self.assertNotEqual(orchestrator.worker_thread, caller_thread)

    def test_cancelled_chat_signals_inflight_stdio_tool_worker(self):
        class FakeOrchestrator:
            started = threading.Event()
            cancellation_observed = threading.Event()

            @staticmethod
            def find_relevant_tools(catalog, _query, *, limit=3):
                return catalog.definitions[:limit]

            def execute(inner_self, _catalog, _function_name, _arguments, *, cancel_event=None):
                inner_self.started.set()
                if cancel_event is None or not cancel_event.wait(timeout=2):
                    raise RuntimeError("The cancellation signal was not delivered.")
                inner_self.cancellation_observed.set()
                return {"cancelled": True}

            @staticmethod
            def result_for_model(result):
                return json.dumps(result)

        class FakeAdapter:
            api_mode = "openai_compatible"

            async def stream_chat(self, _payload):
                yield RuntimeEvent("tool_call_requested", {
                    "id": "call-cancel-1",
                    "name": "mcp_fixture_tool",
                    "arguments": {},
                })
                yield RuntimeEvent("finished", {})

        orchestrator = FakeOrchestrator()
        alias = "mcp_fixture_tool"
        catalog = MCPToolCatalog(
            definitions=[{
                "type": "function",
                "function": {
                    "name": alias,
                    "description": "Run a fixture tool task.",
                    "parameters": {"type": "object", "properties": {}},
                },
            }],
            targets={alias: MCPToolTarget("fixture-server", "Fixture MCP", "fixture_tool")},
        )
        adapter = FakeAdapter()

        async def exercise_cancellation():
            events = workspace_module.stream_chat_events_with_mcp_tools(
                adapter,
                {"messages": []},
                None,
                catalog,
                orchestrator,
            )
            started_event = await anext(events)
            self.assertEqual(started_event.kind, "tool_started")

            pending = asyncio.create_task(anext(events))
            started = await asyncio.to_thread(orchestrator.started.wait, 1)
            self.assertTrue(started)
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending

            observed = await asyncio.to_thread(orchestrator.cancellation_observed.wait, 1)
            self.assertTrue(observed)
            await events.aclose()

        asyncio.run(exercise_cancellation())

    def test_slow_mcp_tool_emits_heartbeat_events_while_waiting(self):
        class FakeOrchestrator:
            def __init__(self):
                self.started = threading.Event()
                self.release = threading.Event()

            @staticmethod
            def find_relevant_tools(catalog, _query, *, limit=3):
                return catalog.definitions[:limit]

            def execute(self, _catalog, _function_name, _arguments, *, cancel_event=None):
                self.started.set()
                if not self.release.wait(timeout=2):
                    raise RuntimeError("The test tool was not released.")
                return {"ok": True}

            @staticmethod
            def result_for_model(result):
                return json.dumps(result)

        class FakeAdapter:
            api_mode = "openai_compatible"

            async def stream_chat(self, _payload):
                yield RuntimeEvent("tool_call_requested", {
                    "id": "call-heartbeat-1",
                    "name": "mcp_slow_tool",
                    "arguments": {},
                })
                yield RuntimeEvent("finished", {})

        orchestrator = FakeOrchestrator()
        alias = "mcp_slow_tool"
        catalog = MCPToolCatalog(
            definitions=[{
                "type": "function",
                "function": {
                    "name": alias,
                    "description": "Run a slow fixture tool task.",
                    "parameters": {"type": "object", "properties": {}},
                },
            }],
            targets={alias: MCPToolTarget("fixture-server", "Fixture MCP", "slow_tool")},
        )
        adapter = FakeAdapter()

        async def exercise():
            with patch.object(workspace_module, "MCP_TOOL_SSE_HEARTBEAT_SECONDS", 0.01):
                events = workspace_module.stream_with_heartbeats(
                    workspace_module.stream_chat_events_with_mcp_tools(
                        adapter,
                        {"messages": []},
                        None,
                        catalog,
                        orchestrator,
                    )
                )
                started_event = await anext(events)
                self.assertEqual(started_event.kind, "tool_started")

                pending = asyncio.create_task(anext(events))
                started = await asyncio.to_thread(orchestrator.started.wait, 1)
                self.assertTrue(started)
                heartbeat = await asyncio.wait_for(pending, timeout=1)
                self.assertEqual(heartbeat.kind, "heartbeat")

                orchestrator.release.set()
                while True:
                    completed_event = await asyncio.wait_for(anext(events), timeout=1)
                    if completed_event.kind == "heartbeat":
                        continue
                    self.assertEqual(completed_event.kind, "tool_succeeded")
                    break
                await events.aclose()

        asyncio.run(exercise())

    def test_approved_mcp_tool_runs_and_result_returns_to_model(self):
        alias = "mcp_project_read_file_0123456789ab"
        catalog = MCPToolCatalog(
            definitions=[{
                "type": "function",
                "function": {
                    "name": alias,
                    "description": "Read a project file.",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                    },
                },
            }],
            targets={
                alias: MCPToolTarget("project-server", "Project MCP", "read_file"),
            },
        )

        class FakeOrchestrator:
            def __init__(self):
                self.executed = []

            def build_catalog(self):
                return catalog

            @staticmethod
            def find_relevant_tools(_catalog, _query, *, limit=3):
                return catalog.definitions[:limit]

            def execute(self, _catalog, function_name, arguments, *, cancel_event=None):
                self.executed.append((function_name, arguments))
                return {"content": "README contents"}

            @staticmethod
            def result_for_model(result):
                return json.dumps(result)

        class FakeAdapter:
            api_mode = "openai_compatible"

            def __init__(self):
                self.requests = []

            async def stream_chat(self, payload, *, fallback_payload=None):
                self.requests.append(dict(payload))
                if len(self.requests) == 1:
                    # Simulate a quiet prefill phase; the HTTP SSE must still
                    # emit data heartbeats before the first model event.
                    await asyncio.sleep(0.06)
                    self.assert_tool_request(payload, alias)
                    yield RuntimeEvent("usage", {
                        "prompt_tokens": 11,
                        "completion_tokens": 2,
                    })
                    yield RuntimeEvent("tool_call_requested", {
                        "id": "call-approved-1",
                        "name": alias,
                        "arguments": {"path": "README.md"},
                    })
                    yield RuntimeEvent("finished", {"tool_calls_requested": 1})
                    return

                messages = payload["messages"]
                if messages[-2]["role"] != "assistant":
                    raise AssertionError("Assistant tool-call message was not returned to the model.")
                if messages[-2]["tool_calls"][0]["id"] != "call-approved-1":
                    raise AssertionError("Tool call ID changed between model turns.")
                if messages[-1]["role"] != "tool":
                    raise AssertionError("Tool result was not returned as a tool message.")
                if messages[-1]["tool_call_id"] != "call-approved-1":
                    raise AssertionError("Tool result was associated with the wrong call.")
                if "README contents" not in messages[-1]["content"]:
                    raise AssertionError("The tool result was not returned to the model.")
                yield RuntimeEvent("finished", {
                    "message": "The README says hello.",
                    "reasoning": "The retrieved README confirms the answer.",
                    "usage": {
                        "input_tokens": 30,
                        "total_output_tokens": 9,
                        "reasoning_output_tokens": 4,
                    },
                })

            @staticmethod
            def assert_tool_request(payload, expected_name):
                names = [item["function"]["name"] for item in payload["tools"]]
                if "mcp_discover" not in names or expected_name not in names:
                    raise AssertionError("The discovery function and relevant approved MCP function were not sent to the model.")
                if payload.get("tool_choice") != "auto":
                    raise AssertionError("MCP function calling was not enabled for this turn.")

        orchestrator = FakeOrchestrator()
        adapter = FakeAdapter()
        snapshot = {
            "connected": True,
            "api_mode": "openai_compatible",
            "base_url": "http://127.0.0.1:9931",
        }

        async def fake_snapshot():
            return snapshot

        adapter_modes = []

        def fake_adapter_factory(api_mode, *_args, **_kwargs):
            adapter_modes.append(api_mode)
            return adapter

        with (
            patch.object(workspace_module, "get_runtime_snapshot", fake_snapshot),
            patch.object(workspace_module, "create_runtime_adapter", fake_adapter_factory),
            patch.object(workspace_module, "mcp_tool_orchestrator", orchestrator),
            patch.object(workspace_module, "MCP_TOOL_SSE_HEARTBEAT_SECONDS", 0.01),
        ):
            response = self.client.post("/api/chat/stream", json={
                "model": "test/model",
                "messages": [{"role": "user", "content": "Read the README."}],
            })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(adapter_modes, ["openai_compatible"])
        self.assertEqual(orchestrator.executed, [
            (alias, {"path": "README.md"}),
        ])
        self.assertEqual(len(adapter.requests), 2)
        self.assertTrue(any("The README says hello." in block for block in response.text.split("\n\n")))
        events = [
            json.loads(block.split("data:", 1)[1].strip())
            for block in response.text.split("\n\n")
            if "data:" in block
        ]
        self.assertEqual(
            [event.get("content") for event in events if event.get("type") == "reasoning"],
            ["The retrieved README confirms the answer."],
        )
        self.assertTrue(any(event.get("type") == "heartbeat" for event in events))
        self.assertTrue(any(event.get("type") == "done" for event in events))
        tool_events = [event["call"] for event in events if event.get("type") == "tool_call"]
        self.assertEqual(len(tool_events), 2)
        self.assertEqual(tool_events[-1]["status"], "complete")
        self.assertEqual(tool_events[-1]["call_id"], "call-approved-1")
        metrics = next(event["metrics"] for event in events if event.get("type") == "metrics")
        self.assertEqual(metrics["runtime_api"], "openai_compatible")
        self.assertEqual(metrics["tool_calls"][0]["status"], "complete")
        self.assertEqual(metrics["input_tokens"], 41)
        self.assertEqual(metrics["total_output_tokens"], 11)
        self.assertEqual(metrics["model_requests"], 2)
        self.assertEqual(
            [item["input_tokens"] for item in metrics["request_usage"]],
            [11, 30],
        )
        self.assertEqual(
            [item["mcp_tools_offered"] for item in metrics["request_usage"]],
            [1, 0],
        )


class ManagedLlamaRuntimeApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client_context = TestClient(app, base_url="http://127.0.0.1:8000")
        cls.client = cls.client_context.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client_context.__exit__(None, None, None)

    def test_lifecycle_endpoint_reports_workspace_owned_llama_cpp(self):
        status = {
            "provider": "llama.cpp", "runtime_version": "b13382",
            "installed": True, "running": True, "ready": True,
            "managed_by_workspace": True, "can_start": False,
            "can_stop": True, "active_model": "model.gguf",
            "base_url": "http://127.0.0.1:43210", "pid": 1234,
            "load_config": {}, "message": None,
        }
        with (
            patch.object(workspace_module.native_inference_runtime_manager, "_provider", "llama_cpp"),
            patch.object(workspace_module.llama_runtime_manager, "status", return_value=status),
        ):
            response = self.client.get("/api/runtime/lifecycle")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["provider"], "llama.cpp")
        self.assertTrue(response.json()["managed_by_workspace"])
        self.assertTrue(response.json()["can_stop"])

    def test_chat_request_maps_generation_settings_to_runtime_options(self):
        request = workspace_module.ChatRequest(
            model="fixture-model",
            messages=[workspace_module.ChatMessage(role="user", content="hello")],
            temperature=0.4,
            top_p=0.8,
            top_k=32,
            min_p=0.1,
            repeat_penalty=1.15,
            max_output_tokens=1536,
            thinking_mode="off",
        )
        body = workspace_module.build_chat_request_body(
            request, [{"role": "user", "content": "hello"}]
        )
        self.assertEqual(body["max_tokens"], 1536)
        self.assertEqual(body["temperature"], 0.4)
        self.assertEqual(body["top_p"], 0.8)
        self.assertEqual(body["top_k"], 32)
        self.assertEqual(body["min_p"], 0.1)
        self.assertEqual(body["repeat_penalty"], 1.15)
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": False})

    def test_chat_thinking_on_and_auto_modes(self):
        messages = [{"role": "user", "content": "hello"}]
        enabled = workspace_module.build_chat_request_body(
            workspace_module.ChatRequest(
                model="fixture-model", messages=messages, thinking_mode="on"
            ),
            messages,
        )
        self.assertEqual(enabled["chat_template_kwargs"], {"enable_thinking": True})
        automatic = workspace_module.build_chat_request_body(
            workspace_module.ChatRequest(
                model="fixture-model", messages=messages, thinking_mode="auto"
            ),
            messages,
        )
        self.assertNotIn("chat_template_kwargs", automatic)
        self.assertNotIn("reasoning_effort", automatic)

    def test_model_load_passes_reasoning_budget_to_runtime_manager(self):
        with (
            patch.object(workspace_module.native_inference_runtime_manager, "_provider", "llama_cpp"),
            patch.object(
                workspace_module.llama_runtime_manager,
                "status",
                return_value={"installed": True},
            ),
            patch.object(
                workspace_module.llama_runtime_manager,
                "start_model",
                return_value={"model_id": "fixture.gguf", "load_time_seconds": 1.0},
            ) as start_model,
        ):
            response = self.client.post(
                "/api/models/load",
                json={
                    "model": "fixture.gguf",
                    "context_length": 8192,
                    "reasoning_budget": 512,
                },
            )
        self.assertEqual(response.status_code, 200)
        start_model.assert_called_once_with(
            "fixture.gguf",
            context_length=8192,
            reasoning_budget=512,
            concurrent_predictions=1,
            batch_size=512,
            ubatch_size=128,
        )

    def test_hardware_gpu_endpoint_uses_system_detection_not_llama_cpp(self):
        expected = {
            "available": True,
            "devices": [{"id": "GPU0", "name": "AMD Radeon 530", "memory_bytes": 2147483648}],
            "message": None,
            "source": "windows-cim",
        }
        with patch.object(workspace_module, "detect_system_gpu_devices", return_value=expected):
            response = self.client.get("/api/hardware/gpus")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), expected)

    def test_runtime_stop_dispatches_to_workspace_manager(self):
        status = {
            "provider": "llama.cpp", "runtime_version": "b13382",
            "installed": True, "running": False, "ready": False,
            "managed_by_workspace": False, "can_start": True,
            "can_stop": False, "active_model": None, "base_url": None,
            "pid": None, "load_config": {}, "message": None,
        }
        with (
            patch.object(workspace_module.native_inference_runtime_manager, "_provider", "llama_cpp"),
            patch.object(workspace_module.llama_runtime_manager, "stop", return_value=status) as stop,
        ):
            response = self.client.post("/api/runtime/stop")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["running"])
        stop.assert_called_once_with()



class NativeInferenceRuntimeApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client_context = TestClient(app, base_url="http://127.0.0.1:8000")
        cls.client = cls.client_context.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client_context.__exit__(None, None, None)

    def test_custom_zip_import_uses_generic_runtime_manager(self):
        status = {
            "provider": "Custom Inference Engine",
            "installed": True,
            "running": False,
            "ready": False,
            "runtime_version": "0.1.0-test",
        }
        with patch.object(
            workspace_module.native_inference_runtime_manager,
            "install_package",
            return_value=status,
        ) as install:
            response = self.client.post(
                "/api/runtime/native/install",
                headers={"Origin": "http://tauri.localhost"},
                json={"path": "C:/packages/custom-engine.zip"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("access-control-allow-origin"), "http://tauri.localhost")
        self.assertEqual(response.json()["runtime"]["runtime_version"], "0.1.0-test")
        install.assert_called_once_with("C:/packages/custom-engine.zip")

    def test_custom_zip_import_supports_tauri_json_cors_preflight(self):
        response = self.client.options(
            "/api/runtime/native/install",
            headers={
                "Origin": "http://tauri.localhost",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers.get("access-control-allow-origin"), "http://tauri.localhost")
        self.assertIn("POST", response.headers.get("access-control-allow-methods", ""))

    def test_unexpected_custom_package_import_errors_return_cors_visible_json(self):
        with patch.object(
            workspace_module.native_inference_runtime_manager,
            "install_package",
            side_effect=RuntimeError("simulated package extraction failure"),
        ):
            response = self.client.post(
                "/api/runtime/native/install",
                headers={"Origin": "http://tauri.localhost"},
                json={"path": "C:/packages/custom-engine.zip"},
            )
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.headers.get("access-control-allow-origin"), "http://tauri.localhost")
        self.assertIn("simulated package extraction failure", response.json()["detail"])

    def test_native_runtime_can_be_selected_only_when_both_runtimes_are_stopped(self):
        stopped = {"running": False, "installed": True}
        selected = {"provider": "native_inference", "runtime": {"installed": True}}
        with (
            patch.object(workspace_module.llama_runtime_manager, "status", return_value=stopped),
            patch.object(workspace_module.native_inference_runtime_manager, "status", return_value=stopped),
            patch.object(
                workspace_module.native_inference_runtime_manager,
                "select_provider",
                return_value=selected,
            ) as select,
        ):
            response = self.client.post(
                "/api/runtime/provider",
                json={"provider": "native_inference"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])
        select.assert_called_once_with("native_inference")

    def test_native_runtime_load_routes_to_the_selected_engine(self):
        runtime = {
            "installed": True,
            "running": False,
            "ready": False,
            "active_model": None,
        }
        loaded = {
            "model_id": "qwen35-0.8b-Q4_K_M.gguf",
            "load_time_seconds": 1.25,
            "load_config": {"context_length": 4096, "backend": "native-cpu"},
        }
        with (
            patch.object(workspace_module.native_inference_runtime_manager, "_provider", "native_inference"),
            patch.object(workspace_module.native_inference_runtime_manager, "status", return_value=runtime),
            patch.object(
                workspace_module.native_inference_runtime_manager,
                "start_model",
                return_value=loaded,
            ) as start,
        ):
            response = self.client.post("/api/models/load", json={
                "model": "qwen35-0.8b-Q4_K_M.gguf",
                "context_length": 4096,
                "reasoning_budget": -1,
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["result"]["model_id"], "qwen35-0.8b-Q4_K_M.gguf")
        start.assert_called_once_with(
            "qwen35-0.8b-Q4_K_M.gguf",
            context_length=4096,
            reasoning_budget=-1,
            concurrent_predictions=1,
            batch_size=512,
            ubatch_size=128,
        )

    def test_native_chat_body_omits_unsupported_generation_controls(self):
        request = workspace_module.ChatRequest(
            model="qwen35-0.8b-Q4_K_M.gguf",
            messages=[workspace_module.ChatMessage(role="user", content="hello")],
            temperature=0.4,
            top_p=0.8,
            top_k=32,
            min_p=0.2,
            repeat_penalty=1.1,
            thinking_mode="off",
        )
        capabilities = {
            "chat_options": ["temperature", "top_p", "top_k", "max_output_tokens", "system_prompt"],
        }
        body = workspace_module.build_chat_request_body(
            request,
            [{"role": "user", "content": "hello"}],
            capabilities,
        )
        self.assertEqual(body["temperature"], 0.4)
        self.assertEqual(body["top_p"], 0.8)
        self.assertEqual(body["top_k"], 32)
        self.assertEqual(body["max_tokens"], 2048)
        self.assertIn("max_tokens", body)
        self.assertNotIn("min_p", body)
        self.assertNotIn("repeat_penalty", body)
        self.assertNotIn("chat_template_kwargs", body)

        limited_body = workspace_module.build_chat_request_body(
            request,
            [{"role": "user", "content": "hello"}],
            {
                **capabilities,
                "max_output_tokens_limit": 4096,
            },
        )
        oversized_request = request.model_copy(update={"max_output_tokens": 8192})
        limited_body = workspace_module.build_chat_request_body(
            oversized_request,
            [{"role": "user", "content": "hello"}],
            {**capabilities, "max_output_tokens_limit": 4096},
        )
        self.assertEqual(limited_body["max_tokens"], 4096)


if __name__ == "__main__":
    unittest.main()
