"""Safe lifecycle controls for installed local model runtimes.

The first managed provider is LM Studio / llmster through the official lms
CLI. Workspace never downloads the runtime, never executes through a shell, and
only manages a loopback server on the configured port. It stops only a server
that this backend instance successfully started.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit


class RuntimeControlError(RuntimeError):
    """A local model runtime could not be safely started or stopped."""


@dataclass(frozen=True)
class RuntimeLifecycleStatus:
    provider: str
    mode: str
    base_url: str
    running: bool
    control_available: bool
    managed_by_workspace: bool
    can_start: bool
    can_stop: bool
    daemon_running: bool | None = None
    message: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _resolve_lms_cli(
    *,
    environ: Mapping[str, str] | None = None,
    home: str | Path | None = None,
    system: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> Path | None:
    """Find the installed lms executable without invoking a shell."""
    variables = os.environ if environ is None else environ
    current_system = system or sys.platform
    configured = variables.get("LMSTUDIO_CLI_PATH", "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        return candidate.resolve() if candidate.is_file() else None

    located = which("lms")
    if located:
        candidate = Path(located)
        if candidate.is_file():
            return candidate.resolve()

    home_path = Path(home).expanduser() if home is not None else Path.home()
    executable = "lms.exe" if current_system in {"win32", "cygwin", "windows"} else "lms"
    candidate = home_path / ".lmstudio" / "bin" / executable
    return candidate.resolve() if candidate.is_file() else None


class LMStudioRuntimeController:
    """Start and stop the LM Studio API server or its headless llmster daemon.

    desktop mode manages the server exposed by the installed LM Studio app.
    llmster mode starts the standalone headless daemon when needed, then
    starts the same local HTTP server. Existing servers are detected before any
    start command is issued and are never claimed as Workspace-owned.
    """

    def __init__(
        self,
        base_url: str,
        *,
        mode: str = "desktop",
        cli_path: str | Path | None = None,
        environ: Mapping[str, str] | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        port_probe: Callable[[str, int, float], bool] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        startup_timeout: float = 45.0,
    ):
        self.base_url = str(base_url).rstrip("/")
        self.mode = mode if mode in {"desktop", "llmster"} else "desktop"
        self.environ = os.environ if environ is None else environ
        self.runner = runner
        self.port_probe = port_probe or self._probe_port
        self.sleep = sleep
        self.monotonic = monotonic
        self.startup_timeout = startup_timeout
        self._lock = threading.RLock()
        self.cli_path = Path(cli_path).expanduser().resolve() if cli_path else _resolve_lms_cli(environ=self.environ)
        self._server_started_by_workspace = False
        self._daemon_started_by_workspace = False
        self._host, self._port, self._target_error = self._parse_target(self.base_url)

    @staticmethod
    def _parse_target(base_url: str) -> tuple[str, int, str | None]:
        try:
            parsed = urlsplit(base_url)
            host = (parsed.hostname or "").casefold()
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError:
            return "", 0, "The configured model server address is invalid."

        if (
            parsed.scheme != "http"
            or host not in {"127.0.0.1", "localhost", "::1"}
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or not (1 <= port <= 65535)
        ):
            return host, port, "Runtime start/stop is limited to an HTTP loopback server address."
        return host, port, None

    @staticmethod
    def _probe_port(host: str, port: int, timeout: float) -> bool:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            return False

    def _require_cli(self) -> Path:
        if self.cli_path is None or not self.cli_path.is_file():
            raise RuntimeControlError(
                "The LM Studio command-line tool (lms) was not found. Install or enable the official LM Studio CLI first."
            )
        return self.cli_path

    def _run(self, *arguments: str, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
        executable = self._require_cli()
        try:
            result = self.runner(
                [str(executable), *arguments],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                shell=False,
            )
        except subprocess.TimeoutExpired as error:
            raise RuntimeControlError("The LM Studio command timed out.") from error
        except OSError as error:
            raise RuntimeControlError("The LM Studio command could not be started.") from error

        if result.returncode != 0:
            raise RuntimeControlError(
                f"The LM Studio command failed (exit code {result.returncode})."
            )
        return result

    def _daemon_running(self) -> bool | None:
        if self.mode != "llmster" or self.cli_path is None or not self.cli_path.is_file():
            return None
        try:
            result = self._run("daemon", "status", "--json", timeout=10.0)
            payload = json.loads(result.stdout or "{}")
        except (RuntimeControlError, ValueError, TypeError):
            return False
        if not isinstance(payload, dict):
            return False
        return payload.get("status") == "running" or payload.get("isDaemon") is True

    def status(self) -> RuntimeLifecycleStatus:
        with self._lock:
            return self._status()

    def _status(self) -> RuntimeLifecycleStatus:
        if self._target_error:
            return RuntimeLifecycleStatus(
                provider="lm_studio",
                mode=self.mode,
                base_url=self.base_url,
                running=False,
                control_available=False,
                managed_by_workspace=False,
                can_start=False,
                can_stop=False,
                message=self._target_error,
            )

        running = self.port_probe(self._host, self._port, 0.25)
        cli_available = self.cli_path is not None and self.cli_path.is_file()
        daemon_running = self._daemon_running()
        return RuntimeLifecycleStatus(
            provider="lm_studio",
            mode=self.mode,
            base_url=self.base_url,
            running=running,
            control_available=cli_available,
            managed_by_workspace=self._server_started_by_workspace and running,
            can_start=cli_available and not running,
            can_stop=self._server_started_by_workspace and running,
            daemon_running=daemon_running,
            message=(
                "The model server is already running outside Workspace."
                if running and not self._server_started_by_workspace
                else None
            ),
        )

    def start(self) -> RuntimeLifecycleStatus:
        with self._lock:
            return self._start()

    def _start(self) -> RuntimeLifecycleStatus:
        if self._target_error:
            raise RuntimeControlError(self._target_error)

        before = self.status()
        if before.running:
            return before
        self._require_cli()

        daemon_started_here = False
        if self.mode == "llmster" and before.daemon_running is not True:
            self._run("daemon", "up", "--json", timeout=60.0)
            daemon_started_here = True
            self._daemon_started_by_workspace = True

        try:
            self._run(
                "server",
                "start",
                "--port",
                str(self._port),
                "--bind",
                "127.0.0.1",
                timeout=60.0,
            )
            deadline = self.monotonic() + self.startup_timeout
            while self.monotonic() < deadline:
                if self.port_probe(self._host, self._port, 0.25):
                    self._server_started_by_workspace = True
                    return self.status()
                self.sleep(0.25)
            raise RuntimeControlError(
                "The LM Studio server start command completed, but its local API did not become available."
            )
        except Exception:
            if daemon_started_here:
                try:
                    self._run("daemon", "down", timeout=20.0)
                except RuntimeControlError:
                    pass
                self._daemon_started_by_workspace = False
            raise

    def stop(self) -> RuntimeLifecycleStatus:
        with self._lock:
            return self._stop()

    def _stop(self) -> RuntimeLifecycleStatus:
        if self._target_error:
            raise RuntimeControlError(self._target_error)
        current = self.status()
        if not current.running:
            self._server_started_by_workspace = False
            if self._daemon_started_by_workspace and self.mode == "llmster":
                self._run("daemon", "down", timeout=30.0)
                self._daemon_started_by_workspace = False
            return self.status()

        if not self._server_started_by_workspace:
            raise RuntimeControlError(
                "Workspace did not start this model server, so it will not stop a server owned by another application."
            )

        self._run("server", "stop", timeout=30.0)
        deadline = self.monotonic() + 15.0
        while self.monotonic() < deadline:
            if not self.port_probe(self._host, self._port, 0.25):
                self._server_started_by_workspace = False
                if self._daemon_started_by_workspace and self.mode == "llmster":
                    self._run("daemon", "down", timeout=30.0)
                    self._daemon_started_by_workspace = False
                return self.status()
            self.sleep(0.25)

        raise RuntimeControlError(
            "The LM Studio stop command completed, but the local server is still accepting connections."
        )
