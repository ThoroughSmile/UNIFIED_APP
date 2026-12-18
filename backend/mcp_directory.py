"""Detect a runnable local MCP server from a user-selected project folder."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any


class MCPDirectoryError(ValueError):
    """A selected directory is not a supported local MCP server project."""


def _internal_file(root: Path, relative: Any) -> Path | None:
    if not isinstance(relative, str) or not relative.strip():
        return None
    candidate = (root / relative).resolve()
    if not candidate.is_relative_to(root) or not candidate.is_file():
        return None
    return candidate


def _python_executable(root: Path) -> str:
    names = (
        (".venv/Scripts/python.exe", "venv/Scripts/python.exe", "Scripts/python.exe")
        if os.name == "nt"
        else (".venv/bin/python", "venv/bin/python", "bin/python")
    )
    for name in names:
        candidate = _internal_file(root, name)
        if candidate is not None:
            return str(candidate)
    for name in (("python.exe", "python") if os.name == "nt" else ("python3", "python")):
        candidate = shutil.which(name)
        if candidate:
            return candidate
    raise MCPDirectoryError("Python is required to run this server. Install Python or add a .venv folder to the selected project.")


def discover_mcp_server_directory(selected_path: str) -> dict[str, Any]:
    """Build a local server definition without executing files in the selected folder."""
    if not isinstance(selected_path, str) or not selected_path.strip():
        raise MCPDirectoryError("Choose a folder containing an MCP server.")
    try:
        root = Path(selected_path).expanduser().resolve(strict=True)
    except OSError as error:
        raise MCPDirectoryError("The selected MCP server folder could not be found.") from error
    if not root.is_dir():
        raise MCPDirectoryError("Select a folder, not a file.")

    command: str | None = None
    args: list[str] = []
    integration_role: str | None = None

    package_path = root / "package.json"
    if package_path.is_file():
        try:
            package = json.loads(package_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise MCPDirectoryError("The selected folder contains an unreadable package.json file.") from error
        if not isinstance(package, dict):
            raise MCPDirectoryError("The selected folder's package.json file is invalid.")
        workspace_metadata = package.get("aiWorkspace")
        if isinstance(workspace_metadata, dict):
            role = workspace_metadata.get("integration")
            if role in {"memory", "workspace"}:
                integration_role = role

        scripts = package.get("scripts")
        start_script = scripts.get("start") if isinstance(scripts, dict) else None
        npm = shutil.which("npm") or shutil.which("npm.cmd")
        if isinstance(start_script, str) and start_script.strip():
            if not npm:
                raise MCPDirectoryError("Node.js and npm must be installed to run this MCP server.")
            command = npm
            args = ["run", "start"]
        else:
            entry = package.get("bin") or package.get("main")
            if isinstance(entry, dict):
                entry = next(iter(entry.values()), None)
            script = _internal_file(root, entry)
            if script is None:
                for candidate in (
                    "dist/index.js", "build/index.js", "index.js",
                    "dist/index.mjs", "build/index.mjs", "index.mjs",
                    "server.js", "dist/server.js", "build/server.js",
                    "server.mjs", "dist/server.mjs", "build/server.mjs",
                    "index.cjs", "server.cjs",
                ):
                    script = _internal_file(root, candidate)
                    if script is not None:
                        break
            node = shutil.which("node") or shutil.which("node.exe")
            if script is not None and node:
                command = node
                args = [str(script)]
            elif script is not None:
                raise MCPDirectoryError("Node.js must be installed to run this MCP server.")
            else:
                raise MCPDirectoryError(
                    "Workspace could not find a start script or entry file in this MCP server folder."
                )

    if command is None:
        script = None
        for candidate in ("mcp_server.py", "server.py", "main.py", "src/server.py", "src/main.py"):
            script = _internal_file(root, candidate)
            if script is not None:
                break
        if script is not None:
            command = _python_executable(root)
            args = [str(script)]

    if command is None:
        raise MCPDirectoryError(
            "Workspace could not identify how to start this folder. Select a Python or Node.js MCP server project."
        )

    definition = {
        "name": root.name[:100] or "Local MCP server",
        "transport": "stdio",
        "enabled": True,
        "command": command,
        "args": args,
        "cwd": str(root),
    }
    if integration_role is not None:
        definition["integration_role"] = integration_role
    return definition
