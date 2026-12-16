import os
import sqlite3
import stat
import sys
import tempfile
import unittest
from pathlib import Path


BACKEND_DIRECTORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIRECTORY))

from workspace_paths import (  # noqa: E402
    WorkspaceDataMigrationError,
    migrate_legacy_workspace_data,
    resolve_workspace_data_directory,
)


class WorkspaceDataPathTests(unittest.TestCase):
    def test_resolves_windows_application_data_directory(self):
        result = resolve_workspace_data_directory(
            system="win32",
            environ={"LOCALAPPDATA": "/profile/AppData/Local"},
            home="/profile",
        )
        self.assertEqual(result, Path("/profile/AppData/Local/Local AI Workspace"))

    def test_windows_uses_home_fallback_when_localappdata_is_missing(self):
        result = resolve_workspace_data_directory(
            system="win32",
            environ={},
            home="/profile",
        )
        self.assertEqual(result, Path("/profile/AppData/Local/Local AI Workspace"))

    def test_resolves_macos_application_support_directory(self):
        result = resolve_workspace_data_directory(
            system="darwin",
            environ={},
            home="/users/sample",
        )
        self.assertEqual(
            result,
            Path("/users/sample/Library/Application Support/Local AI Workspace"),
        )

    def test_resolves_linux_xdg_data_home(self):
        result = resolve_workspace_data_directory(
            system="linux",
            environ={"XDG_DATA_HOME": "/profile/.local/share"},
            home="/profile",
        )
        self.assertEqual(result, Path("/profile/.local/share/local-ai-workspace"))

    def test_linux_ignores_relative_xdg_data_home(self):
        result = resolve_workspace_data_directory(
            system="linux",
            environ={"XDG_DATA_HOME": "relative/path"},
            home="/profile",
        )
        self.assertEqual(result, Path("/profile/.local/share/local-ai-workspace"))

    def test_migrates_sqlite_and_mcp_config_without_deleting_legacy_files(self):
        with tempfile.TemporaryDirectory(prefix="workspace-path-migration-") as folder:
            root = Path(folder)
            legacy = root / "data"
            target = root / "user-data"
            legacy.mkdir()

            source_database = legacy / "workspace.sqlite3"
            connection = sqlite3.connect(source_database)
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("CREATE TABLE saved_items (value TEXT NOT NULL)")
            connection.execute("INSERT INTO saved_items VALUES ('committed WAL value')")
            connection.commit()
            self.assertTrue(Path(f"{source_database}-wal").exists())

            source_config = legacy / "mcp_servers.json"
            source_config.write_text('{"schema_version":1,"servers":[]}\n', encoding="utf-8")

            migrated = migrate_legacy_workspace_data(legacy, target)
            connection.close()

            self.assertEqual(
                migrated,
                ["workspace.sqlite3", "mcp_servers.json"],
            )
            migrated_connection = sqlite3.connect(target / "workspace.sqlite3")
            try:
                value = migrated_connection.execute(
                    "SELECT value FROM saved_items"
                ).fetchone()[0]
            finally:
                migrated_connection.close()
            self.assertEqual(value, "committed WAL value")
            self.assertEqual(
                (target / "mcp_servers.json").read_text(encoding="utf-8"),
                '{"schema_version":1,"servers":[]}\n',
            )
            self.assertTrue(source_database.exists())
            self.assertTrue(source_config.exists())

            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE((target / "workspace.sqlite3").stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE((target / "mcp_servers.json").stat().st_mode), 0o600)

            connection.close()

    def test_existing_destination_data_is_never_overwritten(self):
        with tempfile.TemporaryDirectory(prefix="workspace-path-existing-") as folder:
            root = Path(folder)
            legacy = root / "data"
            target = root / "user-data"
            legacy.mkdir()
            target.mkdir()

            legacy_connection = sqlite3.connect(legacy / "workspace.sqlite3")
            legacy_connection.execute("CREATE TABLE legacy_value (value TEXT)")
            legacy_connection.execute("INSERT INTO legacy_value VALUES ('old')")
            legacy_connection.commit()
            legacy_connection.close()

            current_connection = sqlite3.connect(target / "workspace.sqlite3")
            current_connection.execute("CREATE TABLE current_value (value TEXT)")
            current_connection.execute("INSERT INTO current_value VALUES ('keep')")
            current_connection.commit()
            current_connection.close()

            (legacy / "mcp_servers.json").write_text('{"servers":[]}\n', encoding="utf-8")
            (target / "mcp_servers.json").write_text('{"servers":[{"id":"current"}]}\n', encoding="utf-8")

            migrated = migrate_legacy_workspace_data(legacy, target)

            self.assertEqual(migrated, [])
            verification_connection = sqlite3.connect(target / "workspace.sqlite3")
            try:
                self.assertEqual(
                    verification_connection.execute(
                        "SELECT value FROM current_value"
                    ).fetchone()[0],
                    "keep",
                )
            finally:
                verification_connection.close()
            self.assertIn('"current"', (target / "mcp_servers.json").read_text(encoding="utf-8"))

    def test_explicit_path_overrides_skip_their_legacy_migrations(self):
        with tempfile.TemporaryDirectory(prefix="workspace-path-overrides-") as folder:
            root = Path(folder)
            legacy = root / "data"
            target = root / "user-data"
            legacy.mkdir()
            (legacy / "workspace.sqlite3").touch()
            (legacy / "mcp_servers.json").write_text('{"servers":[]}\n', encoding="utf-8")

            migrated = migrate_legacy_workspace_data(
                legacy,
                target,
                migrate_database=False,
                migrate_mcp_config=False,
            )

            self.assertEqual(migrated, [])
            self.assertFalse((target / "workspace.sqlite3").exists())
            self.assertFalse((target / "mcp_servers.json").exists())

    def test_rejects_symlinked_legacy_data_directory(self):
        with tempfile.TemporaryDirectory(prefix="workspace-path-symlink-") as folder:
            root = Path(folder)
            actual = root / "actual"
            actual.mkdir()
            link = root / "data-link"
            try:
                link.symlink_to(actual, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("This platform does not permit creating directory symlinks.")

            with self.assertRaisesRegex(WorkspaceDataMigrationError, "real directory"):
                migrate_legacy_workspace_data(link, root / "user-data")


if __name__ == "__main__":
    unittest.main()
