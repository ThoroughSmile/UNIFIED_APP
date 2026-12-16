"""Platform-aware paths and safe migration for persistent Workspace data."""
from __future__ import annotations

import os
import sqlite3
import stat
import sys
import uuid
from pathlib import Path
from typing import Mapping


APP_DIRECTORY_NAME = "Local AI Workspace"
LINUX_DIRECTORY_NAME = "local-ai-workspace"
DATABASE_FILENAME = "workspace.sqlite3"
MCP_CONFIG_FILENAME = "mcp_servers.json"
MAX_MCP_CONFIG_BYTES = 4 * 1024 * 1024
SQLITE_SIDECARS = ("-wal", "-shm", "-journal")


class WorkspaceDataMigrationError(RuntimeError):
    """Legacy Workspace data could not be migrated safely."""


def resolve_workspace_data_directory(
    *,
    system: str | None = None,
    environ: Mapping[str, str] | None = None,
    home: str | Path | None = None,
) -> Path:
    """Return the current user's conventional application-data directory."""
    current_system = system or sys.platform
    variables = os.environ if environ is None else environ
    home_path = Path(home).expanduser() if home is not None else Path.home()

    if current_system in {"win32", "cygwin", "windows"}:
        local_app_data = variables.get("LOCALAPPDATA", "")
        root = Path(local_app_data).expanduser() if local_app_data else home_path / "AppData" / "Local"
        if not root.is_absolute():
            root = home_path / "AppData" / "Local"
        return root / APP_DIRECTORY_NAME

    if current_system in {"darwin", "mac", "macos"}:
        return home_path / "Library" / "Application Support" / APP_DIRECTORY_NAME

    xdg_data_home = variables.get("XDG_DATA_HOME", "")
    xdg_path = Path(xdg_data_home).expanduser() if xdg_data_home else None
    if xdg_path is not None and xdg_path.is_absolute():
        return xdg_path / LINUX_DIRECTORY_NAME
    return home_path / ".local" / "share" / LINUX_DIRECTORY_NAME


def ensure_workspace_data_directory(directory: str | Path) -> Path:
    """Create the app data directory and keep it private on POSIX systems."""
    path = Path(directory).expanduser()
    try:
        info = path.lstat()
    except FileNotFoundError:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            info = path.lstat()
        except OSError as error:
            raise WorkspaceDataMigrationError(
                f"Could not inspect the Workspace data directory: {error}"
            ) from error
    except OSError as error:
        raise WorkspaceDataMigrationError(
            f"Could not inspect the Workspace data directory: {error}"
        ) from error

    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise WorkspaceDataMigrationError(
            "The Workspace data directory must be a real directory, not a symbolic link."
        )
    if os.name != "nt":
        try:
            path.chmod(0o700)
        except OSError as error:
            raise WorkspaceDataMigrationError(
                f"Could not restrict Workspace data directory permissions: {error}"
            ) from error
    return path


def _lstat_if_present(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise WorkspaceDataMigrationError(f"Could not inspect {path.name}: {error}") from error


def _require_regular_file(path: Path, label: str) -> os.stat_result:
    info = _lstat_if_present(path)
    if info is None:
        raise WorkspaceDataMigrationError(f"The legacy {label} file is missing.")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise WorkspaceDataMigrationError(
            f"The legacy {label} path must be a regular file, not a symbolic link."
        )
    return info


def _fsync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    descriptor = None
    try:
        descriptor = os.open(str(directory), os.O_RDONLY)
        os.fsync(descriptor)
    except OSError:
        # The file itself was fsynced; some POSIX filesystems do not support
        # opening directories for fsync.
        pass
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _migrate_sqlite_database(legacy_directory: Path, target_directory: Path) -> bool:
    source = legacy_directory / DATABASE_FILENAME
    destination = target_directory / DATABASE_FILENAME
    source_info = _lstat_if_present(source)
    if source_info is None:
        return False
    if stat.S_ISLNK(source_info.st_mode) or not stat.S_ISREG(source_info.st_mode):
        raise WorkspaceDataMigrationError(
            "The legacy Workspace database must be a regular file, not a symbolic link."
        )

    destination_group = [
        destination,
        *(Path(f"{destination}{suffix}") for suffix in SQLITE_SIDECARS),
    ]
    existing = [_lstat_if_present(path) for path in destination_group]
    for path, info in zip(destination_group, existing):
        if info is not None and (stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode)):
            raise WorkspaceDataMigrationError(
                f"The destination database path {path.name} must be a regular file."
            )
    if any(info is not None for info in existing):
        return False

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

        with temporary.open("rb") as migrated_file:
            os.fsync(migrated_file.fileno())
        if os.name != "nt":
            temporary.chmod(0o600)
        os.replace(temporary, destination)
        _fsync_directory(target_directory)
        return True
    except (OSError, sqlite3.Error) as error:
        raise WorkspaceDataMigrationError(
            f"Could not safely copy the existing Workspace database: {error}"
        ) from error
    finally:
        if destination_connection is not None:
            destination_connection.close()
        if source_connection is not None:
            source_connection.close()
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _migrate_mcp_config(legacy_directory: Path, target_directory: Path) -> bool:
    source = legacy_directory / MCP_CONFIG_FILENAME
    destination = target_directory / MCP_CONFIG_FILENAME
    source_info = _lstat_if_present(source)
    if source_info is None:
        return False
    if stat.S_ISLNK(source_info.st_mode) or not stat.S_ISREG(source_info.st_mode):
        raise WorkspaceDataMigrationError(
            "The legacy MCP configuration must be a regular file, not a symbolic link."
        )
    if source_info.st_size > MAX_MCP_CONFIG_BYTES:
        raise WorkspaceDataMigrationError(
            "The legacy MCP configuration exceeds the 4 MiB safety limit."
        )

    destination_info = _lstat_if_present(destination)
    if destination_info is not None:
        if stat.S_ISLNK(destination_info.st_mode) or not stat.S_ISREG(destination_info.st_mode):
            raise WorkspaceDataMigrationError(
                "The destination MCP configuration path must be a regular file."
            )
        return False

    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.migrate")
    source_descriptor = None
    target_descriptor = None
    try:
        source_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        source_descriptor = os.open(str(source), source_flags)
        opened_info = os.fstat(source_descriptor)
        if not stat.S_ISREG(opened_info.st_mode):
            raise WorkspaceDataMigrationError(
                "The legacy MCP configuration must be a regular file."
            )
        if opened_info.st_size > MAX_MCP_CONFIG_BYTES:
            raise WorkspaceDataMigrationError(
                "The legacy MCP configuration exceeds the 4 MiB safety limit."
            )

        target_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        target_descriptor = os.open(str(temporary), target_flags, 0o600)
        total = 0
        while True:
            chunk = os.read(source_descriptor, 64 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_MCP_CONFIG_BYTES:
                raise WorkspaceDataMigrationError(
                    "The legacy MCP configuration exceeds the 4 MiB safety limit."
                )
            view = memoryview(chunk)
            while view:
                written = os.write(target_descriptor, view)
                view = view[written:]
        os.fsync(target_descriptor)
        os.close(target_descriptor)
        target_descriptor = None
        os.close(source_descriptor)
        source_descriptor = None

        os.replace(temporary, destination)
        _fsync_directory(target_directory)
        return True
    except WorkspaceDataMigrationError:
        raise
    except OSError as error:
        raise WorkspaceDataMigrationError(
            f"Could not safely copy the existing MCP configuration: {error}"
        ) from error
    finally:
        if target_descriptor is not None:
            os.close(target_descriptor)
        if source_descriptor is not None:
            os.close(source_descriptor)
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def migrate_legacy_workspace_data(
    legacy_directory: str | Path,
    target_directory: str | Path,
    *,
    migrate_database: bool = True,
    migrate_mcp_config: bool = True,
) -> list[str]:
    """Copy legacy repo-local data once, without deleting or overwriting user data.

    The SQLite backup API reads the database and any committed WAL state as one
    consistent snapshot. The original legacy files are intentionally retained.
    """
    target = ensure_workspace_data_directory(target_directory)
    legacy = Path(legacy_directory).expanduser()
    legacy_info = _lstat_if_present(legacy)
    if legacy_info is None:
        return []
    if stat.S_ISLNK(legacy_info.st_mode) or not stat.S_ISDIR(legacy_info.st_mode):
        raise WorkspaceDataMigrationError(
            "The legacy Workspace data path must be a real directory, not a symbolic link."
        )

    migrated: list[str] = []
    if migrate_database and _migrate_sqlite_database(legacy, target):
        migrated.append(DATABASE_FILENAME)
    if migrate_mcp_config and _migrate_mcp_config(legacy, target):
        migrated.append(MCP_CONFIG_FILENAME)
    return migrated
