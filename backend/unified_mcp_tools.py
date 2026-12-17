"""Controls and dashboard bridge for the user's Unified MCP installation."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import uuid
from pathlib import Path
from typing import Any, Mapping

UNIFIED_MCP_PACKAGE_NAME = "unified-local-ai-mcp"
MAX_SETTINGS_BYTES = 64 * 1024

MEMORY_BRIDGE_SCRIPT = r'''
import path from 'node:path';
import { existsSync, lstatSync, rmSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

function deleteMemoryFileCompat(store, fileName) {
  if (typeof store.deleteMemoryFile === 'function') return store.deleteMemoryFile(fileName);

  // Older Unified MCP branches lack this export. Reuse the store's own
  // filename/path/database guards and retain protection for default profiles.
  for (const method of [
    'validateMemoryFileName', 'resolveMemoryFile', 'openMemoryDatabase',
    'readSettings', 'writeSettings',
  ]) {
    if (typeof store[method] !== 'function') {
      throw new Error('This Unified MCP version cannot safely delete memory files. Update its memory store and try again.');
    }
  }
  if (!Array.isArray(store.DEFAULT_MEMORY_FILES) || !store.DEFAULT_MEMORY_FILES.length) {
    throw new Error('This Unified MCP version cannot verify protected default memory files.');
  }

  const safeName = store.validateMemoryFileName(fileName);
  if (store.DEFAULT_MEMORY_FILES.some((item) =>
    String(item.fileName || '').toLowerCase() === safeName.toLowerCase()
  )) {
    throw new Error('The three default memory files cannot be deleted.');
  }
  const targetPath = store.resolveMemoryFile(safeName);
  if (!existsSync(targetPath)) throw new Error('That memory file does not exist. Refresh and try again.');

  const database = store.openMemoryDatabase(targetPath);
  database.close();

  const filesToRemove = [];
  for (const suffix of ['', '-wal', '-shm', '-journal']) {
    const candidate = targetPath + suffix;
    try {
      const info = lstatSync(candidate);
      if (info.isSymbolicLink() || !info.isFile()) {
        throw new Error('Memory database and sidecar files must be regular files, not symbolic links.');
      }
      filesToRemove.push(candidate);
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
    }
  }
  for (const candidate of filesToRemove) rmSync(candidate);

  const currentActiveMemoryFile = store.readSettings().activeMemoryFile;
  const fallbackFile = store.DEFAULT_MEMORY_FILES[0].fileName;
  const activeMemoryFile = currentActiveMemoryFile === safeName ? fallbackFile : currentActiveMemoryFile;
  if (activeMemoryFile !== currentActiveMemoryFile) store.writeSettings({ activeMemoryFile });
  return { deleted: true, fileName: safeName, activeMemoryFile };
}

async function readInput() {
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  const raw = Buffer.concat(chunks).toString('utf8').trim();
  return raw ? JSON.parse(raw) : {};
}
async function main() {
  const [storePath, action] = process.argv.slice(1);
  if (!storePath || !action) throw new Error('Memory bridge arguments are incomplete.');
  const payload = await readInput();
  const store = await import(pathToFileURL(path.resolve(storePath)).href);
  let result;
  switch (action) {
    case 'state': result = store.initializeAndGetState(); break;
    case 'memories': result = { fileName: payload.fileName, memories: store.listMemories(payload.fileName) }; break;
    case 'active': result = store.setActiveMemoryFile(payload.fileName); break;
    case 'create_file': result = store.createMemoryFile(payload.label); break;
    case 'delete_file': result = deleteMemoryFileCompat(store, payload.fileName); break;
    case 'save': result = store.saveMemory(payload); break;
    case 'delete': result = store.deleteMemory(payload.fileName, payload.id); break;
    case 'copy': result = store.copyMemories(payload.sourceFileName, payload.targetFileName, payload.ids); break;
    default: throw new Error('Unsupported memory operation.');
  }
  process.stdout.write(JSON.stringify({ ok: true, result }) + '\n');
}
main().catch((error) => {
  process.stdout.write(JSON.stringify({ ok: false, error: error.message || String(error) }) + '\n');
  process.exitCode = 1;
});
'''


def unified_workspace_location(server: Mapping[str, Any]) -> tuple[Path, Path, dict[str, str]] | None:
    """Locate an actual Unified MCP package from a configured stdio server."""
    if server.get("transport") != "stdio":
        return None
    raw_env = server.get("env", {})
    env = {str(key): str(value) for key, value in raw_env.items()} if isinstance(raw_env, Mapping) else {}
    cwd_value = str(server.get("cwd", "")).strip()
    working_dir = Path(cwd_value).expanduser() if cwd_value else None
    if working_dir and not working_dir.is_absolute():
        working_dir = Path.cwd() / working_dir

    candidates: list[Path] = []
    if working_dir:
        candidates.append(working_dir)
    launch_values = [str(value) for value in (server.get("args", []) or [])]
    launch_values.append(str(server.get("command", "")))
    for value in launch_values:
        if Path(value).name.casefold() != "server.mjs":
            continue
        script = Path(value).expanduser()
        if not script.is_absolute():
            script = (working_dir or Path.cwd()) / script
        candidates.append(script.parent)

    project_dir = None
    for candidate in candidates:
        try:
            possible = candidate.resolve()
            if not possible.is_dir():
                continue
            package_path = possible / "package.json"
            server_path = possible / "server.mjs"
            if package_path.is_symlink() or server_path.is_symlink():
                continue
            package = json.loads(package_path.read_text(encoding="utf-8"))
            if (
                isinstance(package, dict)
                and package.get("name") == UNIFIED_MCP_PACKAGE_NAME
                and server_path.is_file()
            ):
                project_dir = possible
                break
        except (OSError, json.JSONDecodeError):
            continue
    if project_dir is None:
        return None

    def resolve_from_project(value: str) -> Path:
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            candidate = project_dir / candidate
        return Path(os.path.abspath(candidate))

    settings_override = env.get("WORKSPACE_SETTINGS_PATH", "").strip()
    data_override = env.get("UNIFIED_MCP_DATA_DIR", "").strip()
    if settings_override:
        settings_path = resolve_from_project(settings_override)
    elif data_override:
        settings_path = resolve_from_project(data_override) / "workspace-settings.json"
    else:
        settings_path = project_dir / "data" / "workspace-settings.json"
    return project_dir, settings_path, env


def _validate_settings_path(settings_path: Path, *, create_directory: bool = False) -> bool:
    try:
        directory_info = settings_path.parent.lstat()
    except FileNotFoundError:
        if not create_directory:
            return False
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        directory_info = settings_path.parent.lstat()
    if stat.S_ISLNK(directory_info.st_mode) or not stat.S_ISDIR(directory_info.st_mode):
        raise ValueError("Unified MCP settings directory must be a real directory.")
    try:
        file_info = settings_path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(file_info.st_mode) or not stat.S_ISREG(file_info.st_mode):
        raise ValueError("Unified MCP settings must be a regular file.")
    if file_info.st_size > MAX_SETTINGS_BYTES:
        raise ValueError("Unified MCP workspace settings exceed the 64 KB limit.")
    return True


def _read_settings(location: tuple[Path, Path, dict[str, str]]) -> dict[str, Any]:
    project_dir, settings_path, env = location
    fallback_value = env.get("WORKSPACE_ROOT", "").strip() or str(project_dir)
    fallback_root = Path(fallback_value).expanduser()
    if not fallback_root.is_absolute():
        fallback_root = project_dir / fallback_root
    fallback_root = Path(os.path.abspath(fallback_root))
    exists = _validate_settings_path(settings_path)
    if exists:
        raw = json.loads(settings_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Unified MCP workspace settings must contain a JSON object.")
        settings = dict(raw)
    else:
        settings = {}

    access_mode = settings.get("accessMode", "restricted")
    permission_mode = settings.get("permissionMode", "safe")
    if not isinstance(access_mode, str) or access_mode not in {"restricted", "unrestricted"}:
        raise ValueError("Unified MCP has an invalid access mode.")
    if not isinstance(permission_mode, str) or permission_mode not in {"safe", "operator"}:
        raise ValueError("Unified MCP has an invalid permission mode.")

    settings.setdefault("schemaVersion", 2)
    settings.setdefault("maxReadLines", 500)
    settings.setdefault("maxReadChars", 32000)
    for key, default, minimum, maximum in (
        ("maxReadLines", 500, 100, 2000),
        ("maxReadChars", 32000, 4000, 120000),
    ):
        value = settings.get(key, default)
        if isinstance(value, bool) or not str(value).isdigit() or not minimum <= int(value) <= maximum:
            raise ValueError(f"Unified MCP {key} must be between {minimum:,} and {maximum:,}.")
        settings[key] = int(value)

    root_value = settings.get("workspaceRoot") or settings.get("allowedRoot") or fallback_root
    workspace_root = Path(str(root_value)).expanduser()
    if not workspace_root.is_absolute():
        workspace_root = project_dir / workspace_root
    workspace_root = Path(os.path.abspath(workspace_root))
    if not workspace_root.is_dir():
        raise ValueError("The configured workspace folder does not exist or is not a directory.")
    settings["workspaceRoot"] = str(workspace_root.resolve())

    allowed_root = None
    if access_mode == "restricted":
        raw_allowed = settings.get("allowedRoot") or str(workspace_root)
        allowed_path = Path(str(raw_allowed)).expanduser()
        if not allowed_path.is_absolute():
            allowed_path = project_dir / allowed_path
        allowed_path = Path(os.path.abspath(allowed_path))
        if not allowed_path.is_dir():
            raise ValueError("The restricted folder does not exist or is not a directory.")
        allowed_root = str(allowed_path.resolve())
        settings["allowedRoot"] = allowed_root
    else:
        settings["allowedRoot"] = None

    return {
        "settings_path": str(settings_path),
        "exists": exists,
        "permission_mode": permission_mode,
        "access_mode": access_mode,
        "allowed_root": allowed_root,
        "workspace_root": str(workspace_root.resolve()),
        "max_read_lines": settings["maxReadLines"],
        "max_read_chars": settings["maxReadChars"],
    }


def workspace_controls(server: Mapping[str, Any]) -> dict[str, Any] | None:
    location = unified_workspace_location(server)
    if location is None:
        return None
    return _read_settings(location)


def _atomic_write_json(path: Path, value: Mapping[str, Any]) -> None:
    _validate_settings_path(path, create_directory=True)
    encoded = (json.dumps(dict(value), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    descriptor = None
    try:
        descriptor = os.open(str(temporary), flags, 0o600 if os.name != "nt" else 0o666)
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = None
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name != "nt":
            os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if descriptor is not None:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)


def save_workspace_controls(server: Mapping[str, Any], payload: Mapping[str, Any]) -> dict[str, Any]:
    location = unified_workspace_location(server)
    if location is None:
        raise ValueError("Workspace controls are available only for Unified MCP servers.")
    project_dir, settings_path, env = location
    current = _read_settings(location)
    permission_mode = payload.get("permission_mode", current["permission_mode"])
    access_mode = payload.get("access_mode", current["access_mode"])
    if not isinstance(permission_mode, str) or permission_mode not in {"safe", "operator"}:
        raise ValueError("Permission mode must be Safe or Operator.")
    if not isinstance(access_mode, str) or access_mode not in {"restricted", "unrestricted"}:
        raise ValueError("Access mode must be Restricted or Unrestricted.")

    raw_root = payload.get("workspace_root", current["workspace_root"])
    if not isinstance(raw_root, str) or not raw_root.strip():
        raise ValueError("Choose a valid workspace folder.")
    root = Path(raw_root).expanduser()
    if not root.is_absolute():
        root = project_dir / root
    root = Path(os.path.abspath(root))
    if not root.is_dir():
        raise ValueError("The workspace folder must already exist.")
    root = root.resolve()

    max_lines = payload.get("max_read_lines", current["max_read_lines"])
    max_chars = payload.get("max_read_chars", current["max_read_chars"])
    for label, value, minimum, maximum in (
        ("Maximum read lines", max_lines, 100, 2000),
        ("Maximum read characters", max_chars, 4000, 120000),
    ):
        if isinstance(value, bool) or not str(value).isdigit() or not minimum <= int(value) <= maximum:
            raise ValueError(f"{label} must be between {minimum:,} and {maximum:,}.")

    settings = {}
    if _validate_settings_path(settings_path):
        loaded = json.loads(settings_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            settings.update(loaded)
    settings.update({
        "schemaVersion": 2,
        "accessMode": access_mode,
        "permissionMode": permission_mode,
        "workspaceRoot": str(root),
        "allowedRoot": str(root) if access_mode == "restricted" else None,
        "maxReadLines": int(max_lines),
        "maxReadChars": int(max_chars),
    })
    _atomic_write_json(settings_path, settings)
    return workspace_controls(server) or {}


def memory_available(server: Mapping[str, Any]) -> bool:
    location = unified_workspace_location(server)
    if location is None:
        return False
    project_dir, _settings_path, _env = location
    store_path = project_dir / "memory-store.mjs"
    try:
        info = store_path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode)


def run_memory(
    server: Mapping[str, Any],
    action: str,
    payload: Mapping[str, Any] | None = None,
    *,
    credential_env: Mapping[str, str] | None = None,
) -> Any:
    location = unified_workspace_location(server)
    if location is None:
        raise ValueError("The selected MCP server is not a supported Unified MCP installation.")
    project_dir, _settings_path, _env = location
    store_path = project_dir / "memory-store.mjs"
    try:
        info = store_path.lstat()
    except OSError as error:
        raise ValueError("Unified MCP memory-store.mjs could not be found.") from error
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError("Unified MCP memory-store.mjs must be a regular file.")

    command = str(server.get("command") or "")
    node = None
    command_path = Path(command).expanduser()
    if command_path.is_absolute() and command_path.is_file() and command_path.name.casefold() in {"node", "node.exe"}:
        node = str(command_path)
    elif Path(command).name.casefold() in {"node", "node.exe"}:
        node = shutil.which(command)
    node = node or shutil.which("node")
    if not node:
        raise ValueError("Node.js is required to manage the Unified MCP memory store.")

    env = os.environ.copy()
    if isinstance(credential_env, Mapping):
        env.update({str(key): str(value) for key, value in credential_env.items()})
    encoded_payload = json.dumps(dict(payload or {}), ensure_ascii=False, allow_nan=False)
    try:
        result = subprocess.run(
            [node, "--input-type=module", "-e", MEMORY_BRIDGE_SCRIPT, str(store_path), action],
            input=encoded_payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(project_dir),
            env=env,
            timeout=30,
            check=False,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f"Unified MCP memory operation failed: {error}") from error

    lines = [line for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        detail = result.stderr.strip()[-1200:] or "The memory store returned no result."
        raise ValueError(detail)
    try:
        response = json.loads(lines[-1])
    except json.JSONDecodeError as error:
        raise ValueError("Unified MCP returned an invalid memory response.") from error
    if not isinstance(response, dict) or response.get("ok") is not True:
        detail = response.get("error") if isinstance(response, dict) else None
        raise ValueError(str(detail or "Unified MCP memory operation failed.")[:1200])
    if result.returncode != 0:
        raise ValueError("Unified MCP memory operation returned an unsuccessful exit status.")
    return response.get("result")
