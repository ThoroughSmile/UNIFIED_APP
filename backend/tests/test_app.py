import asyncio
import json
import os
import sqlite3
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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

from fastapi.testclient import TestClient
import app as workspace_module
from app import app, finish_resource_tracking, merge_stream_aggregate, start_resource_tracking

ORIGINAL_ASYNC_CLIENT = httpx.AsyncClient


class WorkspaceApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client_context = TestClient(app, base_url="http://127.0.0.1:8000")
        cls.client = cls.client_context.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client_context.__exit__(None, None, None)
        TEMP_DIR.cleanup()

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

    def test_local_workspace_request_validator_rejects_bad_hosts_and_origins(self):
        validate = workspace_module.is_allowed_local_request
        self.assertTrue(validate("127.0.0.1:8000"))
        self.assertTrue(validate("localhost:8000", "http://127.0.0.1:5173"))
        self.assertTrue(validate("[::1]:8000", "http://localhost:8000"))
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
                event = {"type": "message.delta", "content": "partial answer before stop"}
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
                "api_mode": "lm_studio_native",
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

    def test_native_chat_uses_configured_integrations_and_persists_state(self):
        created = self.client.post("/api/conversations", json={"title": "Native chat test"})
        conversation_id = created.json()["id"]
        self.client.post(
            f"/api/conversations/{conversation_id}/messages",
            json={"role": "user", "content": "Find the project readme."},
        )
        self.assertEqual(created.status_code, 201)

        with tempfile.TemporaryDirectory(prefix="workspace-mcp-config-") as folder:
            config_path = Path(folder) / "mcp.json"
            config_path.write_text(json.dumps({
                "mcpServers": {
                    "project": {"command": "node", "args": ["server.mjs"]},
                    "disabled": {"enabled": False, "command": "node", "args": ["disabled.mjs"]},
                }
            }), encoding="utf-8")
            sent_requests = []

            async def mock_handler(outgoing):
                if outgoing.url.path == "/api/v1/models":
                    return httpx.Response(200, json={"models": [{"key": "test/model", "type": "llm"}]})
                if outgoing.url.path == "/api/v1/chat":
                    payload = json.loads(outgoing.content)
                    sent_requests.append(payload)
                    events = [
                        {"type": "prompt_processing.start"},
                        {"type": "prompt_processing.end"},
                        {"type": "reasoning.delta", "content": "I will inspect the project."},
                        {"type": "tool_call.start", "tool": "search", "provider_info": {"type": "plugin", "plugin_id": "mcp/project"}},
                        {"type": "tool_call.arguments", "tool": "search", "arguments": {"query": "README"}, "provider_info": {"type": "plugin", "plugin_id": "mcp/project"}},
                        {"type": "message.delta", "content": "I found README.md."},
                        {"type": "chat.end", "result": {
                            "response_id": "resp_native_1",
                            "output": [
                                {"type": "reasoning", "content": "I will inspect the project."},
                                {"type": "tool_call", "tool": "search", "arguments": {"query": "README"}, "output": "README.md found", "provider_info": {"type": "plugin", "plugin_id": "mcp/project"}},
                                {"type": "message", "content": "I found README.md."},
                            ],
                            "stats": {
                                "input_tokens": 28, "total_output_tokens": 18,
                                "reasoning_output_tokens": 7, "tokens_per_second": 9.0,
                                "time_to_first_token_seconds": 0.42,
                            },
                        }},
                    ]
                    stream = "".join("data: " + json.dumps(event) + "\n\n" for event in events)
                    return httpx.Response(200, content=stream, headers={"content-type": "text/event-stream"})
                return httpx.Response(404, text="unexpected endpoint")

            def client_factory(*args, **kwargs):
                return ORIGINAL_ASYNC_CLIENT(
                    *args, transport=httpx.MockTransport(mock_handler), **kwargs
                )

            with (
                patch.object(workspace_module, "MODEL_SERVER_URL", "http://lm-studio.test"),
                patch.object(workspace_module, "LMSTUDIO_MCP_CONFIG_PATH", config_path),
                patch.object(workspace_module.httpx, "AsyncClient", client_factory),
            ):
                response = self.client.post("/api/chat/stream", json={
                    "model": "test/model",
                    "conversation_id": conversation_id,
                    "messages": [{"role": "user", "content": "Find the project readme."}],
                })

            self.assertEqual(response.status_code, 200)
            events = [
                json.loads(block.split("data:", 1)[1].strip())
                for block in response.text.split("\n\n") if "data:" in block
            ]
            self.assertTrue(any(event.get("type") == "tool_call" for event in events))
            self.assertTrue(any(event.get("type") == "reasoning" for event in events))
            metrics = next(event["metrics"] for event in events if event.get("type") == "metrics")
            self.assertEqual(metrics["input_tokens"], 28)
            self.assertEqual(metrics["tokens_per_second"], 9.0)
            self.assertEqual(metrics["integrations_available"], 1)
            self.assertEqual(metrics["tool_calls"][0]["status"], "complete")
            self.assertEqual(metrics["tool_calls"][0]["output"], "README.md found")

            self.assertEqual(sent_requests[0]["input"], "Find the project readme.")
            self.assertEqual(sent_requests[0]["integrations"], ["mcp/project"])
            self.assertTrue(sent_requests[0]["store"])
            self.assertNotIn("previous_response_id", sent_requests[0])

            state = workspace_module.get_native_chat_state(conversation_id)
            self.assertEqual(state["response_id"], "resp_native_1")
            self.assertEqual(state["model_id"], "test/model")
            self.assertEqual(state["message_count"], 2)

    def test_openai_compatible_chat_preserves_reasoning_and_nested_usage_metrics(self):
        sent_payloads = []

        async def fake_snapshot():
            return {
                "connected": True,
                "api_mode": "openai_compatible",
                "models": [{"id": "test/model", "type": "llm", "is_loaded": True}],
            }

        async def mock_handler(outgoing):
            if outgoing.url.path != "/v1/chat/completions":
                return httpx.Response(404, text="unexpected endpoint")
            sent_payloads.append(json.loads(outgoing.content))
            chunks = [
                {"choices": [{"delta": {"role": "assistant"}}]},
                {"choices": [{"delta": {"reasoning": "First reasoning fragment. "}}]},
                {"choices": [{"delta": {"reasoning_content": "Second reasoning fragment."}}]},
                {"choices": [{"delta": {"content": "Visible answer."}}]},
                {
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 11,
                        "completion_tokens": 7,
                        "total_tokens": 18,
                        "completion_tokens_details": {"reasoning_tokens": 3},
                    },
                },
            ]
            stream = "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks)
            stream += "data: [DONE]\n\n"
            return httpx.Response(
                200,
                content=stream,
                headers={"content-type": "text/event-stream"},
            )

        def client_factory(*args, **kwargs):
            return ORIGINAL_ASYNC_CLIENT(
                *args,
                transport=httpx.MockTransport(mock_handler),
                **kwargs,
            )

        with (
            patch.object(workspace_module, "get_runtime_snapshot", new=fake_snapshot),
            patch.object(workspace_module.httpx, "AsyncClient", client_factory),
        ):
            response = self.client.post("/api/chat/stream", json={
                "model": "test/model",
                "messages": [{"role": "user", "content": "Explain your answer."}],
                "settings": {
                    "system_prompt": "Keep the response focused.",
                    "temperature": 0.3,
                    "top_p": 0.88,
                    "top_k": 24,
                    "min_p": 0.04,
                    "repeat_penalty": 1.12,
                    "max_output_tokens": 123,
                    "reasoning_budget_tokens": 640,
                },
            })

        self.assertEqual(response.status_code, 200)
        events = [
            json.loads(block.split("data:", 1)[1].strip())
            for block in response.text.split("\n\n") if "data:" in block
        ]
        reasoning = "".join(
            event["content"] for event in events if event.get("type") == "reasoning"
        )
        answer = "".join(
            event["content"] for event in events if event.get("type") == "delta"
        )
        self.assertEqual(reasoning, "First reasoning fragment. Second reasoning fragment.")
        self.assertEqual(answer, "Visible answer.")

        metrics = next(event["metrics"] for event in events if event.get("type") == "metrics")
        self.assertEqual(metrics["input_tokens"], 11)
        self.assertEqual(metrics["completion_tokens"], 7)
        self.assertEqual(metrics["reasoning_output_tokens"], 3)
        self.assertEqual(metrics["visible_output_tokens"], 4)
        self.assertTrue(metrics["usage_available"])
        self.assertEqual(metrics["unsupported_settings"], ["reasoning_budget_tokens", "top_k", "min_p", "repeat_penalty"])
        self.assertEqual(len(sent_payloads), 1)
        compatible_body = sent_payloads[0]
        self.assertEqual(compatible_body["messages"][0], {
            "role": "system", "content": "Keep the response focused.",
        })
        self.assertEqual(compatible_body["temperature"], 0.3)
        self.assertEqual(compatible_body["top_p"], 0.88)
        self.assertEqual(compatible_body["max_tokens"], 123)

    def test_native_chat_continues_previous_response_for_same_model(self):
        created = self.client.post("/api/conversations", json={"title": "Continuation test"})
        conversation_id = created.json()["id"]
        self.client.post(f"/api/conversations/{conversation_id}/messages", json={
            "role": "user", "content": "First question",
        })
        with workspace_module.db_connection() as connection:
            connection.execute(
                "UPDATE conversations SET native_response_id = ?, native_model_id = ?, native_message_count = 2 WHERE id = ?",
                ("resp_previous", "test/model", conversation_id),
            )

        async def mock_handler(outgoing):
            if outgoing.url.path == "/api/v1/models":
                return httpx.Response(200, json={"models": [{"key": "test/model", "type": "llm"}]})
            if outgoing.url.path == "/api/v1/chat":
                payload = json.loads(outgoing.content)
                self.assertEqual(payload["previous_response_id"], "resp_previous")
                self.assertEqual(payload["input"], "Follow-up question")
                event = {"type": "chat.end", "result": {
                    "response_id": "resp_next",
                    "output": [{"type": "message", "content": "Follow-up answer"}],
                    "stats": {"input_tokens": 12, "total_output_tokens": 5, "tokens_per_second": 5},
                }}
                return httpx.Response(
                    200, content="data: " + json.dumps(event) + "\n\n",
                    headers={"content-type": "text/event-stream"},
                )
            return httpx.Response(404)

        def client_factory(*args, **kwargs):
            return ORIGINAL_ASYNC_CLIENT(*args, transport=httpx.MockTransport(mock_handler), **kwargs)

        with patch.object(workspace_module, "MODEL_SERVER_URL", "http://lm-studio.test"), patch.object(
            workspace_module.httpx, "AsyncClient", client_factory
        ):
            response = self.client.post("/api/chat/stream", json={
                "model": "test/model",
                "conversation_id": conversation_id,
                "messages": [
                    {"role": "user", "content": "First question"},
                    {"role": "assistant", "content": "First answer"},
                    {"role": "user", "content": "Follow-up question"},
                ],
            })
        self.assertEqual(response.status_code, 200)
        self.assertIn("Follow-up answer", response.text)
        self.assertEqual(workspace_module.get_native_chat_state(conversation_id)["response_id"], "resp_next")

    def test_native_chat_rebuilds_transcript_when_lm_studio_forgets_response_id(self):
        created = self.client.post("/api/conversations", json={"title": "Stale response test"})
        conversation_id = created.json()["id"]
        with workspace_module.db_connection() as connection:
            connection.execute(
                "UPDATE conversations SET native_response_id = ?, native_model_id = ?, native_message_count = 1 WHERE id = ?",
                ("resp_stale", "test/model", conversation_id),
            )
        sent = []

        async def mock_handler(outgoing):
            if outgoing.url.path == "/api/v1/models":
                return httpx.Response(200, json={"models": [{"key": "test/model", "type": "llm"}]})
            if outgoing.url.path == "/api/v1/chat":
                payload = json.loads(outgoing.content)
                sent.append(payload)
                if payload.get("previous_response_id"):
                    return httpx.Response(404, text='{"error":"previous_response_id not found"}')
                event = {"type": "chat.end", "result": {
                    "response_id": "resp_rebuilt",
                    "output": [{"type": "message", "content": "Recovered context."}],
                    "stats": {},
                }}
                return httpx.Response(
                    200, content="data: " + json.dumps(event) + "\n\n",
                    headers={"content-type": "text/event-stream"},
                )
            return httpx.Response(404)

        def client_factory(*args, **kwargs):
            return ORIGINAL_ASYNC_CLIENT(*args, transport=httpx.MockTransport(mock_handler), **kwargs)

        with patch.object(workspace_module, "MODEL_SERVER_URL", "http://lm-studio.test"), patch.object(
            workspace_module.httpx, "AsyncClient", client_factory
        ):
            response = self.client.post("/api/chat/stream", json={
                "model": "test/model",
                "conversation_id": conversation_id,
                "messages": [
                    {"role": "user", "content": "Earlier question"},
                    {"role": "assistant", "content": "Earlier answer"},
                    {"role": "user", "content": "Current question"},
                ],
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0]["previous_response_id"], "resp_stale")
        self.assertNotIn("previous_response_id", sent[1])
        self.assertIn("Earlier answer", sent[1]["input"])
        self.assertIn("Current question", sent[1]["input"])
        self.assertEqual(workspace_module.get_native_chat_state(conversation_id)["response_id"], "resp_rebuilt")

    def test_lmstudio_integrations_are_read_without_exposing_server_configuration(self):
        with tempfile.TemporaryDirectory(prefix="workspace-mcp-list-") as folder:
            config_path = Path(folder) / "mcp.json"
            config_path.write_text(json.dumps({
                "mcpServers": {
                    "project": {"command": "node", "env": {"TOKEN": "secret"}},
                    "disabled": {"enabled": False, "command": "node"},
                }
            }), encoding="utf-8")
            with patch.object(workspace_module, "LMSTUDIO_MCP_CONFIG_PATH", config_path):
                self.assertEqual(workspace_module.list_lmstudio_integrations(), ["mcp/project"])

    def test_system_resource_metrics_are_returned(self):
        metrics = finish_resource_tracking(start_resource_tracking())
        self.assertIn("system_ram_before_gb", metrics)
        self.assertIn("system_ram_peak_gb", metrics)
        self.assertIn("system_cpu_average_percent", metrics)
        self.assertGreaterEqual(metrics["system_ram_peak_percent"], 0)



    def test_model_lab_accepts_runtime_specific_reasoning_mode(self):
        request = workspace_module.LabRunRequest(
            model="test/model",
            prompt="Test runtime reasoning mode.",
            reasoning="balanced",
        )
        self.assertEqual(request.reasoning, "balanced")

    def test_model_settings_profiles_persist_and_reset(self):
        payload = {
            "model_key": "publisher/qwen-2b",
            "display_name": "Qwen 2B",
            "load_settings": {
                "context_length": 8192,
                "eval_batch_size": 256,
                "flash_attention": False,
                "offload_kv_cache_to_gpu": False,
                "num_experts": None,
            },
            "generation_settings": {
                "system_prompt": "Be concise.",
                "temperature": 0.25,
                "top_p": 0.9,
                "top_k": 40,
                "min_p": 0.05,
                "repeat_penalty": 1.1,
                "max_output_tokens": 384,
                "reasoning_budget_tokens": 768,
            },
        }
        saved = self.client.put("/api/models/settings", json=payload)
        self.assertEqual(saved.status_code, 200, saved.text)
        profile = saved.json()
        self.assertEqual(profile["model_key"], "publisher/qwen-2b")
        self.assertEqual(profile["load_settings"]["context_length"], 8192)
        self.assertFalse(profile["load_settings"]["flash_attention"])
        self.assertFalse(profile["load_settings"]["offload_kv_cache_to_gpu"])
        self.assertEqual(profile["generation_settings"]["max_output_tokens"], 384)
        self.assertEqual(profile["generation_settings"]["reasoning_budget_tokens"], 768)

        listed = self.client.get("/api/models/settings")
        self.assertEqual(listed.status_code, 200)
        stored = next(item for item in listed.json()["profiles"] if item["model_key"] == "publisher/qwen-2b")
        self.assertEqual(stored["generation_settings"]["system_prompt"], "Be concise.")

        reset = self.client.post("/api/models/settings/reset", json={"model_key": "publisher/qwen-2b"})
        self.assertEqual(reset.status_code, 200)
        self.assertTrue(reset.json()["removed"])
        remaining = self.client.get("/api/models/settings").json()["profiles"]
        self.assertFalse(any(item["model_key"] == "publisher/qwen-2b" for item in remaining))

    def test_model_settings_reject_out_of_range_values(self):
        response = self.client.put("/api/models/settings", json={
            "model_key": "invalid/model",
            "load_settings": {"context_length": 64},
            "generation_settings": {"temperature": 5},
        })
        self.assertEqual(response.status_code, 422)

    def test_native_chat_applies_persisted_model_generation_settings(self):
        sent_requests = []

        async def fake_snapshot():
            return {
                "connected": True,
                "api_mode": "lm_studio_native",
                "models": [{"id": "test/model", "type": "llm", "is_loaded": True}],
                "integrations": [],
            }

        async def mock_handler(outgoing):
            if outgoing.url.path != "/api/v1/chat":
                return httpx.Response(404, text="unexpected endpoint")
            sent_requests.append(json.loads(outgoing.content))
            event = {"type": "chat.end", "result": {
                "response_id": "resp_settings",
                "output": [{"type": "message", "content": "Settings applied."}],
                "stats": {},
            }}
            return httpx.Response(
                200, content="data: " + json.dumps(event) + "\n\n",
                headers={"content-type": "text/event-stream"},
            )

        def client_factory(*args, **kwargs):
            return ORIGINAL_ASYNC_CLIENT(*args, transport=httpx.MockTransport(mock_handler), **kwargs)

        with (
            patch.object(workspace_module, "MODEL_SERVER_URL", "http://lm-studio.test"),
            patch.object(workspace_module, "get_runtime_snapshot", new=fake_snapshot),
            patch.object(workspace_module.httpx, "AsyncClient", client_factory),
        ):
            response = self.client.post("/api/chat/stream", json={
                "model": "test/model",
                "messages": [{"role": "user", "content": "Use my saved settings."}],
                "settings": {
                    "system_prompt": "Follow the saved profile.",
                    "temperature": 0.2,
                    "top_p": 0.85,
                    "top_k": 32,
                    "min_p": 0.04,
                    "repeat_penalty": 1.12,
                    "max_output_tokens": 256,
                    "reasoning_budget_tokens": 640,
                },
            })

        self.assertEqual(response.status_code, 200)
        self.assertIn("Settings applied.", response.text)
        self.assertEqual(len(sent_requests), 1)
        body = sent_requests[0]
        self.assertEqual(body["system_prompt"], "Follow the saved profile.")
        self.assertEqual(body["temperature"], 0.2)
        self.assertEqual(body["top_p"], 0.85)
        self.assertEqual(body["top_k"], 32)
        self.assertEqual(body["min_p"], 0.04)
        self.assertEqual(body["repeat_penalty"], 1.12)
        self.assertEqual(body["max_output_tokens"], 256)
        self.assertNotIn("reasoning", body)
        events = [
            json.loads(block.split("data:", 1)[1].strip())
            for block in response.text.split("\n\n") if "data:" in block
        ]
        metrics = next(event["metrics"] for event in events if event.get("type") == "metrics")
        self.assertIn("reasoning_budget_tokens", metrics["unsupported_settings"])

    def test_model_load_forwards_advanced_saved_load_settings(self):
        sent_requests = []

        async def fake_snapshot():
            return {
                "connected": True,
                "api_mode": "lm_studio_native",
                "models": [{"id": "test/model", "type": "llm", "is_loaded": False}],
            }

        async def mock_handler(outgoing):
            if outgoing.url.path != "/api/v1/models/load":
                return httpx.Response(404, text="unexpected endpoint")
            sent_requests.append(json.loads(outgoing.content))
            return httpx.Response(200, json={
                "type": "llm",
                "instance_id": "test/model",
                "load_time_seconds": 1.0,
                "status": "loaded",
                "load_config": {"context_length": 8192, "num_experts": 2},
            })

        def client_factory(*args, **kwargs):
            return ORIGINAL_ASYNC_CLIENT(*args, transport=httpx.MockTransport(mock_handler), **kwargs)

        with (
            patch.object(workspace_module, "MODEL_SERVER_URL", "http://lm-studio.test"),
            patch.object(workspace_module, "get_runtime_snapshot", new=fake_snapshot),
            patch.object(workspace_module.httpx, "AsyncClient", client_factory),
        ):
            response = self.client.post("/api/models/load", json={
                "model": "test/model",
                "context_length": 8192,
                "eval_batch_size": 256,
                "flash_attention": True,
                "offload_kv_cache_to_gpu": False,
                "num_experts": 2,
            })

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(sent_requests), 1)
        self.assertEqual(sent_requests[0]["context_length"], 8192)
        self.assertEqual(sent_requests[0]["eval_batch_size"], 256)
        self.assertTrue(sent_requests[0]["flash_attention"])
        self.assertFalse(sent_requests[0]["offload_kv_cache_to_gpu"])
        self.assertEqual(sent_requests[0]["num_experts"], 2)

    def test_mcp_permission_denial_retries_chat_without_integrations(self):
        created = self.client.post("/api/conversations", json={"title": "MCP permission fallback"})
        conversation_id = created.json()["id"]
        sent_requests = []

        async def fake_snapshot():
            return {
                "connected": True,
                "api_mode": "lm_studio_native",
                "models": [{"id": "test/model", "type": "llm", "is_loaded": True}],
                "integrations": ["mcp/unified-local-ai-mcp"],
            }

        async def mock_handler(outgoing):
            if outgoing.url.path != "/api/v1/chat":
                return httpx.Response(404, text="unexpected endpoint")
            payload = json.loads(outgoing.content)
            sent_requests.append(payload)
            if payload.get("integrations"):
                return httpx.Response(403, text=json.dumps({
                    "error": {
                        "message": "Permission denied to use plugin 'mcp/unified-local-ai-mcp'.",
                        "type": "invalid_request",
                        "param": "integrations",
                    }
                }))
            event = {"type": "chat.end", "result": {
                "response_id": "resp_without_mcp",
                "output": [{"type": "message", "content": "I can still answer without tools."}],
                "stats": {"input_tokens": 5, "total_output_tokens": 9},
            }}
            stream = "data: " + json.dumps(event) + "\n\n"
            return httpx.Response(200, content=stream, headers={"content-type": "text/event-stream"})

        def client_factory(*args, **kwargs):
            return ORIGINAL_ASYNC_CLIENT(*args, transport=httpx.MockTransport(mock_handler), **kwargs)

        with (
            patch.object(workspace_module, "get_runtime_snapshot", new=fake_snapshot),
            patch.object(workspace_module.httpx, "AsyncClient", client_factory),
        ):
            response = self.client.post("/api/chat/stream", json={
                "model": "test/model",
                "conversation_id": conversation_id,
                "messages": [{"role": "user", "content": "Reply normally."}],
            })

        self.assertEqual(response.status_code, 200, response.text)
        events = [
            json.loads(block.split("data:", 1)[1].strip())
            for block in response.text.split("\n\n") if "data:" in block
        ]
        self.assertTrue(any(event.get("type") == "warning" for event in events))
        self.assertTrue(any(event.get("type") == "metrics" for event in events))
        self.assertEqual(len(sent_requests), 2)
        self.assertEqual(sent_requests[0]["integrations"], ["mcp/unified-local-ai-mcp"])
        self.assertNotIn("integrations", sent_requests[1])
        metrics = next(event["metrics"] for event in events if event.get("type") == "metrics")
        self.assertEqual(metrics["integrations_available"], 0)

    def test_model_folder_import_cancellation_is_a_noop(self):
        with (
            patch.object(workspace_module, "choose_model_folder", return_value=None),
            patch.object(workspace_module, "find_lms_executable") as find_lms,
        ):
            response = self.client.post("/api/models/import-folder")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["cancelled"])
        find_lms.assert_not_called()

    def test_model_folder_import_uses_copy_and_imports_nested_gguf_files(self):
        class FakeProcess:
            returncode = 0

            async def communicate(self):
                return b"Imported successfully", b""

        calls = []

        async def fake_subprocess(*args, **kwargs):
            calls.append(args)
            return FakeProcess()

        with tempfile.TemporaryDirectory(prefix="workspace-model-import-") as folder:
            root = Path(folder)
            nested = root / "quantizations"
            nested.mkdir()
            source = nested / "example-q4_k_m.gguf"
            source.write_bytes(b"GGUF placeholder")
            with (
                patch.object(workspace_module, "choose_model_folder", return_value=root),
                patch.object(workspace_module, "find_lms_executable", return_value="lms"),
                patch.object(workspace_module.asyncio, "create_subprocess_exec", new=fake_subprocess),
            ):
                response = self.client.post("/api/models/import-folder")

            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(len(response.json()["imported"]), 1)
            self.assertFalse(response.json()["failed"])
            self.assertEqual(calls[0][0:2], ("lms", "import"))
            self.assertEqual(Path(calls[0][2]).resolve(), source.resolve())
            self.assertIn("--copy", calls[0])
            self.assertIn("--yes", calls[0])
            self.assertIn("--user-repo", calls[0])
            self.assertTrue(source.exists(), "The source model file must not be moved or deleted.")

    def test_model_folder_import_rejects_folder_without_gguf(self):
        with tempfile.TemporaryDirectory(prefix="workspace-empty-model-folder-") as folder:
            with patch.object(workspace_module, "choose_model_folder", return_value=Path(folder)):
                response = self.client.post("/api/models/import-folder")
        self.assertEqual(response.status_code, 422)
        self.assertIn("No GGUF model files", response.text)


if __name__ == "__main__":
    unittest.main()
