"""User-configured local OpenAI-compatible inference server connections.

This deliberately contains no engine-specific launch or import logic. Any
locally running engine that exposes the OpenAI-compatible /v1/models and
/v1/chat/completions endpoints can be connected without changing Workspace.
"""
from __future__ import annotations

import ipaddress
import json
import os
import threading
import uuid
from pathlib import Path
from urllib.parse import urlsplit

MAX_ENDPOINT_LENGTH = 512
MAX_NAME_LENGTH = 80
MAX_API_KEY_LENGTH = 512


class ExternalRuntimeError(RuntimeError):
    """Invalid or unavailable external inference runtime configuration."""


class ExternalRuntimeManager:
    """Persist one local OpenAI-compatible server profile without owning its process."""

    def __init__(self, data_directory: str | Path):
        self.data_directory = Path(data_directory).expanduser().resolve()
        self.runtime_directory = self.data_directory / "runtime"
        self.config_path = self.runtime_directory / "external-runtime.json"
        self.runtime_directory.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            self.runtime_directory.chmod(0o700)
        self._lock = threading.RLock()
        self._config = self._read_config()

    @staticmethod
    def normalize_base_url(value: str) -> str:
        if not isinstance(value, str) or not value.strip() or len(value) > MAX_ENDPOINT_LENGTH:
            raise ExternalRuntimeError("Enter a valid local inference server address.")
        try:
            parsed = urlsplit(value.strip())
            hostname = parsed.hostname
            port = parsed.port
        except ValueError as error:
            raise ExternalRuntimeError("The inference server address is malformed.") from error
        if (
            parsed.scheme.lower() != "http"
            or not hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
            or port is not None and not (1 <= port <= 65535)
        ):
            raise ExternalRuntimeError(
                "Use a local HTTP address such as http://127.0.0.1:8080. "
                "HTTPS, URL credentials, paths, queries, and fragments are not accepted."
            )
        is_localhost = hostname.casefold() == "localhost"
        try:
            is_loopback_ip = ipaddress.ip_address(hostname).is_loopback
        except ValueError:
            is_loopback_ip = False
        if not (is_localhost or is_loopback_ip):
            raise ExternalRuntimeError(
                "Custom inference servers must run on this computer (localhost or a loopback IP)."
            )
        return parsed._replace(path="", query="", fragment="").geturl().rstrip("/")

    def _read_config(self) -> dict:
        try:
            info = self.config_path.lstat()
            if self.config_path.is_symlink() or not self.config_path.is_file() or info.st_size > 4096:
                return {}
            value = json.loads(self.config_path.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                return {}
            name = value.get("name")
            base_url = self.normalize_base_url(value.get("base_url"))
            api_key = value.get("api_key", "")
            if (
                not isinstance(name, str)
                or not name.strip()
                or len(name) > MAX_NAME_LENGTH
                or not isinstance(api_key, str)
                or len(api_key) > MAX_API_KEY_LENGTH
                or any(character in api_key for character in "\r\n")
                or value.get("api_mode") != "openai_compatible"
            ):
                return {}
            return {
                "name": name.strip(),
                "base_url": base_url,
                "api_mode": "openai_compatible",
                "api_key": api_key,
            }
        except (OSError, ValueError, TypeError, json.JSONDecodeError, ExternalRuntimeError):
            return {}

    def configure(self, name: str, base_url: str, api_key: str = "") -> dict:
        display_name = name.strip() if isinstance(name, str) else ""
        token = api_key.strip() if isinstance(api_key, str) else ""
        if not display_name or len(display_name) > MAX_NAME_LENGTH:
            raise ExternalRuntimeError("The engine name must contain 1–80 characters.")
        if len(token) > MAX_API_KEY_LENGTH or any(character in token for character in "\r\n"):
            raise ExternalRuntimeError("The optional bearer token is invalid.")
        config = {
            "name": display_name,
            "base_url": self.normalize_base_url(base_url),
            "api_mode": "openai_compatible",
            "api_key": token,
        }
        with self._lock:
            temporary = self.config_path.with_name(
                self.config_path.name + f".{uuid.uuid4().hex}.tmp"
            )
            try:
                temporary.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
                if os.name != "nt":
                    temporary.chmod(0o600)
                os.replace(temporary, self.config_path)
            except OSError as error:
                temporary.unlink(missing_ok=True)
                raise ExternalRuntimeError(
                    f"Could not save the custom inference server settings: {error}"
                ) from error
            self._config = config
            return self.status()

    def clear(self) -> dict:
        with self._lock:
            try:
                self.config_path.unlink(missing_ok=True)
            except OSError as error:
                raise ExternalRuntimeError(
                    f"Could not remove the custom inference server settings: {error}"
                ) from error
            self._config = {}
            return self.status()

    @property
    def configured(self) -> bool:
        with self._lock:
            return bool(self._config)

    def headers(self) -> dict[str, str]:
        with self._lock:
            token = self._config.get("api_key", "")
            return {"Authorization": f"Bearer {token}"} if token else {}

    def status(self) -> dict:
        with self._lock:
            configured = bool(self._config)
            return {
                "provider": "Custom inference server",
                "configured": configured,
                "installed": configured,
                "running": False,
                "ready": False,
                "name": self._config.get("name"),
                "base_url": self._config.get("base_url"),
                "api_mode": self._config.get("api_mode"),
                "api_key_configured": bool(self._config.get("api_key")),
                "managed_by_workspace": False,
            }
