import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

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
from app import app, finish_resource_tracking, merge_stream_aggregate, start_resource_tracking


class WorkspaceApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client_context = TestClient(app)
        cls.client = cls.client_context.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client_context.__exit__(None, None, None)
        TEMP_DIR.cleanup()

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

    def test_builtin_tests_cannot_be_deleted(self):
        response = self.client.delete("/api/lab/tests/builtin-quick-response")
        self.assertEqual(response.status_code, 400)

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

    def test_system_resource_metrics_are_returned(self):
        metrics = finish_resource_tracking(start_resource_tracking())
        self.assertIn("system_ram_before_gb", metrics)
        self.assertIn("system_ram_peak_gb", metrics)
        self.assertIn("system_cpu_average_percent", metrics)
        self.assertGreaterEqual(metrics["system_ram_peak_percent"], 0)


if __name__ == "__main__":
    unittest.main()
