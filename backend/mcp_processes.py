"""Bounded lifecycle management for trusted local stdio MCP processes.

This module starts and stops child processes only. It does not speak MCP,
discover tools, enforce per-tool policy, or expose a network/API entry point.
Callers must pass a validated server definition and credentials resolved from
the operating-system credential store.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import threading
from collections import deque
from collections.abc import Mapping
from pathlib import Path
from typing import Any


MAX_ARGUMENTS = 100
MAX_ARGUMENT_LENGTH = 2_048
MAX_ENV_ENTRIES = 256
MAX_ENV_VALUE_LENGTH = 8_192
_ENV_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class MCPProcessError(RuntimeError):
    """A configured local MCP process could not be started or supervised."""


def build_process_args(
    argv: list[str],
    *,
    platform: str | None = None,
    comspec: str | None = None,
) -> list[str] | str:
    """Wrap Windows batch files through cmd.exe without enabling shell=True."""
    current_platform = platform or os.name
    if (
        current_platform != "nt"
        or not argv
        or Path(argv[0]).suffix.lower() not in {".cmd", ".bat"}
    ):
        return argv

    command_processor = comspec or os.environ.get("COMSPEC", "cmd.exe")
    command = subprocess.list2cmdline(argv)
    return f'"{command_processor}" /d /s /c "{command}"'


def build_process_creation_flags(
    *,
    platform: str | None = None,
    no_window_flag: int | None = None,
    new_group_flag: int | None = None,
) -> int:
    """Keep Windows console-based MCP children hidden while preserving tree control."""
    current_platform = platform or os.name
    if current_platform != "nt":
        return 0
    no_window = (
        no_window_flag
        if no_window_flag is not None
        else getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    )
    new_group = (
        new_group_flag
        if new_group_flag is not None
        else getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    )
    return no_window | new_group


_NODE_DEPENDENCY_INSTALL_LOCK = threading.Lock()
_NODE_DEPENDENCY_INSTALL_TIMEOUT_SECONDS = 300
_NODE_COMMAND_NAMES = {"node", "node.exe", "npm", "npm.cmd", "npm.exe", "npx", "npx.cmd"}


def _ensure_node_dependencies(command: str, cwd: str | None) -> None:
    """Install a selected Node MCP project's dependencies once before launch."""
    command_name = command.replace("\\", "/").rsplit("/", 1)[-1].casefold()
    if not cwd or command_name not in _NODE_COMMAND_NAMES:
        return

    project_root = Path(cwd)
    package_file = project_root / "package.json"
    if not package_file.is_file():
        return
    try:
        package = json.loads(package_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(package, Mapping):
        return
    dependency_groups = (
        package.get("dependencies"),
        package.get("devDependencies"),
        package.get("optionalDependencies"),
    )
    if not any(isinstance(group, Mapping) and group for group in dependency_groups):
        return

    node_modules = project_root / "node_modules"
    if node_modules.is_dir():
        return

    # Only the first connector needs to install. Other server starts are not
    # blocked by this lock while npm is running.
    with _NODE_DEPENDENCY_INSTALL_LOCK:
        if node_modules.is_dir():
            return

        npm = shutil.which("npm") or shutil.which("npm.cmd")
        if not npm:
            raise MCPProcessError(
                "Node.js dependencies are missing. Install Node.js with npm, then reconnect this MCP server."
            )

        lock_file = project_root / "package-lock.json"
        shrinkwrap_file = project_root / "npm-shrinkwrap.json"
        operation = "ci" if lock_file.is_file() or shrinkwrap_file.is_file() else "install"
        install_args = [npm, operation, "--no-audit", "--no-fund"]
        try:
            result = subprocess.run(
                build_process_args(install_args),
                cwd=str(project_root),
                env=os.environ.copy(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_NODE_DEPENDENCY_INSTALL_TIMEOUT_SECONDS,
                check=False,
                shell=False,
                creationflags=build_process_creation_flags(),
            )
        except subprocess.TimeoutExpired as error:
            raise MCPProcessError(
                "Automatic Node.js dependency setup timed out after "
                f"{_NODE_DEPENDENCY_INSTALL_TIMEOUT_SECONDS} seconds. Check the MCP project and reconnect."
            ) from error
        except (OSError, ValueError) as error:
            raise MCPProcessError(
                "Workspace could not run npm to install this MCP server's dependencies."
            ) from error

        if result.returncode != 0:
            output = "\n".join(
                line for line in (result.stderr + "\n" + result.stdout).splitlines()
                if line.strip()
            )
            detail = "\n".join(output.splitlines()[-8:])
            detail = _redact_diagnostic(detail, set())[-1_200:]
            suffix = f"\n{detail}" if detail else ""
            raise MCPProcessError(
                f"Automatic Node.js dependency setup failed (npm {operation}, "
                f"exit code {result.returncode}).{suffix}"
            )


def _redact_diagnostic(value: str, secrets: set[str]) -> str:
    result = str(value)
    for secret in sorted((item for item in secrets if item), key=len, reverse=True):
        result = result.replace(secret, "[REDACTED]")

    patterns = (
        (r"(?i)\bBearer\s+[^\s\"',;]+", "Bearer [REDACTED]"),
        (
            r"(?i)\b(authorization|proxy-authorization|x-api-key|cookie|set-cookie|api[_-]?key|api[_-]?token|access[_-]?token|refresh[_-]?token|client[_-]?secret|token|password|passwd|secret)(\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;&}]+)",
            r"\1\2[REDACTED]",
        ),
    )
    for pattern, replacement in patterns:
        result = re.sub(pattern, replacement, result)
    return result


class ManagedMCPProcess:
    """One supervised child process; stdout stays available for the MCP protocol."""

    def __init__(
        self,
        server_id: str,
        command_name: str,
        process: subprocess.Popen[str],
        secrets: set[str],
        *,
        max_stderr_lines: int,
        max_stderr_line_chars: int,
    ):
        self.server_id = server_id
        self.command_name = command_name
        self.process = process
        self._secrets = set(secrets)
        self._stderr_lines: deque[str] = deque(maxlen=max_stderr_lines)
        self._stderr_lock = threading.Lock()
        self._max_stderr_line_chars = max_stderr_line_chars
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr,
            name=f"mcp-stderr-{server_id[:32]}",
            daemon=True,
        )
        self._stderr_thread.start()

    @property
    def pid(self) -> int:
        return self.process.pid

    @property
    def is_running(self) -> bool:
        return self.process.poll() is None

    @property
    def return_code(self) -> int | None:
        return self.process.poll()

    def _drain_stderr(self) -> None:
        stream = self.process.stderr
        if stream is None:
            return
        try:
            for raw_line in stream:
                line = raw_line.rstrip("\r\n")
                if not line:
                    continue
                safe_line = _redact_diagnostic(line, self._secrets)
                with self._stderr_lock:
                    self._stderr_lines.append(safe_line[: self._max_stderr_line_chars])
        except (OSError, ValueError):
            # Closing a process pipe during shutdown is expected.
            return

    def diagnostics(self) -> list[str]:
        """Return a bounded, redacted copy of recent stderr lines."""
        with self._stderr_lock:
            return list(self._stderr_lines)

    def stop(
        self,
        *,
        graceful_timeout: float = 1.0,
        terminate_timeout: float = 1.0,
    ) -> int | None:
        """Close stdin, wait, then terminate/kill the child (and its process group)."""
        process = self.process
        try:
            if process.poll() is None:
                try:
                    if process.stdin and not process.stdin.closed:
                        process.stdin.close()
                except (BrokenPipeError, OSError, ValueError):
                    pass

                try:
                    process.wait(timeout=max(0.0, graceful_timeout))
                except subprocess.TimeoutExpired:
                    self._terminate_process_tree(process, terminate_timeout)

            return process.poll()
        finally:
            if self._stderr_thread.is_alive():
                self._stderr_thread.join(timeout=max(0.1, terminate_timeout))
            for stream in (process.stdin, process.stdout, process.stderr):
                try:
                    if stream and not stream.closed:
                        stream.close()
                except (OSError, ValueError):
                    pass

    @staticmethod
    def _terminate_process_tree(
        process: subprocess.Popen[str],
        timeout: float,
    ) -> None:
        if process.poll() is not None:
            return

        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=max(1.0, timeout),
                    creationflags=build_process_creation_flags(),
                )
            except (OSError, subprocess.SubprocessError):
                try:
                    process.terminate()
                except OSError:
                    pass
        else:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    process.terminate()
                except OSError:
                    pass

        try:
            process.wait(timeout=max(0.1, timeout))
            return
        except subprocess.TimeoutExpired:
            pass

        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=max(1.0, timeout),
                    creationflags=build_process_creation_flags(),
                )
            except (OSError, subprocess.SubprocessError):
                pass
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass

        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
        try:
            process.wait(timeout=max(0.1, timeout))
        except subprocess.TimeoutExpired as error:
            raise MCPProcessError(
                f"The MCP process '{process.args[0] if isinstance(process.args, list) else 'configured command'}' "
                "could not be stopped."
            ) from error


class MCPProcessSupervisor:
    """Own start/stop state for configured stdio MCP children."""

    def __init__(
        self,
        *,
        app_data_dir: str | Path | None = None,
        max_stderr_lines: int = 40,
        max_stderr_line_chars: int = 1_000,
    ):
        if max_stderr_lines < 1 or max_stderr_line_chars < 1:
            raise ValueError("MCP process diagnostic bounds must be positive.")
        self.app_data_dir = Path(app_data_dir).expanduser().resolve() if app_data_dir is not None else None
        self.max_stderr_lines = max_stderr_lines
        self.max_stderr_line_chars = max_stderr_line_chars
        self._processes: dict[str, ManagedMCPProcess] = {}
        self._lock = threading.RLock()

    @staticmethod
    def _prepare_launch(
        server: Mapping[str, Any],
        credentials: Mapping[str, Any] | None,
    ) -> tuple[str, str, list[str], dict[str, str], str | None, set[str]]:
        if not isinstance(server, Mapping):
            raise MCPProcessError("The configured MCP server record is unavailable.")
        server_id = server.get("id")
        if not isinstance(server_id, str) or not server_id.strip():
            raise MCPProcessError("The configured MCP server ID is invalid.")
        if server.get("transport") != "stdio":
            raise MCPProcessError("Only local stdio MCP servers can be started as child processes.")
        if server.get("enabled") is not True:
            raise MCPProcessError("The MCP server is disabled or its enabled flag is invalid.")

        command = server.get("command")
        if not isinstance(command, str) or not command.strip() or len(command) > 500:
            raise MCPProcessError("The configured MCP command is missing or invalid.")

        raw_args = server.get("args", [])
        if (
            not isinstance(raw_args, list)
            or len(raw_args) > MAX_ARGUMENTS
            or any(
                not isinstance(argument, str)
                or "\x00" in argument
                or len(argument) > MAX_ARGUMENT_LENGTH
                for argument in raw_args
            )
        ):
            raise MCPProcessError("The configured MCP arguments are invalid.")

        cwd_value = server.get("cwd", "")
        if not isinstance(cwd_value, str):
            raise MCPProcessError("The configured MCP working directory is invalid.")
        cwd = cwd_value.strip() or None
        if cwd:
            working_directory = Path(cwd).expanduser()
            if not working_directory.is_dir():
                raise MCPProcessError("The configured MCP working directory does not exist.")
            cwd = str(working_directory.resolve())

        credential_map: Mapping[str, Any] = {}
        if credentials is not None:
            if not isinstance(credentials, Mapping):
                raise MCPProcessError("Resolved MCP credentials are invalid.")
            raw_env = credentials.get("env", {})
            if not isinstance(raw_env, Mapping):
                raise MCPProcessError("Resolved MCP environment credentials are invalid.")
            credential_map = raw_env

        if len(credential_map) > MAX_ENV_ENTRIES:
            raise MCPProcessError("The resolved MCP environment contains too many entries.")

        environment_values: dict[str, str] = {}
        secrets: set[str] = set()
        for key, value in credential_map.items():
            if (
                not isinstance(key, str)
                or not _ENV_KEY_PATTERN.fullmatch(key)
                or not isinstance(value, str)
                or "\x00" in value
                or "\r" in value
                or "\n" in value
                or len(value) > MAX_ENV_VALUE_LENGTH
            ):
                raise MCPProcessError("A resolved MCP environment variable is invalid.")
            environment_values[key] = value
            if value:
                secrets.add(value)
                if value.split():
                    secrets.add(value.split()[-1])

        return server_id, command.strip(), list(raw_args), environment_values, cwd, secrets

    @staticmethod
    def _build_environment(overrides: Mapping[str, str]) -> dict[str, str]:
        environment = os.environ.copy()
        environment.update(overrides)
        return environment

    def start(
        self,
        server: Mapping[str, Any],
        credentials: Mapping[str, Any] | None = None,
    ) -> ManagedMCPProcess:
        """Start an enabled local stdio server using credentials resolved by the caller."""
        server_id, command, args, secret_env, cwd, secrets = self._prepare_launch(server, credentials)
        _ensure_node_dependencies(command, cwd)

        with self._lock:
            existing = self._processes.get(server_id)
            if existing and existing.is_running:
                raise MCPProcessError("This MCP server already has a running process.")
            if existing:
                self._processes.pop(server_id, None)

            executable = shutil.which(command) or command
            argv = [executable, *args]
            popen_args = build_process_args(argv)
            environment = self._build_environment(secret_env)
            integration_role = server.get("integration_role")
            if integration_role in {"memory", "workspace"} and self.app_data_dir is not None:
                # First-party servers receive a shared, app-owned storage contract.
                # Third-party MCP process environments are unchanged.
                environment["AI_WORKSPACE_DATA_DIR"] = str(self.app_data_dir)
                if integration_role == "memory":
                    environment["AI_WORKSPACE_MEMORY_DIR"] = str(self.app_data_dir / "memory")
                else:
                    settings_dir = self.app_data_dir / "mcp-workspace" / server_id
                    environment["WORKSPACE_MCP_SETTINGS_PATH"] = str(settings_dir / "workspace-settings.json")
                    environment["WORKSPACE_ROOT"] = cwd or os.getcwd()
            creationflags = build_process_creation_flags()

            try:
                process = subprocess.Popen(
                    popen_args,
                    cwd=cwd,
                    env=environment,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    shell=False,
                    creationflags=creationflags,
                    start_new_session=(os.name != "nt"),
                )
            except (OSError, ValueError) as error:
                command_name = Path(command).name or "configured command"
                raise MCPProcessError(f"Could not start configured MCP command '{command_name}'.") from error

            managed = ManagedMCPProcess(
                server_id,
                Path(command).name or "configured command",
                process,
                secrets,
                max_stderr_lines=self.max_stderr_lines,
                max_stderr_line_chars=self.max_stderr_line_chars,
            )
            self._processes[server_id] = managed
            return managed

    def get(self, server_id: str) -> ManagedMCPProcess | None:
        with self._lock:
            return self._processes.get(server_id)

    def stop(
        self,
        server_id: str,
        *,
        graceful_timeout: float = 1.0,
        terminate_timeout: float = 1.0,
    ) -> int | None:
        with self._lock:
            managed = self._processes.get(server_id)
            if managed is None:
                return None
            # Retain the child in the registry if stopping raises so a later
            # cleanup attempt can retry it. Keep the lock through stop to
            # prevent a concurrent start from racing this process shutdown.
            result = managed.stop(
                graceful_timeout=graceful_timeout,
                terminate_timeout=terminate_timeout,
            )
            if self._processes.get(server_id) is managed:
                self._processes.pop(server_id, None)
            return result

    def stop_all(
        self,
        *,
        graceful_timeout: float = 1.0,
        terminate_timeout: float = 1.0,
    ) -> dict[str, int | None]:
        results: dict[str, int | None] = {}
        first_error: Exception | None = None

        # Keep the registry lock while stopping children: this prevents a
        # concurrent start from replacing a process being shut down. Remove
        # only successfully stopped children so failures remain retryable.
        with self._lock:
            processes = list(self._processes.items())
            for server_id, managed in processes:
                try:
                    results[server_id] = managed.stop(
                        graceful_timeout=graceful_timeout,
                        terminate_timeout=terminate_timeout,
                    )
                except Exception as error:
                    # One failed child must not prevent cleanup attempts for
                    # the remaining children during application shutdown.
                    first_error = first_error or error
                else:
                    if self._processes.get(server_id) is managed:
                        self._processes.pop(server_id, None)

        if first_error is not None:
            raise MCPProcessError(
                "One or more MCP processes could not be stopped during shutdown."
            ) from first_error
        return results
