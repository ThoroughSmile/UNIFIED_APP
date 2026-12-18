"""AI Workspace-owned SQLite memory profiles shared with the Memory MCP."""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import stat
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping


DEFAULT_MEMORY_FILES = (
    {"label": "Save File 1", "fileName": "Save File 1.sqlite"},
    {"label": "Save File 2", "fileName": "Save File 2.sqlite"},
    {"label": "Save File 3", "fileName": "Save File 3.sqlite"},
)
LEGACY_MEMORY_FILES = (
    ("Personal.sqlite", "Save File 1.sqlite"),
    ("Projects.sqlite", "Save File 2.sqlite"),
    ("Reference.sqlite", "Save File 3.sqlite"),
)
VALID_CATEGORIES = {"general", "project", "progress"}
MEMORY_FILENAME_PATTERN = re.compile(r"^[\w .()-]+\.sqlite$", re.UNICODE)


class MemoryStoreError(ValueError):
    """A memory profile or entry could not be safely read or updated."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _legacy_memory_home(server: Mapping[str, Any]) -> Path | None:
    """Resolve the old combined MCP's memory directory without executing its code."""
    if server.get("transport") != "stdio":
        return None
    raw_env = server.get("env", {})
    env = {str(key): str(value) for key, value in raw_env.items()} if isinstance(raw_env, Mapping) else {}
    cwd_value = str(server.get("cwd") or "").strip()
    project_candidates: list[Path] = []
    if cwd_value:
        candidate = Path(cwd_value).expanduser()
        if not candidate.is_absolute():
            candidate = Path.cwd() / candidate
        project_candidates.append(candidate)
    for value in [*(server.get("args", []) or []), str(server.get("command") or "")]:
        script = Path(str(value)).expanduser()
        if script.name.casefold() == "server.mjs":
            if not script.is_absolute():
                script = (project_candidates[0] if project_candidates else Path.cwd()) / script
            project_candidates.append(script.parent)

    project = None
    for candidate in project_candidates:
        try:
            root = candidate.resolve(strict=True)
            if not root.is_dir():
                continue
            package_path = root / "package.json"
            server_path = root / "server.mjs"
            store_path = root / "memory-store.mjs"
            if any(path.is_symlink() for path in (package_path, server_path, store_path)):
                continue
            package = json.loads(package_path.read_text(encoding="utf-8"))
            if (
                isinstance(package, dict)
                and package.get("name") == "unified-local-ai-mcp"
                and server_path.is_file()
                and store_path.is_file()
            ):
                project = root
                break
        except (OSError, json.JSONDecodeError):
            continue
    if project is None:
        return None

    if env.get("MEMORY_HOME", "").strip():
        memory_home = Path(env["MEMORY_HOME"]).expanduser()
        if not memory_home.is_absolute():
            memory_home = project / memory_home
    elif env.get("UNIFIED_MCP_DATA_DIR", "").strip():
        data_directory = Path(env["UNIFIED_MCP_DATA_DIR"]).expanduser()
        if not data_directory.is_absolute():
            data_directory = project / data_directory
        memory_home = data_directory / "memory"
    else:
        memory_home = project / "data" / "memory"
    return memory_home.resolve()


def migrate_legacy_memory_profiles(
    legacy_server: Mapping[str, Any],
    destination_store: "MemoryStore",
) -> dict[str, Any]:
    """Copy legacy Unified MCP profiles with SQLite's online backup API; never overwrite."""
    source_home = _legacy_memory_home(legacy_server)
    if source_home is None:
        return {"migrated": False, "profiles": [], "reason": "legacy_store_not_found"}
    try:
        home_info = source_home.lstat()
    except FileNotFoundError:
        return {"migrated": False, "profiles": [], "reason": "legacy_store_not_found"}
    if stat.S_ISLNK(home_info.st_mode) or not stat.S_ISDIR(home_info.st_mode):
        raise MemoryStoreError("The legacy memory directory must be a real directory, not a symbolic link.")
    source_files_dir = source_home / "MemoryFiles"
    try:
        files_info = source_files_dir.lstat()
    except FileNotFoundError:
        return {"migrated": False, "profiles": [], "reason": "legacy_profiles_not_found"}
    if stat.S_ISLNK(files_info.st_mode) or not stat.S_ISDIR(files_info.st_mode):
        raise MemoryStoreError("The legacy MemoryFiles directory must be a real directory, not a symbolic link.")

    profiles: list[Path] = []
    for entry in sorted(source_files_dir.iterdir(), key=lambda item: item.name.casefold()):
        if entry.suffix.casefold() != ".sqlite":
            continue
        info = entry.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise MemoryStoreError("Legacy memory profile files must be regular files, not symbolic links.")
        destination_store._validate_filename(entry.name)
        profiles.append(entry)

    destination_store._ensure_directories()
    if any(destination_store.files_dir.iterdir()):
        return {"migrated": False, "profiles": [], "reason": "destination_already_contains_data"}
    if not profiles:
        return {"migrated": False, "profiles": [], "reason": "legacy_profiles_empty"}

    destination_files: list[str] = []
    settings_existed_before_migration = destination_store.settings_path.exists()
    try:
        for source in profiles:
            destination = destination_store.files_dir / source.name
            temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.migrate")
            source_connection = None
            destination_connection = None
            try:
                source_uri = source.resolve().as_uri() + "?mode=ro"
                source_connection = sqlite3.connect(source_uri, uri=True, timeout=10)
                destination_connection = sqlite3.connect(temporary, timeout=10)
                source_connection.backup(destination_connection)
                destination_connection.close()
                destination_connection = None
                source_connection.close()
                source_connection = None
                with temporary.open("rb+") as copied:
                    os.fsync(copied.fileno())
                if os.name != "nt":
                    temporary.chmod(0o600)
                os.replace(temporary, destination)
                destination_files.append(source.name)
            except (OSError, sqlite3.Error) as error:
                raise MemoryStoreError(
                    f"Could not safely import legacy memory profile '{source.stem}': {error}"
                ) from error
            finally:
                if destination_connection is not None:
                    destination_connection.close()
                if source_connection is not None:
                    source_connection.close()
                temporary.unlink(missing_ok=True)

        settings_source = source_home / "memory-settings.json"
        try:
            settings_info = settings_source.lstat()
        except FileNotFoundError:
            settings_info = None
        if settings_info is not None:
            if stat.S_ISLNK(settings_info.st_mode) or not stat.S_ISREG(settings_info.st_mode):
                raise MemoryStoreError("The legacy memory settings file must be a regular file, not a symbolic link.")
            if settings_info.st_size > 64 * 1024:
                raise MemoryStoreError("The legacy memory settings file exceeds the 64 KB limit.")
            try:
                raw_settings = json.loads(settings_source.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as error:
                raise MemoryStoreError("The legacy memory settings file could not be read.") from error
            if not isinstance(raw_settings, dict):
                raise MemoryStoreError("The legacy memory settings file must contain a JSON object.")
            active = raw_settings.get("activeMemoryFile")
            if isinstance(active, str):
                active = {
                    "Personal.sqlite": "Save File 1.sqlite",
                    "Projects.sqlite": "Save File 2.sqlite",
                    "Reference.sqlite": "Save File 3.sqlite",
                }.get(active, active)
            if not isinstance(active, str) or active not in destination_files:
                active = next(
                    (item["fileName"] for item in DEFAULT_MEMORY_FILES if item["fileName"] in destination_files),
                    destination_files[0],
                )
        else:
            active = next(
                (item["fileName"] for item in DEFAULT_MEMORY_FILES if item["fileName"] in destination_files),
                destination_files[0],
            )
        if not settings_existed_before_migration:
            destination_store._write_settings({"activeMemoryFile": active})
        return {"migrated": True, "profiles": destination_files, "source": str(source_home)}
    except Exception:
        # The destination was empty before migration; remove only the files
        # created by this attempt so the original source remains untouched and
        # a corrected import can be retried.
        for name in destination_files:
            target = destination_store.files_dir / name
            for suffix in ("", "-wal", "-shm", "-journal"):
                try:
                    Path(str(target) + suffix).unlink(missing_ok=True)
                except OSError:
                    pass
        if not settings_existed_before_migration:
            try:
                destination_store.settings_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


class MemoryStore:
    """Owns the same portable SQLite format used by the standalone Memory MCP."""

    def __init__(self, memory_home: str | Path):
        self.memory_home = Path(memory_home).expanduser()
        self.files_dir = self.memory_home / "MemoryFiles"
        self.settings_path = self.memory_home / "memory-settings.json"

    @staticmethod
    def _real_directory(path: Path, *, create: bool) -> None:
        try:
            info = path.lstat()
        except FileNotFoundError:
            if not create:
                raise MemoryStoreError(f"Memory storage directory does not exist: {path.name}.")
            path.mkdir(parents=True, exist_ok=True)
            info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise MemoryStoreError("Memory storage directories must be real directories, not symbolic links.")
        if os.name != "nt":
            try:
                os.chmod(path, 0o700)
            except OSError:
                pass

    def _ensure_directories(self) -> None:
        self._real_directory(self.memory_home, create=True)
        self._real_directory(self.files_dir, create=True)

    @staticmethod
    def _validate_filename(file_name: Any) -> str:
        if not isinstance(file_name, str) or not file_name.strip():
            raise MemoryStoreError("Choose a memory file.")
        name = file_name.strip()
        if Path(name).name != name or not MEMORY_FILENAME_PATTERN.fullmatch(name):
            raise MemoryStoreError("Memory files must be .sqlite files stored in the MemoryFiles folder.")
        return name

    def _profile_path(self, file_name: Any) -> Path:
        self._ensure_directories()
        safe_name = self._validate_filename(file_name)
        target = self.files_dir / safe_name
        if target.parent.resolve() != self.files_dir.resolve():
            raise MemoryStoreError("The selected memory file is outside the MemoryFiles folder.")
        for suffix in ("", "-wal", "-shm", "-journal"):
            candidate = Path(str(target) + suffix)
            try:
                info = candidate.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise MemoryStoreError("Memory databases and sidecar files must be regular files, not symbolic links.")
        return target

    def _connect(self, file_name: Any) -> sqlite3.Connection:
        target = self._profile_path(file_name)
        try:
            db = sqlite3.connect(str(target), timeout=5.0)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA temp_store=MEMORY")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY,
                    category TEXT NOT NULL CHECK (category IN ('general', 'project', 'progress')),
                    scope TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL COLLATE NOCASE,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual', 'automatic')),
                    UNIQUE (category, scope, title)
                ) STRICT;
                CREATE INDEX IF NOT EXISTS idx_memories_updated ON memories(updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_memories_category ON memories(category, updated_at DESC);
            """)
            if os.name != "nt":
                os.chmod(target, 0o600)
            return db
        except (OSError, sqlite3.Error) as error:
            raise MemoryStoreError(f"Could not open memory profile '{Path(str(file_name)).stem}': {error}") from error

    @contextmanager
    def _database(self, file_name: Any):
        db = self._connect(file_name)
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _settings_object(value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise MemoryStoreError("The memory settings file must contain a JSON object.")
        active = MemoryStore._validate_filename(value.get("activeMemoryFile"))
        legacy_names = {
            "Personal.sqlite": "Save File 1.sqlite",
            "Projects.sqlite": "Save File 2.sqlite",
            "Reference.sqlite": "Save File 3.sqlite",
        }
        active = legacy_names.get(active, active)
        return {"schemaVersion": 3, "activeMemoryFile": active}

    def _read_settings(self) -> dict[str, Any]:
        self._ensure_directories()
        try:
            info = self.settings_path.lstat()
        except FileNotFoundError:
            initial = {"schemaVersion": 3, "activeMemoryFile": DEFAULT_MEMORY_FILES[0]["fileName"]}
            return self._write_settings(initial)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise MemoryStoreError("The memory settings file must be a regular file.")
        if info.st_size > 64 * 1024:
            raise MemoryStoreError("The memory settings file exceeds the 64 KB size limit.")
        try:
            raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise MemoryStoreError("The memory settings file could not be read.") from error
        settings = self._settings_object(raw)
        if raw.get("activeMemoryFile") != settings["activeMemoryFile"]:
            return self._write_settings(settings)
        return settings

    def _write_settings(self, value: Mapping[str, Any]) -> dict[str, Any]:
        self._ensure_directories()
        settings = self._settings_object(dict(value))
        temporary = self.settings_path.with_name(f".{self.settings_path.name}.{uuid.uuid4().hex}.tmp")
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            descriptor = os.open(str(temporary), flags, 0o600 if os.name != "nt" else 0o666)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(settings, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.settings_path)
            return settings
        except OSError as error:
            raise MemoryStoreError("Could not save the active memory profile setting.") from error
        finally:
            temporary.unlink(missing_ok=True)

    def initialize(self) -> dict[str, Any]:
        self._ensure_directories()
        for legacy_name, current_name in LEGACY_MEMORY_FILES:
            legacy = self._profile_path(legacy_name)
            current = self._profile_path(current_name)
            if legacy.exists() and not current.exists():
                legacy.replace(current)
        for profile in DEFAULT_MEMORY_FILES:
            with self._database(profile["fileName"]):
                pass
        settings = self._read_settings()
        if not self._profile_path(settings["activeMemoryFile"]).exists():
            self._write_settings({"activeMemoryFile": DEFAULT_MEMORY_FILES[0]["fileName"]})
        return self.state()

    def state(self) -> dict[str, Any]:
        self._ensure_directories()
        settings = self._read_settings()
        files = []
        for entry in self.files_dir.iterdir():
            if entry.is_symlink() or not entry.is_file() or entry.suffix.casefold() != ".sqlite":
                continue
            file_name = entry.name
            try:
                file_info = entry.stat()
                with self._database(file_name) as db:
                    count = int(db.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"])
            except (OSError, sqlite3.Error) as error:
                raise MemoryStoreError(f"Could not inspect memory profile '{entry.stem}'.") from error
            files.append({
                "fileName": file_name,
                "label": entry.stem,
                "fullPath": str(entry.resolve()),
                "isActive": file_name == settings["activeMemoryFile"],
                "isDefault": any(item["fileName"].casefold() == file_name.casefold() for item in DEFAULT_MEMORY_FILES),
                "memoryCount": count,
                "sizeBytes": file_info.st_size,
                "modifiedAt": datetime.fromtimestamp(file_info.st_mtime, timezone.utc).isoformat(),
            })
        files.sort(key=lambda item: item["label"].casefold())
        return {
            "memoryHome": str(self.memory_home.resolve()),
            "memoryFilesDir": str(self.files_dir.resolve()),
            "created": [],
            "activeMemoryFile": settings["activeMemoryFile"],
            "files": files,
            "searchMode": "SQLite profile search",
            "settingsPath": str(self.settings_path),
        }

    def list_memories(self, file_name: str) -> dict[str, Any]:
        safe = self._validate_filename(file_name)
        try:
            with self._database(safe) as db:
                rows = db.execute("""
                    SELECT id, category, scope, title, content, created_at, updated_at, source
                    FROM memories ORDER BY updated_at DESC, title COLLATE NOCASE
                """).fetchall()
            return {"fileName": safe, "memories": [dict(row) for row in rows]}
        except sqlite3.Error as error:
            raise MemoryStoreError("Could not read the selected memory profile.") from error

    def active_file(self) -> str:
        return self._read_settings()["activeMemoryFile"]

    def set_active(self, file_name: str) -> dict[str, Any]:
        safe = self._validate_filename(file_name)
        if not self._profile_path(safe).is_file():
            raise MemoryStoreError("That memory file does not exist. Refresh and try again.")
        return self._write_settings({"activeMemoryFile": safe})

    def create_file(self, label: str) -> dict[str, Any]:
        if not isinstance(label, str) or not label.strip() or len(label.strip()) > 70:
            raise MemoryStoreError("Memory file name must be between 1 and 70 characters.")
        clean = re.sub(r'[\\\\/:*?"<>|]', " ", label.strip())
        clean = re.sub(r"\s+", " ", clean).rstrip(". ").strip()
        clean = re.sub(r"\.sqlite$", "", clean, flags=re.IGNORECASE)
        if not clean:
            raise MemoryStoreError("Enter a valid memory file name.")
        file_name = self._validate_filename(clean + ".sqlite")
        target = self._profile_path(file_name)
        if target.exists():
            raise MemoryStoreError(f'A memory file named "{file_name}" already exists.')
        with self._database(file_name):
            pass
        return {"fileName": file_name, "fullPath": str(target)}

    def delete_file(self, file_name: str) -> dict[str, Any]:
        safe = self._validate_filename(file_name)
        if any(item["fileName"].casefold() == safe.casefold() for item in DEFAULT_MEMORY_FILES):
            raise MemoryStoreError("The three default memory files cannot be deleted.")
        target = self._profile_path(safe)
        if not target.is_file():
            raise MemoryStoreError("That memory file does not exist. Refresh and try again.")
        with self._database(safe):
            pass
        for suffix in ("", "-wal", "-shm", "-journal"):
            candidate = Path(str(target) + suffix)
            try:
                info = candidate.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise MemoryStoreError("Memory database and sidecar files must be regular files.")
            candidate.unlink()
        current = self.active_file()
        active = DEFAULT_MEMORY_FILES[0]["fileName"] if current == safe else current
        if active != current:
            self._write_settings({"activeMemoryFile": active})
        return {"deleted": True, "fileName": safe, "activeMemoryFile": active}

    def save(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise MemoryStoreError("Memory input must be an object.")
        category = payload.get("category", "general")
        if category not in VALID_CATEGORIES:
            raise MemoryStoreError("Category must be general, project, or progress.")
        scope = payload.get("scope", "")
        if not isinstance(scope, str):
            raise MemoryStoreError("Memory scope must be text.")
        scope = scope.strip()
        if len(scope) > 120:
            raise MemoryStoreError("Memory scope must be 120 characters or fewer.")
        title = payload.get("title")
        content = payload.get("content")
        if not isinstance(title, str) or not title.strip() or len(title.strip()) > 120:
            raise MemoryStoreError("Memory title must be between 1 and 120 characters.")
        if not isinstance(content, str) or not content.strip() or len(content.strip()) > 6000:
            raise MemoryStoreError("Memory content must be between 1 and 6,000 characters.")
        title, content = title.strip(), content.strip()
        file_name = self._validate_filename(payload.get("fileName") or self.active_file())
        source = payload.get("source", "manual")
        if source not in {"manual", "automatic"}:
            source = "manual"
        now = _now()
        try:
            with self._database(file_name) as db:
                memory_id = payload.get("id")
                if memory_id not in (None, ""):
                    try:
                        memory_id = int(memory_id)
                    except (TypeError, ValueError) as error:
                        raise MemoryStoreError("Memory ID must be an integer.") from error
                    result = db.execute("""
                        UPDATE memories SET category=?, scope=?, title=?, content=?, updated_at=?, source=?
                        WHERE id=?
                    """, (category, scope, title, content, now, source, memory_id))
                    if result.rowcount != 1:
                        raise MemoryStoreError("The selected memory no longer exists. Refresh and try again.")
                    return {"saved": "updated", "id": memory_id, "source": source}
                existing = db.execute("""
                    SELECT id FROM memories
                    WHERE category=? AND scope=? AND title=? COLLATE NOCASE
                """, (category, scope, title)).fetchone()
                if existing:
                    db.execute("""
                        UPDATE memories SET content=?, updated_at=?,
                        source=CASE WHEN ?='manual' THEN 'manual' ELSE source END WHERE id=?
                    """, (content, now, source, existing["id"]))
                    return {"saved": "updated", "id": int(existing["id"]), "source": source}
                result = db.execute("""
                    INSERT INTO memories (category, scope, title, content, created_at, updated_at, source)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (category, scope, title, content, now, now, source))
                return {"saved": "created", "id": int(result.lastrowid), "source": source}
        except sqlite3.IntegrityError as error:
            raise MemoryStoreError("A memory with that category, scope, and title already exists.") from error
        except sqlite3.Error as error:
            raise MemoryStoreError("Could not save the memory entry.") from error

    def delete(self, file_name: str, memory_id: Any) -> dict[str, bool]:
        try:
            memory_id = int(memory_id)
        except (TypeError, ValueError) as error:
            raise MemoryStoreError("Memory ID must be an integer.") from error
        with self._database(file_name) as db:
            result = db.execute("DELETE FROM memories WHERE id=?", (memory_id,))
            if result.rowcount != 1:
                raise MemoryStoreError("Memory not found; nothing was deleted.")
        return {"deleted": True}

    def copy(self, source_file: str, target_file: str, ids: Any) -> dict[str, int]:
        source = self._validate_filename(source_file)
        target = self._validate_filename(target_file)
        if source == target:
            raise MemoryStoreError("Choose a different destination memory file.")
        if not isinstance(ids, list) or not 1 <= len(ids) <= 100:
            raise MemoryStoreError("Select between 1 and 100 memories to copy.")
        try:
            with self._database(source) as db:
                placeholders = ",".join("?" for _ in ids)
                rows = db.execute(f"""
                    SELECT category, scope, title, content, created_at, updated_at, source
                    FROM memories WHERE id IN ({placeholders})
                """, [int(value) for value in ids]).fetchall()
            if not rows:
                raise MemoryStoreError("None of the selected memories were found.")
            copied = skipped = 0
            with self._database(target) as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    for row in rows:
                        result = db.execute("""
                            INSERT INTO memories (category, scope, title, content, created_at, updated_at, source)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(category, scope, title) DO NOTHING
                        """, (
                            row["category"], row["scope"], row["title"], row["content"],
                            row["created_at"], _now(), row["source"] or "manual",
                        ))
                        if result.rowcount == 1:
                            copied += 1
                        else:
                            skipped += 1
                    db.commit()
                except Exception:
                    db.rollback()
                    raise
            return {"copied": copied, "skipped": skipped, "total": len(rows)}
        except (sqlite3.Error, TypeError, ValueError) as error:
            if isinstance(error, MemoryStoreError):
                raise
            raise MemoryStoreError("Could not copy the selected memory entries.") from error
