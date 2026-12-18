"""AI Workspace-owned settings contract for the independent Workspace MCP."""
from __future__ import annotations

import json
import os
import stat
import uuid
from pathlib import Path
from typing import Any, Mapping


class WorkspaceMCPIntegrationError(ValueError):
    """Workspace MCP integration settings are unavailable or invalid."""


def _server_id(server: Mapping[str, Any]) -> str:
    raw = server.get("id")
    value = str(raw or "").strip()
    safe = "".join(character for character in value if character.isalnum() or character in "-_")
    if not safe or len(safe) > 64:
        raise WorkspaceMCPIntegrationError("The Workspace MCP server ID is invalid.")
    return safe


def _default_root(server: Mapping[str, Any]) -> Path:
    cwd = str(server.get("cwd") or "").strip()
    root = Path(cwd).expanduser() if cwd else Path.cwd()
    try:
        resolved = root.resolve(strict=True)
    except OSError as error:
        raise WorkspaceMCPIntegrationError("The Workspace MCP project folder could not be found.") from error
    if not resolved.is_dir():
        raise WorkspaceMCPIntegrationError("The Workspace MCP project path is not a folder.")
    return resolved


def workspace_settings_path(
    server: Mapping[str, Any],
    app_data_dir: str | Path,
    *,
    create_directory: bool = False,
) -> Path:
    if server.get("integration_role") != "workspace":
        raise WorkspaceMCPIntegrationError("Workspace controls are available only for the Workspace MCP integration.")
    root = Path(app_data_dir).expanduser()
    directory = root / "mcp-workspace"
    server_directory = directory / _server_id(server)
    for candidate in (directory, server_directory):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            if not create_directory:
                continue
            candidate.mkdir(parents=True, exist_ok=True)
            info = candidate.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise WorkspaceMCPIntegrationError("Workspace MCP settings directories must be real directories.")
    return server_directory / "workspace-settings.json"


def _validate(raw: Any, fallback_root: Path) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise WorkspaceMCPIntegrationError("Workspace MCP settings must contain a JSON object.")
    access_mode = raw.get("accessMode", "restricted")
    permission_mode = raw.get("permissionMode", "safe")
    if access_mode not in {"restricted", "unrestricted"}:
        raise WorkspaceMCPIntegrationError("Workspace access mode must be Restricted or Unrestricted.")
    if permission_mode not in {"safe", "operator"}:
        raise WorkspaceMCPIntegrationError("Workspace permission mode must be Safe or Operator.")
    workspace_root = Path(str(raw.get("workspaceRoot") or fallback_root)).expanduser()
    if not workspace_root.is_absolute():
        workspace_root = fallback_root / workspace_root
    try:
        workspace_root = workspace_root.resolve(strict=True)
    except OSError as error:
        raise WorkspaceMCPIntegrationError("The configured workspace folder does not exist.") from error
    if not workspace_root.is_dir():
        raise WorkspaceMCPIntegrationError("The configured workspace path is not a folder.")
    allowed_root: Path | None = None
    if access_mode == "restricted":
        allowed_root = Path(str(raw.get("allowedRoot") or workspace_root)).expanduser()
        if not allowed_root.is_absolute():
            allowed_root = fallback_root / allowed_root
        try:
            allowed_root = allowed_root.resolve(strict=True)
        except OSError as error:
            raise WorkspaceMCPIntegrationError("The restricted folder does not exist.") from error
        if not allowed_root.is_dir():
            raise WorkspaceMCPIntegrationError("The restricted access path is not a folder.")
    max_lines = raw.get("maxReadLines", 100)
    max_chars = raw.get("maxReadChars", 8000)
    if isinstance(max_lines, bool) or not str(max_lines).isdigit() or not 100 <= int(max_lines) <= 2000:
        raise WorkspaceMCPIntegrationError("Maximum read lines must be between 100 and 2,000.")
    if isinstance(max_chars, bool) or not str(max_chars).isdigit() or not 4000 <= int(max_chars) <= 120000:
        raise WorkspaceMCPIntegrationError("Maximum read characters must be between 4,000 and 120,000.")
    return {
        "schemaVersion": 2,
        "accessMode": access_mode,
        "permissionMode": permission_mode,
        "workspaceRoot": str(workspace_root),
        "allowedRoot": str(allowed_root) if allowed_root else None,
        "maxReadLines": int(max_lines),
        "maxReadChars": int(max_chars),
    }


def _load(
    server: Mapping[str, Any],
    app_data_dir: str | Path,
    *,
    create_directory: bool = False,
) -> tuple[Path, Path, dict[str, Any], bool]:
    path = workspace_settings_path(server, app_data_dir, create_directory=create_directory)
    fallback_root = _default_root(server)
    exists = False
    try:
        info = path.lstat()
    except FileNotFoundError:
        raw = {}
    else:
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise WorkspaceMCPIntegrationError("Workspace MCP settings must be a regular file, not a symbolic link.")
        if info.st_size > 64 * 1024:
            raise WorkspaceMCPIntegrationError("Workspace MCP settings exceed the 64 KB limit.")
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise WorkspaceMCPIntegrationError("Workspace MCP settings could not be read.") from error
        exists = True
    settings = _validate(raw, fallback_root)
    return path, fallback_root, settings, exists


def workspace_controls(
    server: Mapping[str, Any],
    app_data_dir: str | Path,
) -> dict[str, Any] | None:
    if server.get("integration_role") != "workspace":
        return None
    path, _fallback, settings, exists = _load(server, app_data_dir, create_directory=True)
    return {
        "settings_path": str(path),
        "exists": exists,
        "permission_mode": settings["permissionMode"],
        "access_mode": settings["accessMode"],
        "allowed_root": settings["allowedRoot"],
        "workspace_root": settings["workspaceRoot"],
        "max_read_lines": settings["maxReadLines"],
        "max_read_chars": settings["maxReadChars"],
    }


def save_workspace_controls(
    server: Mapping[str, Any],
    payload: Mapping[str, Any],
    app_data_dir: str | Path,
) -> dict[str, Any]:
    if server.get("integration_role") != "workspace":
        raise WorkspaceMCPIntegrationError("Workspace controls are available only for the Workspace MCP integration.")
    if not isinstance(payload, Mapping):
        raise WorkspaceMCPIntegrationError("Workspace controls must be a JSON object.")
    path, fallback_root, current, _exists = _load(server, app_data_dir, create_directory=True)
    permission_mode = payload.get("permission_mode", current["permissionMode"])
    access_mode = payload.get("access_mode", current["accessMode"])
    workspace_root = payload.get("workspace_root", current["workspaceRoot"])
    settings = _validate({
        "schemaVersion": 2,
        "permissionMode": permission_mode,
        "accessMode": access_mode,
        "workspaceRoot": workspace_root,
        "allowedRoot": workspace_root if access_mode == "restricted" else None,
        "maxReadLines": payload.get("max_read_lines", current["maxReadLines"]),
        "maxReadChars": payload.get("max_read_chars", current["maxReadChars"]),
    }, fallback_root)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        descriptor = os.open(
            str(temporary),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600 if os.name != "nt" else 0o666,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(settings, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except OSError as error:
        raise WorkspaceMCPIntegrationError("Could not save Workspace MCP settings.") from error
    finally:
        temporary.unlink(missing_ok=True)
    controls = workspace_controls(server, app_data_dir)
    if controls is None:
        raise WorkspaceMCPIntegrationError("Workspace MCP controls could not be reloaded.")
    return controls
