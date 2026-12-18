import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from memory_store import MemoryStore, MemoryStoreError, migrate_legacy_memory_profiles


class MemoryStoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="workspace-memory-")
        self.store = MemoryStore(Path(self.temporary.name) / "memory")

    def tearDown(self):
        self.temporary.cleanup()

    def test_initializes_three_default_profiles_and_expected_state_shape(self):
        state = self.store.initialize()
        self.assertEqual(state["activeMemoryFile"], "Save File 1.sqlite")
        self.assertEqual(
            {item["fileName"] for item in state["files"]},
            {"Save File 1.sqlite", "Save File 2.sqlite", "Save File 3.sqlite"},
        )
        self.assertTrue(all("memoryCount" in item and "modifiedAt" in item for item in state["files"]))

    def test_create_switch_save_list_and_delete_entries(self):
        self.store.initialize()
        self.store.create_file("Project notes")
        self.store.set_active("Project notes.sqlite")
        created = self.store.save({
            "fileName": "Project notes.sqlite",
            "category": "project",
            "scope": "Local AI Workspace",
            "title": "Architecture",
            "content": "Memory and Workspace MCPs are separate services.",
            "source": "automatic",
        })
        self.assertEqual(created["saved"], "created")
        listed = self.store.list_memories("Project notes.sqlite")["memories"]
        self.assertEqual(listed[0]["source"], "automatic")
        self.assertEqual(listed[0]["content"], "Memory and Workspace MCPs are separate services.")
        updated = self.store.save({
            "fileName": "Project notes.sqlite",
            "category": "project",
            "scope": "Local AI Workspace",
            "title": "Architecture",
            "content": "The app owns the shared data contract.",
        })
        self.assertEqual(updated["saved"], "updated")
        self.assertEqual(updated["id"], created["id"])
        self.assertEqual(self.store.list_memories("Project notes.sqlite")["memories"][0]["source"], "manual")
        self.assertEqual(self.store.delete("Project notes.sqlite", created["id"]), {"deleted": True})
        self.assertEqual(self.store.list_memories("Project notes.sqlite")["memories"], [])

    def test_copy_is_transactional_and_skips_duplicates(self):
        self.store.initialize()
        self.store.create_file("Archive")
        source = self.store.active_file()
        item = self.store.save({
            "fileName": source, "category": "general",
            "title": "Copy test", "content": "A saved entry.",
        })
        first = self.store.copy(source, "Archive.sqlite", [item["id"]])
        second = self.store.copy(source, "Archive.sqlite", [item["id"]])
        self.assertEqual(first, {"copied": 1, "skipped": 0, "total": 1})
        self.assertEqual(second, {"copied": 0, "skipped": 1, "total": 1})

    def test_default_profiles_are_protected_and_custom_active_profile_falls_back(self):
        self.store.initialize()
        with self.assertRaisesRegex(MemoryStoreError, "cannot be deleted"):
            self.store.delete_file("Save File 1.sqlite")
        self.store.create_file("Temporary")
        self.store.set_active("Temporary.sqlite")
        result = self.store.delete_file("Temporary.sqlite")
        self.assertEqual(result["activeMemoryFile"], "Save File 1.sqlite")
        self.assertEqual(self.store.active_file(), "Save File 1.sqlite")

    def test_migrates_legacy_profile_names_and_active_setting(self):
        self.store._ensure_directories()
        with self.store._database("Projects.sqlite") as db:
            db.execute(
                "INSERT INTO memories(category, scope, title, content, created_at, updated_at, source) "
                "VALUES ('project', 'migration', 'Existing project', 'Keep this entry', '2026-01-01', '2026-01-01', 'manual')"
            )
        self.store.settings_path.write_text(
            '{"schemaVersion":2,"activeMemoryFile":"Projects.sqlite"}',
            encoding="utf-8",
        )
        state = self.store.initialize()
        self.assertEqual(state["activeMemoryFile"], "Save File 2.sqlite")
        saved_settings = json.loads(self.store.settings_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_settings["activeMemoryFile"], "Save File 2.sqlite")
        entries = self.store.list_memories("Save File 2.sqlite")["memories"]
        self.assertEqual(entries[0]["title"], "Existing project")

    def test_imports_legacy_unified_mcp_profiles_and_active_profile_without_overwriting(self):
        legacy_project = Path(self.temporary.name) / "old-unified-mcp"
        legacy_project.mkdir()
        (legacy_project / "package.json").write_text(
            json.dumps({"name": "unified-local-ai-mcp"}), encoding="utf-8"
        )
        (legacy_project / "server.mjs").write_text("process.stdin.resume()", encoding="utf-8")
        (legacy_project / "memory-store.mjs").write_text("export const legacy = true;", encoding="utf-8")

        legacy_data = Path(self.temporary.name) / "legacy-data"
        legacy_home = legacy_data / "memory"
        legacy_files = legacy_home / "MemoryFiles"
        legacy_files.mkdir(parents=True)
        database = sqlite3.connect(legacy_files / "Projects.sqlite")
        database.executescript("""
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
            VALUES ('project', 'Workspace', 'Keep old memories', 'Existing saved content survives migration.', '2026-01-01', '2026-01-02', 'manual');
        """)
        database.close()
        (legacy_home / "memory-settings.json").write_text(
            json.dumps({"schemaVersion": 3, "activeMemoryFile": "Projects.sqlite"}),
            encoding="utf-8",
        )

        legacy_server = {
            "id": "old-unified",
            "transport": "stdio",
            "cwd": str(legacy_project),
            "args": ["server.mjs"],
            "env": {"UNIFIED_MCP_DATA_DIR": str(legacy_data)},
        }
        result = migrate_legacy_memory_profiles(legacy_server, self.store)
        self.assertTrue(result["migrated"])
        self.assertEqual(result["profiles"], ["Projects.sqlite"])

        state = self.store.initialize()
        self.assertEqual(state["activeMemoryFile"], "Save File 2.sqlite")
        entry = self.store.list_memories("Save File 2.sqlite")["memories"][0]
        self.assertEqual(entry["title"], "Keep old memories")
        self.assertEqual(entry["content"], "Existing saved content survives migration.")

        persisted = json.loads(self.store.settings_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["activeMemoryFile"], "Save File 2.sqlite")
        repeated = migrate_legacy_memory_profiles(legacy_server, self.store)
        self.assertEqual(repeated["reason"], "destination_already_contains_data")
        self.assertTrue((legacy_files / "Projects.sqlite").exists())

    def test_rejects_path_traversal_and_non_memory_categories(self):
        self.store.initialize()
        with self.assertRaises(MemoryStoreError):
            self.store.list_memories("../outside.sqlite")
        with self.assertRaisesRegex(MemoryStoreError, "Category must be"):
            self.store.save({
                "fileName": "Save File 1.sqlite", "category": "secret",
                "title": "Invalid", "content": "Invalid category.",
            })


if __name__ == "__main__":
    unittest.main()
