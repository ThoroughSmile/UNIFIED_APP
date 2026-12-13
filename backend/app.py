import asyncio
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
from time import perf_counter
from typing import Literal
from urllib.parse import urlsplit

import httpx
import psutil
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

APP_NAME = "UNIFIED PROJECT — Workspace API"
MODEL_SERVER_URL = os.getenv("MODEL_SERVER_BASE_URL", "http://127.0.0.1:1234").rstrip("/")
MODEL_SERVER_API_KEY = os.getenv("MODEL_SERVER_API_KEY", "").strip()
LMSTUDIO_MCP_CONFIG_PATH = Path(
    os.getenv("LMSTUDIO_MCP_CONFIG_PATH", str(Path.home() / ".lmstudio" / "mcp.json"))
).expanduser()
DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DATABASE_PATH = Path(os.getenv("WORKSPACE_DB_PATH", str(DEFAULT_DATA_DIR / "workspace.sqlite3")))
RUNTIME_AUTH_PATH = DATABASE_PATH.parent / "runtime-auth.json"
FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
LMSTUDIO_CHAT_WORKER = FRONTEND_DIR / "scripts" / "lmstudio_chat_worker.mjs"
HTTP_TIMEOUT = httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0)

app = FastAPI(title=APP_NAME, version="1.0.0")


LOCAL_API_HOSTS = {"127.0.0.1", "localhost", "::1"}
LOCAL_API_PORT = 8000
LOCAL_FRONTEND_PORT = 5173


def is_allowed_local_request(host_header: str | None, origin: str | None = None) -> bool:
    """Require loopback Host headers and reject browser requests from remote origins."""
    try:
        host = urlsplit(f"//{host_header or ''}")
        if (
            (host.hostname or "").casefold() not in LOCAL_API_HOSTS
            or host.port != LOCAL_API_PORT
            or host.username is not None
            or host.password is not None
            or host.path
            or host.query
            or host.fragment
        ):
            return False
        if not origin:
            return True
        parsed_origin = urlsplit(origin)
        return (
            parsed_origin.scheme == "http"
            and (parsed_origin.hostname or "").casefold() in LOCAL_API_HOSTS
            and parsed_origin.port in {LOCAL_API_PORT, LOCAL_FRONTEND_PORT}
            and parsed_origin.username is None
            and parsed_origin.password is None
            and parsed_origin.path in {"", "/"}
            and not parsed_origin.query
            and not parsed_origin.fragment
        )
    except ValueError:
        return False


@app.middleware("http")
async def enforce_loopback_request_origin(request, call_next):
    if not is_allowed_local_request(
        request.headers.get("host"),
        request.headers.get("origin"),
    ):
        return JSONResponse(
            status_code=403,
            content={"detail": "Workspace API accepts requests only from its local loopback UI."},
        )
    return await call_next(request)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def set_private_database_permissions() -> None:
    """Keep Workspace's dedicated SQLite data private on POSIX systems."""
    if os.name == "nt":
        return
    for candidate in (
        DATABASE_PATH,
        Path(f"{DATABASE_PATH}-wal"),
        Path(f"{DATABASE_PATH}-shm"),
        Path(f"{DATABASE_PATH}-journal"),
    ):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise RuntimeError("Workspace database files and sidecars must remain regular files.")
        candidate.chmod(0o600)


@contextmanager
def db_connection():
    try:
        database_directory_info = DATABASE_PATH.parent.lstat()
    except FileNotFoundError:
        DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
        database_directory_info = DATABASE_PATH.parent.lstat()
    if (
        stat.S_ISLNK(database_directory_info.st_mode)
        or not stat.S_ISDIR(database_directory_info.st_mode)
    ):
        raise RuntimeError("Workspace database directory must be a real directory, not a symbolic link.")
    if os.name != "nt" and DATABASE_PATH.parent.resolve() == DEFAULT_DATA_DIR.resolve():
        DATABASE_PATH.parent.chmod(0o700)
    for candidate in (
        DATABASE_PATH,
        Path(f"{DATABASE_PATH}-wal"),
        Path(f"{DATABASE_PATH}-shm"),
        Path(f"{DATABASE_PATH}-journal"),
    ):
        try:
            candidate_info = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(candidate_info.st_mode) or not stat.S_ISREG(candidate_info.st_mode):
            label = "database" if candidate == DATABASE_PATH else "database sidecar"
            raise RuntimeError(f"Workspace {label} must be a regular file, not a symbolic link.")
    connection = sqlite3.connect(DATABASE_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        set_private_database_permissions()
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
        set_private_database_permissions()


DEFAULT_TESTS = [
    {
        "id": "builtin-quick-response",
        "name": "Quick response",
        "category": "Speed",
        "prompt": "Reply with exactly this one word: Ready.",
        "system_prompt": "",
    },
    {
        "id": "builtin-instruction-following",
        "name": "Instruction following",
        "category": "Reliability",
        "prompt": "Give exactly three numbered steps for making a backup copy of a text file. Keep each step under 15 words.",
        "system_prompt": "",
    },
    {
        "id": "builtin-reasoning",
        "name": "Reasoning check",
        "category": "Reasoning",
        "prompt": "A notebook and a pen cost $2.20 total. The notebook costs $2.00 more than the pen. How much does each cost? Explain briefly.",
        "system_prompt": "",
    },
    {
        "id": "builtin-coding",
        "name": "Coding",
        "category": "Coding",
        "prompt": "Write a Python function called is_palindrome(text) that returns True for palindromes while ignoring spaces, punctuation, and letter case. Include three short examples.",
        "system_prompt": "You are a careful programming assistant. Prefer correct, readable code.",
    },
    {
        "id": "builtin-summarization",
        "name": "Summarization",
        "category": "Writing",
        "prompt": "Summarize the passage below in exactly two sentences. Preserve the main cause and consequence.\n\nA small town replaced several busy intersections with roundabouts. During the first month, some drivers complained that the new layout was confusing. After signs were improved and residents became familiar with the changes, traffic moved more steadily. The town later recorded fewer serious collisions at those intersections, although the project did not eliminate congestion during peak hours.",
        "system_prompt": "",
    },
]


def initialize_database() -> None:
    with db_connection() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                native_response_id TEXT,
                native_model_id TEXT,
                native_message_count INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conversation_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(conversations)").fetchall()
        }
        for column, declaration in (
            ("native_response_id", "TEXT"),
            ("native_model_id", "TEXT"),
            ("native_message_count", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if column not in conversation_columns:
                connection.execute(f"ALTER TABLE conversations ADD COLUMN {column} {declaration}")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                content TEXT NOT NULL,
                reasoning_text TEXT NOT NULL DEFAULT '',
                metrics_json TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
            )
            """
        )
        message_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(messages)").fetchall()
        }
        if "reasoning_text" not in message_columns:
            connection.execute(
                "ALTER TABLE messages ADD COLUMN reasoning_text TEXT NOT NULL DEFAULT ''"
            )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, created_at)"
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS lab_tests (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                category TEXT NOT NULL,
                prompt TEXT NOT NULL,
                system_prompt TEXT NOT NULL DEFAULT '',
                is_builtin INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS lab_runs (
                id TEXT PRIMARY KEY,
                test_id TEXT,
                test_name TEXT NOT NULL,
                model_key TEXT NOT NULL,
                model_name TEXT NOT NULL,
                prompt TEXT NOT NULL,
                system_prompt TEXT NOT NULL DEFAULT '',
                response_text TEXT NOT NULL DEFAULT '',
                reasoning_text TEXT NOT NULL DEFAULT '',
                settings_json TEXT NOT NULL,
                metrics_json TEXT NOT NULL,
                rating INTEGER,
                notes TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'complete',
                created_at TEXT NOT NULL,
                FOREIGN KEY (test_id) REFERENCES lab_tests(id) ON DELETE SET NULL
            )
            """
        )
        connection.execute("CREATE INDEX IF NOT EXISTS idx_lab_runs_created ON lab_runs(created_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_lab_runs_test ON lab_runs(test_id)")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS model_settings (
                model_key TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                load_settings_json TEXT NOT NULL,
                generation_settings_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        now = utc_now()
        for test in DEFAULT_TESTS:
            connection.execute(
                """
                INSERT OR IGNORE INTO lab_tests
                (id, name, category, prompt, system_prompt, is_builtin, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (test["id"], test["name"], test["category"], test["prompt"], test["system_prompt"], now, now),
            )


@app.on_event("startup")
def on_startup() -> None:
    initialize_database()


def saved_runtime_api_key() -> str:
    """Read the optional Workspace-managed runtime token without following symlinks."""
    try:
        info = RUNTIME_AUTH_PATH.lstat()
    except FileNotFoundError:
        return ""
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise RuntimeError("Workspace runtime-auth.json must be a regular file.")
    try:
        payload = json.loads(RUNTIME_AUTH_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(
            "Workspace runtime-auth.json is unreadable. Clear or replace the saved token in Workspace Settings."
        ) from error
    token = payload.get("api_key", "") if isinstance(payload, dict) else ""
    if not isinstance(token, str):
        raise RuntimeError("Workspace runtime-auth.json contains an invalid token value.")
    return token.strip()


def active_runtime_api_key() -> str:
    return saved_runtime_api_key() or MODEL_SERVER_API_KEY


def runtime_auth_status() -> dict:
    if saved_runtime_api_key():
        return {"configured": True, "source": "workspace"}
    if MODEL_SERVER_API_KEY:
        return {"configured": True, "source": "environment"}
    return {"configured": False, "source": "none"}


def save_runtime_api_key(token: str) -> dict:
    """Atomically store or clear the local API token with user-only POSIX permissions."""
    token = token.strip()
    if not token:
        try:
            info = RUNTIME_AUTH_PATH.lstat()
        except FileNotFoundError:
            return runtime_auth_status()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise RuntimeError("Workspace runtime-auth.json must be a regular file.")
        RUNTIME_AUTH_PATH.unlink()
        return runtime_auth_status()

    RUNTIME_AUTH_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        current = RUNTIME_AUTH_PATH.lstat()
        if stat.S_ISLNK(current.st_mode) or not stat.S_ISREG(current.st_mode):
            raise RuntimeError("Workspace runtime-auth.json must be a regular file.")
    except FileNotFoundError:
        pass

    temporary = RUNTIME_AUTH_PATH.with_name(
        RUNTIME_AUTH_PATH.name + "." + uuid.uuid4().hex + ".tmp"
    )
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump({"api_key": token}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name != "nt":
            temporary.chmod(0o600)
        os.replace(temporary, RUNTIME_AUTH_PATH)
        if os.name != "nt":
            RUNTIME_AUTH_PATH.chmod(0o600)
    finally:
        temporary.unlink(missing_ok=True)
    return runtime_auth_status()


def model_server_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    api_key = active_runtime_api_key()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def make_event(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def format_mcp_permission_error(message: str) -> str:
    """Add targeted LM Studio setup guidance to plugin-use permission failures."""
    if "permission denied to use plugin" not in message.casefold():
        return message
    return message + (
        "\n\nWorkspace sent the configured MCP integration, but LM Studio denied plugin use. "
        "In Developer → Server Settings, enable Require Authentication and Allow calling servers from mcp.json. "
        "Use an LM Studio-generated API token with plugin-use permission. If those settings are already configured, "
        "check that the server-level plugin-use permission is not denied."
    )


def denied_mcp_integration(message: str) -> str | None:
    """Identify the single configured MCP plugin that LM Studio explicitly denied."""
    match = re.search(
        r"permission denied to use plugin\s+['\"]([^'\"]+)['\"]",
        message,
        re.IGNORECASE,
    )
    return match.group(1).strip() if match else None


def list_lmstudio_integrations() -> list[str]:
    """Return configured LM Studio MCP plugin IDs, without exposing credentials."""
    try:
        config = json.loads(LMSTUDIO_MCP_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    servers = config.get("mcpServers", {}) if isinstance(config, dict) else {}
    if not isinstance(servers, dict):
        return []
    integrations = []
    for label, definition in servers.items():
        if not isinstance(definition, dict) or definition.get("enabled") is False:
            continue
        key = str(label).strip()
        if key:
            integrations.append(key if key.startswith("mcp/") else f"mcp/{key}")
    return integrations


def find_lms_executable() -> str | None:
    """Find the LM Studio CLI without requiring it to be on PATH."""
    configured = os.getenv("LMSTUDIO_CLI_PATH", "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file():
            return str(candidate)
    located = shutil.which("lms") or shutil.which("lms.exe")
    if located:
        return located
    executable = "lms.exe" if os.name == "nt" else "lms"
    candidate = Path.home() / ".lmstudio" / "bin" / executable
    return str(candidate) if candidate.is_file() else None


def choose_model_folder() -> Path | None:
    """Open the host OS folder picker; this API is restricted to loopback."""
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
    except Exception as error:
        raise HTTPException(
            status_code=501,
            detail=f"The native folder picker is unavailable in this Python installation: {error}",
        ) from error
    root.withdraw()
    try:
        root.attributes("-topmost", True)
        selected = filedialog.askdirectory(
            parent=root,
            title="Select a folder containing GGUF model files",
            mustexist=True,
        )
        return Path(selected) if selected else None
    finally:
        root.destroy()


def model_import_repo_slug(folder: Path, model_file: Path) -> str:
    """Create a stable, CLI-safe LM Studio repo name from a relative file path."""
    relative = model_file.relative_to(folder).with_suffix("")
    parts = [
        re.sub(r"[^a-z0-9._-]+", "-", part.casefold()).strip("-._")
        for part in relative.parts
    ]
    slug = "-".join(part for part in parts if part)[:90].strip("-._")
    return slug or "local-model"


def get_native_chat_state(conversation_id: str | None) -> dict:
    if not conversation_id:
        return {"response_id": None, "model_id": None, "message_count": 0}
    with db_connection() as connection:
        row = connection.execute(
            "SELECT native_response_id, native_model_id, native_message_count FROM conversations WHERE id = ?",
            (conversation_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return {
        "response_id": row["native_response_id"],
        "model_id": row["native_model_id"],
        "message_count": int(row["native_message_count"] or 0),
    }


def save_native_chat_state(
    conversation_id: str | None, response_id: str, model_id: str, message_count: int
) -> None:
    if not conversation_id or not response_id:
        return
    with db_connection() as connection:
        result = connection.execute(
            """
            UPDATE conversations
            SET native_response_id = ?, native_model_id = ?, native_message_count = ?
            WHERE id = ?
            """,
            (response_id, model_id, message_count, conversation_id),
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Conversation not found.")


def format_native_chat_input(messages: list, start_index: int = 0) -> str:
    """Convert role-tagged history into native API text when a thread must be rebuilt."""
    pending = messages[max(0, start_index):]
    if not pending:
        pending = messages[-1:]
    if len(pending) == 1 and pending[0].role == "user":
        return pending[0].content
    return "\n\n".join(
        f"{message.role.capitalize()}:\n{message.content}" for message in pending
    )


def is_stale_native_response_error(status_code: int, detail: str) -> bool:
    lowered = detail.casefold()
    return status_code in {400, 404} and "previous_response_id" in lowered and any(
        marker in lowered for marker in ("not found", "not exist", "invalid", "unknown")
    )


def start_resource_tracking() -> dict:
    # Prime psutil's non-blocking CPU sampler; the first reading is not meaningful.
    psutil.cpu_percent(interval=None)
    memory = psutil.virtual_memory()
    return {
        "ram_before_bytes": memory.used,
        "ram_peak_bytes": memory.used,
        "ram_peak_percent": memory.percent,
        "cpu_samples": [],
        "last_sample": perf_counter(),
    }


def sample_resource_tracking(state: dict, force: bool = False) -> None:
    now = perf_counter()
    if not force and now - state["last_sample"] < 0.5:
        return
    memory = psutil.virtual_memory()
    cpu_percent = psutil.cpu_percent(interval=None)
    state["ram_peak_bytes"] = max(state["ram_peak_bytes"], memory.used)
    state["ram_peak_percent"] = max(state["ram_peak_percent"], memory.percent)
    state["cpu_samples"].append(cpu_percent)
    state["last_sample"] = now


def finish_resource_tracking(state: dict) -> dict:
    sample_resource_tracking(state, force=True)
    cpu_samples = state["cpu_samples"]
    gb = 1024 ** 3
    return {
        "system_ram_before_gb": round(state["ram_before_bytes"] / gb, 2),
        "system_ram_peak_gb": round(state["ram_peak_bytes"] / gb, 2),
        "system_ram_peak_percent": round(state["ram_peak_percent"], 1),
        "system_ram_increase_gb": round(
            (state["ram_peak_bytes"] - state["ram_before_bytes"]) / gb, 2
        ),
        "system_cpu_average_percent": (
            round(sum(cpu_samples) / len(cpu_samples), 1) if cpu_samples else None
        ),
        "system_cpu_peak_percent": max(cpu_samples) if cpu_samples else None,
    }


def system_memory_snapshot() -> dict:
    memory = psutil.virtual_memory()
    gb = 1024 ** 3
    return {
        "total_gb": round(memory.total / gb, 2),
        "used_gb": round(memory.used / gb, 2),
        "available_gb": round(memory.available / gb, 2),
        "used_percent": round(memory.percent, 1),
    }


async def get_runtime_snapshot() -> dict:
    """Prefer LM Studio's native model inventory; fall back to OpenAI-compatible listing."""
    async with httpx.AsyncClient(timeout=5.0) as client:
        try:
            response = await client.get(
                f"{MODEL_SERVER_URL}/api/v1/models",
                headers=model_server_headers(),
            )
            if response.is_success:
                payload = response.json()
                raw_models = payload.get("models") or payload.get("data") or []
                models = []
                for item in raw_models:
                    if not isinstance(item, dict):
                        continue
                    key = item.get("key") or item.get("id")
                    if not key:
                        continue
                    loaded = item.get("loaded_instances") or []
                    quantization = item.get("quantization") or {}
                    capabilities = item.get("capabilities") or {}
                    reasoning = item.get("reasoning") or {}
                    models.append({
                        "id": key,
                        "key": key,
                        "name": item.get("display_name") or key,
                        "publisher": item.get("publisher"),
                        "type": item.get("type", "llm"),
                        "architecture": item.get("architecture"),
                        "quantization": quantization if isinstance(quantization, dict) else quantization,
                        "parameters": item.get("params_string"),
                        "size_bytes": item.get("size_bytes"),
                        "max_context_length": item.get("max_context_length"),
                        "format": item.get("format"),
                        "capabilities": capabilities,
                        "reasoning": reasoning,
                        "loaded_instances": loaded,
                        "is_loaded": len(loaded) > 0,
                    })
                return {
                    "connected": True,
                    "api_mode": "lm_studio_native",
                    "base_url": MODEL_SERVER_URL,
                    "models": models,
                    "integrations": list_lmstudio_integrations(),
                    "message": None,
                }
        except (httpx.HTTPError, ValueError):
            pass

        try:
            response = await client.get(
                f"{MODEL_SERVER_URL}/v1/models",
                headers=model_server_headers(),
            )
            response.raise_for_status()
            payload = response.json()
            models = [
                {
                    "id": item["id"],
                    "key": item["id"],
                    "name": item["id"],
                    "type": "llm",
                    "is_loaded": True,
                    "loaded_instances": [{"id": item["id"], "config": {}}],
                    "capabilities": {},
                    "reasoning": {},
                }
                for item in payload.get("data", [])
                if isinstance(item, dict) and item.get("id")
            ]
            return {
                "connected": True,
                "api_mode": "openai_compatible",
                "base_url": MODEL_SERVER_URL,
                "models": models,
                "integrations": [],
                "system_memory": system_memory_snapshot(),
                "message": None,
            }
        except (httpx.HTTPError, ValueError) as error:
            return {
                "connected": False,
                "api_mode": "unavailable",
                "base_url": MODEL_SERVER_URL,
                "models": [],
                "integrations": [],
                "system_memory": system_memory_snapshot(),
                "message": str(error) or "The model server did not return a readable model list.",
            }


async def native_api_request(method: str, endpoint: str, payload: dict | None = None) -> dict:
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        response = await client.request(
            method,
            f"{MODEL_SERVER_URL}{endpoint}",
            headers=model_server_headers(),
            json=payload if payload is not None else None,
        )
        if response.is_error:
            detail = response.text.strip()
            raise HTTPException(
                status_code=response.status_code,
                detail=detail or f"LM Studio returned HTTP {response.status_code}.",
            )
        return response.json() if response.content else {}


def decode_json(value, fallback):
    if not value:
        return fallback
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return fallback


def merge_stream_aggregate(streamed: str, aggregate: str) -> tuple[str, str]:
    """Restore a missing streamed suffix from the runtime's final aggregate."""
    if not aggregate:
        return streamed, ""
    if not streamed:
        return aggregate, aggregate
    if aggregate.startswith(streamed):
        suffix = aggregate[len(streamed):]
        return aggregate, suffix
    return streamed, ""


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1)


class ModelGenerationSettings(BaseModel):
    system_prompt: str = ""
    temperature: float = Field(default=0.7, ge=0, le=1.0)
    top_p: float = Field(default=1.0, ge=0, le=1.0)
    top_k: int | None = Field(default=None, ge=1, le=1000)
    min_p: float | None = Field(default=None, ge=0, le=1.0)
    repeat_penalty: float = Field(default=1.0, ge=0.5, le=2.0)
    max_output_tokens: int = Field(default=512, ge=1, le=32768)
    reasoning_budget_tokens: int | None = Field(default=None, ge=0, le=32768)


class ModelLoadSettings(BaseModel):
    context_length: int = Field(default=10240, ge=256, le=1048576)
    eval_batch_size: int | None = Field(default=None, ge=1, le=8192)
    flash_attention: bool | None = None
    offload_kv_cache_to_gpu: bool | None = None
    num_experts: int | None = Field(default=None, ge=1, le=4096)


class ModelSettingsRequest(BaseModel):
    model_key: str = Field(min_length=1, max_length=300)
    display_name: str = Field(default="", max_length=200)
    load_settings: ModelLoadSettings = Field(default_factory=ModelLoadSettings)
    generation_settings: ModelGenerationSettings = Field(default_factory=ModelGenerationSettings)


class ModelSettingsResetRequest(BaseModel):
    model_key: str = Field(min_length=1, max_length=300)


class RuntimeAuthRequest(BaseModel):
    api_key: str = Field(default="", max_length=4096)


class ChatRequest(BaseModel):
    model: str = Field(min_length=1)
    messages: list[ChatMessage] = Field(min_length=1)
    conversation_id: str | None = None
    settings: ModelGenerationSettings = Field(default_factory=ModelGenerationSettings)


class ConversationCreate(BaseModel):
    title: str = "New conversation"


class ConversationRename(BaseModel):
    title: str = Field(min_length=1, max_length=80)


class StoredMessageCreate(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1)
    reasoning: str = ""
    metrics: dict | None = None


class LabTestCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    category: str = Field(default="Custom", max_length=40)
    prompt: str = Field(min_length=1)
    system_prompt: str = ""


class LabRunRequest(BaseModel):
    test_id: str | None = None
    test_name: str = Field(default="Custom test", max_length=80)
    model: str = Field(min_length=1)
    prompt: str = Field(min_length=1)
    system_prompt: str = ""
    model_load_metrics: dict | None = None
    temperature: float = Field(default=0.7, ge=0, le=1.0)
    top_p: float = Field(default=1.0, ge=0, le=1.0)
    top_k: int | None = Field(default=None, ge=1, le=1000)
    min_p: float | None = Field(default=None, ge=0, le=1.0)
    repeat_penalty: float = Field(default=1.0, ge=0.5, le=2.0)
    max_output_tokens: int = Field(default=512, ge=1, le=32768)
    reasoning: str = Field(default="auto", min_length=1, max_length=32)
    context_length: int | None = Field(default=None, ge=256, le=1048576)


class ModelLoadRequest(BaseModel):
    model: str = Field(min_length=1)
    context_length: int | None = Field(default=None, ge=256, le=1048576)
    eval_batch_size: int | None = Field(default=None, ge=1, le=8192)
    flash_attention: bool | None = None
    offload_kv_cache_to_gpu: bool | None = None
    num_experts: int | None = Field(default=None, ge=1, le=4096)


class ModelUnloadRequest(BaseModel):
    instance_id: str = Field(min_length=1)


class LabFeedbackRequest(BaseModel):
    rating: int | None = Field(default=None, ge=1, le=5)
    notes: str = Field(default="", max_length=4000)


@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "application": APP_NAME}


@app.get("/api/runtime/auth")
async def get_runtime_auth() -> dict:
    try:
        return runtime_auth_status()
    except RuntimeError as error:
        raise HTTPException(status_code=500, detail=str(error)) from error


@app.put("/api/runtime/auth")
async def put_runtime_auth(request: RuntimeAuthRequest) -> dict:
    try:
        return save_runtime_api_key(request.api_key)
    except (OSError, RuntimeError) as error:
        raise HTTPException(status_code=500, detail=str(error)) from error


@app.get("/api/status")
async def status() -> dict:
    return await get_runtime_snapshot()


@app.get("/api/models")
async def list_models() -> dict:
    snapshot = await get_runtime_snapshot()
    snapshot["model_profiles"] = list_model_profiles()
    return snapshot


def list_model_profiles() -> list[dict]:
    with db_connection() as connection:
        rows = connection.execute(
            """
            SELECT model_key, display_name, load_settings_json, generation_settings_json,
                   created_at, updated_at
            FROM model_settings ORDER BY lower(display_name), model_key
            """
        ).fetchall()
    return [
        {
            "model_key": row["model_key"],
            "display_name": row["display_name"],
            "load_settings": decode_json(row["load_settings_json"], {}),
            "generation_settings": decode_json(row["generation_settings_json"], {}),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        for row in rows
    ]


@app.get("/api/models/settings")
def get_model_settings() -> dict:
    return {"profiles": list_model_profiles()}


@app.put("/api/models/settings")
def save_model_settings(request: ModelSettingsRequest) -> dict:
    model_key = request.model_key.strip()
    if not model_key:
        raise HTTPException(status_code=422, detail="Model key cannot be empty.")
    display_name = request.display_name.strip() or model_key
    load_settings = request.load_settings.model_dump()
    generation_settings = request.generation_settings.model_dump()
    now = utc_now()
    with db_connection() as connection:
        connection.execute(
            """
            INSERT INTO model_settings
                (model_key, display_name, load_settings_json, generation_settings_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(model_key) DO UPDATE SET
                display_name = excluded.display_name,
                load_settings_json = excluded.load_settings_json,
                generation_settings_json = excluded.generation_settings_json,
                updated_at = excluded.updated_at
            """,
            (
                model_key, display_name, json.dumps(load_settings),
                json.dumps(generation_settings), now, now,
            ),
        )
        row = connection.execute(
            """
            SELECT model_key, display_name, load_settings_json, generation_settings_json,
                   created_at, updated_at
            FROM model_settings WHERE model_key = ?
            """,
            (model_key,),
        ).fetchone()
    return {
        "model_key": row["model_key"],
        "display_name": row["display_name"],
        "load_settings": decode_json(row["load_settings_json"], {}),
        "generation_settings": decode_json(row["generation_settings_json"], {}),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


@app.post("/api/models/settings/reset")
def reset_model_settings(request: ModelSettingsResetRequest) -> dict:
    with db_connection() as connection:
        result = connection.execute(
            "DELETE FROM model_settings WHERE model_key = ?", (request.model_key.strip(),)
        )
    return {"success": True, "removed": result.rowcount > 0, "model_key": request.model_key}


@app.post("/api/models/import-folder")
async def import_model_folder() -> dict:
    """Import every GGUF in a user-selected folder into LM Studio, preserving originals."""
    folder = await asyncio.to_thread(choose_model_folder)
    if folder is None:
        return {"cancelled": True, "imported": [], "failed": []}
    folder = folder.expanduser().resolve()
    if not folder.is_dir():
        raise HTTPException(status_code=422, detail="The selected location is not a folder.")

    model_files = sorted(
        path for path in folder.rglob("*")
        if path.is_file() and path.suffix.casefold() == ".gguf"
    )
    if not model_files:
        raise HTTPException(
            status_code=422,
            detail="No GGUF model files were found in that folder. Select the folder containing the downloaded .gguf file(s).",
        )
    if len(model_files) > 48:
        raise HTTPException(
            status_code=422,
            detail="The selected folder contains more than 48 GGUF files. Select a smaller folder so the import remains deliberate.",
        )

    lms = find_lms_executable()
    if not lms:
        raise HTTPException(
            status_code=501,
            detail="LM Studio's lms CLI was not found. Open LM Studio once and make sure its CLI is installed, or set LMSTUDIO_CLI_PATH.",
        )

    imported = []
    failed = []
    for model_file in model_files:
        relative_name = str(model_file.relative_to(folder))
        repo_name = model_import_repo_slug(folder, model_file)
        command = [
            lms, "import", str(model_file),
            "--copy", "--yes",
            "--user-repo", f"local-ai-workspace/{repo_name}",
        ]
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await process.communicate()
            output = (stderr or stdout).decode("utf-8", errors="replace").strip()
            if process.returncode == 0:
                imported.append({"file": relative_name, "repo": f"local-ai-workspace/{repo_name}"})
            else:
                failed.append({
                    "file": relative_name,
                    "error": output[-1500:] or f"lms import exited with code {process.returncode}.",
                })
        except OSError as error:
            failed.append({"file": relative_name, "error": str(error)})

    return {"cancelled": False, "imported": imported, "failed": failed}


@app.post("/api/models/load")
async def load_model(request: ModelLoadRequest) -> dict:
    snapshot = await get_runtime_snapshot()
    if not snapshot["connected"]:
        raise HTTPException(status_code=503, detail="The model server is not connected.")
    if snapshot["api_mode"] != "lm_studio_native":
        raise HTTPException(
            status_code=501,
            detail="Model loading requires LM Studio's native API. The compatible chat API can still be used for loaded models.",
        )
    payload = {"model": request.model, "echo_load_config": True}
    for key in ("context_length", "eval_batch_size", "flash_attention", "offload_kv_cache_to_gpu", "num_experts"):
        value = getattr(request, key)
        if value is not None:
            payload[key] = value
    memory_before = psutil.virtual_memory()
    result = await native_api_request("POST", "/api/v1/models/load", payload)
    memory_after = psutil.virtual_memory()
    gb = 1024 ** 3
    resource_metrics = {
        "system_ram_before_gb": round(memory_before.used / gb, 2),
        "system_ram_after_gb": round(memory_after.used / gb, 2),
        "system_ram_increase_gb": round((memory_after.used - memory_before.used) / gb, 2),
        "system_ram_after_percent": round(memory_after.percent, 1),
    }
    return {"success": True, "result": result, "resource_metrics": resource_metrics}


@app.post("/api/models/unload")
async def unload_model(request: ModelUnloadRequest) -> dict:
    snapshot = await get_runtime_snapshot()
    if snapshot["api_mode"] != "lm_studio_native":
        raise HTTPException(status_code=501, detail="Model unloading requires LM Studio's native API.")
    result = await native_api_request(
        "POST", "/api/v1/models/unload", {"instance_id": request.instance_id}
    )
    return {"success": True, "result": result}


@app.get("/api/conversations")
def list_conversations(q: str = "") -> dict:
    query = q.strip()
    if len(query) > 200:
        raise HTTPException(status_code=422, detail="Conversation search is limited to 200 characters.")
    with db_connection() as connection:
        rows = connection.execute(
            """
            SELECT c.id, c.title, c.created_at, c.updated_at
            FROM conversations AS c
            WHERE ? = ''
               OR instr(lower(c.title), lower(?)) > 0
               OR EXISTS (
                    SELECT 1 FROM messages AS m
                    WHERE m.conversation_id = c.id
                      AND instr(lower(m.content), lower(?)) > 0
               )
            ORDER BY c.updated_at DESC
            """,
            (query, query, query),
        ).fetchall()
    return {"conversations": [dict(row) for row in rows]}


@app.post("/api/conversations", status_code=201)
def create_conversation(request: ConversationCreate) -> dict:
    conversation_id = uuid.uuid4().hex
    now = utc_now()
    title = request.title.strip()[:80] or "New conversation"
    with db_connection() as connection:
        connection.execute(
            "INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (conversation_id, title, now, now),
        )
    return {"id": conversation_id, "title": title, "created_at": now, "updated_at": now}


@app.patch("/api/conversations/{conversation_id}")
def rename_conversation(conversation_id: str, request: ConversationRename) -> dict:
    title = request.title.strip()
    if not title:
        raise HTTPException(status_code=422, detail="Conversation title cannot be empty.")
    title = title[:80]
    now = utc_now()
    with db_connection() as connection:
        cursor = connection.execute(
            "UPDATE conversations SET title = ?, updated_at = ? WHERE id = ?",
            (title, now, conversation_id),
        )
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Conversation not found.")
        row = connection.execute(
            "SELECT id, title, created_at, updated_at FROM conversations WHERE id = ?",
            (conversation_id,),
        ).fetchone()
    return dict(row)


@app.delete("/api/conversations/{conversation_id}")
def delete_conversation(conversation_id: str) -> dict:
    with db_connection() as connection:
        cursor = connection.execute(
            "DELETE FROM conversations WHERE id = ?", (conversation_id,)
        )
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Conversation not found.")
    return {"success": True}


@app.get("/api/conversations/{conversation_id}")
def get_conversation(conversation_id: str) -> dict:
    with db_connection() as connection:
        conversation = connection.execute(
            "SELECT id, title, created_at, updated_at FROM conversations WHERE id = ?",
            (conversation_id,),
        ).fetchone()
        if conversation is None:
            raise HTTPException(status_code=404, detail="Conversation not found.")
        rows = connection.execute(
            """
            SELECT id, role, content, reasoning_text, metrics_json, created_at
            FROM messages WHERE conversation_id = ? ORDER BY created_at, rowid
            """,
            (conversation_id,),
        ).fetchall()
    messages = [
        {
            "id": row["id"],
            "role": row["role"],
            "content": row["content"],
            "reasoning": row["reasoning_text"] or "",
            "metrics": decode_json(row["metrics_json"], None),
            "created_at": row["created_at"],
        }
        for row in rows
    ]
    return {"conversation": dict(conversation), "messages": messages}


@app.post("/api/conversations/{conversation_id}/messages", status_code=201)
def save_message(conversation_id: str, request: StoredMessageCreate) -> dict:
    message_id = uuid.uuid4().hex
    now = utc_now()
    with db_connection() as connection:
        conversation = connection.execute(
            "SELECT title FROM conversations WHERE id = ?", (conversation_id,)
        ).fetchone()
        if conversation is None:
            raise HTTPException(status_code=404, detail="Conversation not found.")
        connection.execute(
            """
            INSERT INTO messages (id, conversation_id, role, content, reasoning_text, metrics_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                message_id, conversation_id, request.role, request.content, request.reasoning,
                json.dumps(request.metrics) if request.metrics is not None else None, now,
            ),
        )
        title = conversation["title"]
        if request.role == "user" and title == "New conversation":
            first_line = request.content.strip().splitlines()[0]
            title = first_line[:77] + "..." if len(first_line) > 80 else first_line
            connection.execute("UPDATE conversations SET title = ? WHERE id = ?", (title, conversation_id))
        connection.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conversation_id))
    return {"id": message_id, "role": request.role, "content": request.content, "created_at": now}


@app.get("/api/lab/tests")
def list_lab_tests() -> dict:
    with db_connection() as connection:
        rows = connection.execute(
            "SELECT id, name, category, prompt, system_prompt, is_builtin, created_at, updated_at FROM lab_tests ORDER BY is_builtin DESC, category, name"
        ).fetchall()
    return {"tests": [dict(row) for row in rows]}


@app.post("/api/lab/tests", status_code=201)
def create_lab_test(request: LabTestCreate) -> dict:
    name = request.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Test name cannot be empty.")
    if not request.prompt.strip():
        raise HTTPException(status_code=422, detail="Test prompt cannot be empty.")
    category = request.category.strip() or "Custom"
    test_id = uuid.uuid4().hex
    now = utc_now()
    with db_connection() as connection:
        connection.execute(
            """
            INSERT INTO lab_tests (id, name, category, prompt, system_prompt, is_builtin, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (test_id, name[:80], category[:40], request.prompt, request.system_prompt, now, now),
        )
    return {
        "id": test_id, "name": name[:80], "category": category[:40],
        "prompt": request.prompt, "system_prompt": request.system_prompt, "is_builtin": 0,
        "created_at": now, "updated_at": now,
    }


@app.patch("/api/lab/tests/{test_id}")
def update_lab_test(test_id: str, request: LabTestCreate) -> dict:
    name = request.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Test name cannot be empty.")
    if not request.prompt.strip():
        raise HTTPException(status_code=422, detail="Test prompt cannot be empty.")
    category = request.category.strip() or "Custom"
    now = utc_now()
    with db_connection() as connection:
        existing = connection.execute(
            "SELECT is_builtin FROM lab_tests WHERE id = ?", (test_id,)
        ).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Test not found.")
        if existing["is_builtin"]:
            raise HTTPException(status_code=400, detail="Built-in tests cannot be edited.")
        connection.execute(
            """
            UPDATE lab_tests
            SET name = ?, category = ?, prompt = ?, system_prompt = ?, updated_at = ?
            WHERE id = ?
            """,
            (name[:80], category[:40], request.prompt, request.system_prompt, now, test_id),
        )
        row = connection.execute(
            "SELECT id, name, category, prompt, system_prompt, is_builtin, created_at, updated_at FROM lab_tests WHERE id = ?",
            (test_id,),
        ).fetchone()
    return dict(row)


@app.delete("/api/lab/tests/{test_id}")
def delete_lab_test(test_id: str) -> dict:
    with db_connection() as connection:
        row = connection.execute("SELECT is_builtin FROM lab_tests WHERE id = ?", (test_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Test not found.")
        if row["is_builtin"]:
            raise HTTPException(status_code=400, detail="Built-in tests cannot be deleted.")
        connection.execute("DELETE FROM lab_tests WHERE id = ?", (test_id,))
    return {"success": True}


@app.get("/api/lab/runs")
def list_lab_runs() -> dict:
    with db_connection() as connection:
        rows = connection.execute(
            """
            SELECT id, test_id, test_name, model_key, model_name, prompt, system_prompt,
                   response_text, reasoning_text, settings_json, metrics_json, rating,
                   notes, status, created_at
            FROM lab_runs ORDER BY created_at DESC LIMIT 100
            """
        ).fetchall()
    runs = []
    for row in rows:
        item = dict(row)
        item["settings"] = decode_json(item.pop("settings_json"), {})
        item["metrics"] = decode_json(item.pop("metrics_json"), {})
        runs.append(item)
    return {"runs": runs}


@app.patch("/api/lab/runs/{run_id}")
def update_lab_run_feedback(run_id: str, request: LabFeedbackRequest) -> dict:
    with db_connection() as connection:
        result = connection.execute(
            "UPDATE lab_runs SET rating = ?, notes = ? WHERE id = ?",
            (request.rating, request.notes, run_id),
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Test run not found.")
    return {"success": True}


def store_lab_run(request: LabRunRequest, model_name: str, response_text: str,
                  reasoning_text: str, settings: dict, metrics: dict, status: str) -> str:
    run_id = uuid.uuid4().hex
    now = utc_now()
    with db_connection() as connection:
        connection.execute(
            """
            INSERT INTO lab_runs (
                id, test_id, test_name, model_key, model_name, prompt, system_prompt,
                response_text, reasoning_text, settings_json, metrics_json, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id, request.test_id, request.test_name, request.model, model_name,
                request.prompt, request.system_prompt, response_text, reasoning_text,
                json.dumps(settings), json.dumps(metrics), status, now,
            ),
        )
    return run_id


@app.post("/api/lab/run")
async def run_lab_test(request: LabRunRequest) -> StreamingResponse:
    snapshot = await get_runtime_snapshot()
    if not snapshot["connected"]:
        raise HTTPException(status_code=503, detail="The model server is not connected.")
    model_info = next((item for item in snapshot["models"] if item["id"] == request.model), None)
    if model_info is None:
        raise HTTPException(status_code=404, detail="That model is not available in the connected runtime.")
    if model_info.get("type") != "llm":
        raise HTTPException(
            status_code=400,
            detail="The Model Lab currently tests text-generation LLMs. Embedding and decision models need separate test workflows.",
        )
    if not model_info.get("is_loaded"):
        raise HTTPException(status_code=409, detail="Load this model before running a test.")

    async def event_stream():
        started_at = perf_counter()
        resource_tracking = start_resource_tracking()
        prompt_started_at = None
        prompt_ended_at = None
        first_output_at = None
        model_load_time = None
        response_text = ""
        reasoning_text = ""
        stats = {}
        error_message = None
        loaded_instances = model_info.get("loaded_instances") or []
        loaded_config = loaded_instances[0].get("config", {}) if loaded_instances else {}
        model_reasoning = model_info.get("reasoning") or {}
        unsupported_settings = []
        if snapshot["api_mode"] == "openai_compatible":
            if request.top_k is not None:
                unsupported_settings.append("top_k")
            if request.min_p is not None:
                unsupported_settings.append("min_p")
            if request.repeat_penalty != 1.0:
                unsupported_settings.append("repeat_penalty")
            if request.reasoning != "auto":
                unsupported_settings.append("reasoning")
            if request.context_length is not None:
                unsupported_settings.append("context_length")

        settings = {
            "runtime_api": snapshot["api_mode"],
            "unsupported_settings": unsupported_settings,
            "temperature": request.temperature,
            "top_p": request.top_p,
            "top_k": request.top_k,
            "min_p": request.min_p,
            "repeat_penalty": request.repeat_penalty,
            "max_output_tokens": request.max_output_tokens,
            "reasoning_requested": request.reasoning,
            "reasoning_default": model_reasoning.get("default"),
            "context_length": request.context_length or loaded_config.get("context_length"),
            "loaded_model_config": loaded_config,
            "model_parameters": model_info.get("parameters"),
            "model_quantization": model_info.get("quantization"),
            "model_architecture": model_info.get("architecture"),
            "system_prompt": request.system_prompt,
            "model_load_metrics": request.model_load_metrics,
        }

        cancelled = False
        try:
            if snapshot["api_mode"] == "lm_studio_native":
                body = {
                    "model": request.model,
                    "input": request.prompt,
                    "stream": True,
                    "store": False,
                    "temperature": request.temperature,
                    "top_p": request.top_p,
                    "repeat_penalty": request.repeat_penalty,
                    "max_output_tokens": request.max_output_tokens,
                }
                if request.top_k is not None:
                    body["top_k"] = request.top_k
                if request.min_p is not None:
                    body["min_p"] = request.min_p
                if request.system_prompt.strip():
                    body["system_prompt"] = request.system_prompt
                if request.reasoning != "auto":
                    body["reasoning"] = request.reasoning
                if request.context_length is not None:
                    body["context_length"] = request.context_length

                try:
                    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
                        async with client.stream(
                            "POST", f"{MODEL_SERVER_URL}/api/v1/chat",
                            headers=model_server_headers(), json=body,
                        ) as response:
                            if response.is_error:
                                detail = (await response.aread()).decode("utf-8", errors="replace")
                                error_message = detail or f"LM Studio returned HTTP {response.status_code}."
                                yield make_event({"type": "error", "message": error_message})
                            else:
                                async for line in response.aiter_lines():
                                    if not line.startswith("data:"):
                                        continue
                                    raw = line.partition(":")[2].strip()
                                    if not raw:
                                        continue
                                    try:
                                        event = json.loads(raw)
                                    except json.JSONDecodeError:
                                        continue
                                    sample_resource_tracking(resource_tracking)
                                    kind = event.get("type", "")

                                    if kind == "model_load.start":
                                        yield make_event({"type": "progress", "stage": "model_load", "progress": 0, "label": "Loading model"})
                                    elif kind == "model_load.progress":
                                        yield make_event({"type": "progress", "stage": "model_load", "progress": event.get("progress", 0), "label": "Loading model"})
                                    elif kind == "model_load.end":
                                        model_load_time = event.get("load_time_seconds")
                                        yield make_event({"type": "progress", "stage": "model_load", "progress": 1, "label": "Model loaded", "duration_seconds": model_load_time})
                                    elif kind == "prompt_processing.start":
                                        prompt_started_at = perf_counter()
                                        yield make_event({"type": "progress", "stage": "prompt_processing", "progress": 0, "label": "Processing prompt"})
                                    elif kind == "prompt_processing.progress":
                                        yield make_event({"type": "progress", "stage": "prompt_processing", "progress": event.get("progress", 0), "label": "Processing prompt"})
                                    elif kind == "prompt_processing.end":
                                        prompt_ended_at = perf_counter()
                                        yield make_event({"type": "progress", "stage": "prompt_processing", "progress": 1, "label": "Prompt processed"})
                                    elif kind == "reasoning.delta":
                                        fragment = event.get("content", "")
                                        if fragment:
                                            if first_output_at is None:
                                                first_output_at = perf_counter()
                                            reasoning_text += fragment
                                            yield make_event({"type": "reasoning", "content": fragment})
                                    elif kind == "message.delta":
                                        fragment = event.get("content", "")
                                        if fragment:
                                            if first_output_at is None:
                                                first_output_at = perf_counter()
                                            response_text += fragment
                                            yield make_event({"type": "delta", "content": fragment})
                                    elif kind == "error":
                                        error = event.get("error") or {}
                                        error_message = error.get("message") or event.get("message") or "The model reported an error."
                                        yield make_event({"type": "error", "message": error_message})
                                    elif kind == "chat.end":
                                        result = event.get("result") or {}
                                        stats = result.get("stats") or {}
                                        # Fill gaps from the final aggregate if a runtime omitted any deltas.
                                        aggregate_message = "".join(
                                            output.get("content", "")
                                            for output in result.get("output") or []
                                            if output.get("type") == "message"
                                        )
                                        aggregate_reasoning = "".join(
                                            output.get("content", "")
                                            for output in result.get("output") or []
                                            if output.get("type") == "reasoning"
                                        )
                                        response_text, missing_message = merge_stream_aggregate(response_text, aggregate_message)
                                        reasoning_text, missing_reasoning = merge_stream_aggregate(reasoning_text, aggregate_reasoning)
                                        if missing_message:
                                            yield make_event({"type": "delta", "content": missing_message})
                                        if missing_reasoning:
                                            yield make_event({"type": "reasoning", "content": missing_reasoning})
                except httpx.HTTPError as error:
                    error_message = f"LM Studio request failed: {error}"
                    yield make_event({"type": "error", "message": error_message})
            else:
                body = {
                    "model": request.model,
                    "messages": (
                        ([{"role": "system", "content": request.system_prompt}] if request.system_prompt.strip() else [])
                        + [{"role": "user", "content": request.prompt}]
                    ),
                    "stream": True,
                    "stream_options": {"include_usage": True},
                    "temperature": request.temperature,
                    "top_p": request.top_p,
                    "max_tokens": request.max_output_tokens,
                }
                try:
                    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
                        async with client.stream(
                            "POST", f"{MODEL_SERVER_URL}/v1/chat/completions",
                            headers=model_server_headers(), json=body,
                        ) as response:
                            if response.is_error:
                                detail = (await response.aread()).decode("utf-8", errors="replace")
                                error_message = detail or f"Runtime returned HTTP {response.status_code}."
                                yield make_event({"type": "error", "message": error_message})
                            else:
                                async for line in response.aiter_lines():
                                    if not line.startswith("data:"):
                                        continue
                                    raw = line.partition(":")[2].strip()
                                    if raw == "[DONE]":
                                        break
                                    if not raw:
                                        continue
                                    try:
                                        chunk = json.loads(raw)
                                    except json.JSONDecodeError:
                                        continue
                                    sample_resource_tracking(resource_tracking)
                                    if isinstance(chunk.get("usage"), dict):
                                        usage = chunk["usage"]
                                        stats = {
                                            "input_tokens": usage.get("prompt_tokens"),
                                            "total_output_tokens": usage.get("completion_tokens"),
                                            "tokens_per_second": None,
                                            "time_to_first_token_seconds": None,
                                        }
                                    choices = chunk.get("choices") or []
                                    if choices:
                                        delta = choices[0].get("delta") or {}
                                        thought = delta.get("reasoning") or delta.get("reasoning_content") or ""
                                        text_delta = delta.get("content") or ""
                                        if thought:
                                            if first_output_at is None:
                                                first_output_at = perf_counter()
                                            reasoning_text += thought
                                            yield make_event({"type": "reasoning", "content": thought})
                                        if text_delta:
                                            if first_output_at is None:
                                                first_output_at = perf_counter()
                                            response_text += text_delta
                                            yield make_event({"type": "delta", "content": text_delta})
                except httpx.HTTPError as error:
                    error_message = f"Runtime request failed: {error}"
                    yield make_event({"type": "error", "message": error_message})


        except asyncio.CancelledError:
            cancelled = True
            raise
        except GeneratorExit:
            cancelled = True
            raise
        except Exception as error:
            error_message = f"Test stream failed: {error}"
            raise
        finally:
            finished_at = perf_counter()
            resource_metrics = finish_resource_tracking(resource_tracking)
            prompt_processing_ms = (
                round((prompt_ended_at - prompt_started_at) * 1000, 1)
                if prompt_started_at is not None and prompt_ended_at is not None else None
            )
            elapsed_after_first_output = (
                finished_at - first_output_at if first_output_at is not None else None
            )
            total_output_tokens = stats.get("total_output_tokens")
            reasoning_output_tokens = stats.get("reasoning_output_tokens")
            input_tokens = stats.get("input_tokens")
            tokens_per_second = stats.get("tokens_per_second")
            if not isinstance(tokens_per_second, (int, float)) or tokens_per_second <= 0:
                tokens_per_second = None
            ttft_seconds = stats.get("time_to_first_token_seconds")
            if not isinstance(ttft_seconds, (int, float)) and first_output_at is not None:
                ttft_seconds = first_output_at - started_at

            metrics = {
                "input_tokens": input_tokens,
                "total_output_tokens": total_output_tokens,
                "reasoning_output_tokens": reasoning_output_tokens,
                "visible_output_tokens": (
                    max(0, total_output_tokens - reasoning_output_tokens)
                    if isinstance(total_output_tokens, int) and isinstance(reasoning_output_tokens, int)
                    else None
                ),
                "tokens_per_second": tokens_per_second,
                "time_to_first_token_ms": round(ttft_seconds * 1000, 1) if isinstance(ttft_seconds, (int, float)) else None,
                "prompt_processing_ms": prompt_processing_ms,
                "prompt_tokens_per_second": (
                    round(input_tokens / (prompt_processing_ms / 1000), 2)
                    if isinstance(input_tokens, int) and prompt_processing_ms else None
                ),
                "generation_duration_ms": (
                    round((total_output_tokens / tokens_per_second) * 1000, 1)
                    if isinstance(total_output_tokens, int) and isinstance(tokens_per_second, (int, float)) and tokens_per_second > 0
                    else (round(elapsed_after_first_output * 1000, 1) if elapsed_after_first_output is not None else None)
                ),
                "model_load_time_ms": round(model_load_time * 1000, 1) if isinstance(model_load_time, (int, float)) else None,
                "total_duration_ms": round((finished_at - started_at) * 1000, 1),
                "runtime_api": snapshot["api_mode"],
                "unsupported_settings": unsupported_settings,
                "usage_available": input_tokens is not None or total_output_tokens is not None,
                **resource_metrics,
            }

            status = "cancelled" if cancelled else ("error" if error_message else "complete")
            run_id = store_lab_run(
                request, model_info["name"], response_text, reasoning_text, settings, metrics, status
            )

        yield make_event({"type": "metrics", "metrics": metrics})
        yield make_event({"type": "run_saved", "run_id": run_id})
        yield make_event({"type": "done", "error": error_message})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/chat/stream")
async def chat_stream(request: ChatRequest) -> StreamingResponse:
    snapshot = await get_runtime_snapshot()
    if not snapshot["connected"]:
        raise HTTPException(status_code=503, detail="The model server is not connected.")

    async def event_stream():
        request_started = perf_counter()
        first_generated_at = None
        prompt_started_at = None
        prompt_ended_at = None
        usage = {}
        response_text = ""
        reasoning_text = ""
        tool_calls: list[dict] = []
        error_message = None
        native_response_id = None
        integration_ids = snapshot.get("integrations") or []
        integration_count = 0
        integration_tool_count = 0
        chat_settings = request.settings
        unsupported_settings = []
        if snapshot["api_mode"] == "openai_compatible":
            if chat_settings.reasoning_budget_tokens is not None:
                unsupported_settings.append("reasoning_budget_tokens")
            if chat_settings.top_k is not None:
                unsupported_settings.append("top_k")
            if chat_settings.min_p is not None:
                unsupported_settings.append("min_p")
            if chat_settings.repeat_penalty != 1.0:
                unsupported_settings.append("repeat_penalty")

        if snapshot["api_mode"] == "lm_studio_native" and (
            chat_settings.reasoning_budget_tokens is not None
        ):
            if not LMSTUDIO_CHAT_WORKER.is_file():
                error_message = "The LM Studio SDK chat worker is missing from this installation. Re-run setup.bat to restore frontend dependencies and worker files."
                yield make_event({"type": "error", "message": error_message})
            else:
                node_binary = os.getenv("NODE_BINARY", "").strip() or shutil.which("node")
                if not node_binary:
                    error_message = "Node.js was not found. Install Node.js 22.12 or newer, then rerun setup.bat."
                    yield make_event({"type": "error", "message": error_message})
                else:
                    worker_process = None
                    stderr_task = None
                    worker_error_seen = False
                    worker_summary_seen = False
                    try:
                        worker_input = {
                            "base_url": MODEL_SERVER_URL,
                            "api_token": active_runtime_api_key() or None,
                            "model": request.model,
                            "messages": [message.model_dump() for message in request.messages],
                            "settings": chat_settings.model_dump(),
                            "integrations": integration_ids,
                        }
                        worker_process = await asyncio.create_subprocess_exec(
                            node_binary,
                            str(LMSTUDIO_CHAT_WORKER),
                            cwd=str(FRONTEND_DIR),
                            stdin=asyncio.subprocess.PIPE,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        stderr_task = asyncio.create_task(worker_process.stderr.read())
                        worker_process.stdin.write(
                            json.dumps(worker_input, ensure_ascii=False).encode("utf-8")
                        )
                        await worker_process.stdin.drain()
                        worker_process.stdin.close()

                        async for raw_line in worker_process.stdout:
                            line = raw_line.decode("utf-8", errors="replace").strip()
                            if not line:
                                continue
                            try:
                                event = json.loads(line)
                            except json.JSONDecodeError:
                                continue
                            kind = event.get("type", "")
                            if kind == "ready":
                                integration_count = int(event.get("integration_count") or 0)
                                integration_tool_count = int(event.get("tool_count") or 0)
                            elif kind == "delta":
                                fragment = event.get("content", "")
                                if fragment:
                                    if first_generated_at is None:
                                        first_generated_at = perf_counter()
                                    response_text += fragment
                                    yield make_event({"type": "delta", "content": fragment})
                            elif kind == "reasoning":
                                fragment = event.get("content", "")
                                if fragment:
                                    if first_generated_at is None:
                                        first_generated_at = perf_counter()
                                    reasoning_text += fragment
                                    yield make_event({"type": "reasoning", "content": fragment})
                            elif kind == "tool_call":
                                call = event.get("call") or {}
                                call_id = call.get("call_id")
                                existing = next(
                                    (index for index, item in enumerate(tool_calls)
                                     if item.get("call_id") == call_id),
                                    None,
                                )
                                if existing is None:
                                    tool_calls.append(call)
                                else:
                                    tool_calls[existing] = {**tool_calls[existing], **call}
                                yield make_event({"type": "tool_call", "call": call})
                            elif kind == "summary":
                                worker_summary_seen = True
                                summary_usage = event.get("usage")
                                if isinstance(summary_usage, dict):
                                    usage.update(summary_usage)
                                integration_count = int(
                                    event.get("integration_count", integration_count) or 0
                                )
                                integration_tool_count = int(
                                    event.get("tool_count", integration_tool_count) or 0
                                )
                                summary_calls = event.get("tool_calls")
                                if isinstance(summary_calls, list):
                                    tool_calls = summary_calls
                            elif kind == "warning":
                                yield make_event({
                                    "type": "warning",
                                    "message": event.get("message") or "An MCP integration is unavailable for this response.",
                                })
                            elif kind == "error":
                                worker_error_seen = True
                                error_message = event.get("message") or "LM Studio SDK chat failed."
                                yield make_event({"type": "error", "message": error_message})

                        return_code = await worker_process.wait()
                        stderr_output = await stderr_task
                        if return_code != 0 and not worker_error_seen:
                            details = stderr_output.decode("utf-8", errors="replace").strip()
                            error_message = details[-3000:] or (
                                f"LM Studio SDK chat worker exited with code {return_code}."
                            )
                            yield make_event({"type": "error", "message": error_message})
                        elif return_code == 0 and not worker_summary_seen:
                            error_message = "The LM Studio SDK worker exited without a final response summary."
                            yield make_event({"type": "error", "message": error_message})
                    except asyncio.CancelledError:
                        if worker_process is not None and worker_process.returncode is None:
                            worker_process.terminate()
                            await worker_process.wait()
                        raise
                    except (OSError, RuntimeError, ValueError) as error:
                        error_message = f"Could not run the LM Studio SDK chat worker: {error}"
                        yield make_event({"type": "error", "message": error_message})
        elif snapshot["api_mode"] == "lm_studio_native":
            state = get_native_chat_state(request.conversation_id)
            continuing = bool(state["response_id"] and state["model_id"] == request.model)
            start_index = state["message_count"] if continuing else 0
            native_input = format_native_chat_input(request.messages, start_index)
            body = {
                "model": request.model,
                "input": native_input,
                "stream": True,
                "store": True,
                "temperature": chat_settings.temperature,
                "top_p": chat_settings.top_p,
                "repeat_penalty": chat_settings.repeat_penalty,
                "max_output_tokens": chat_settings.max_output_tokens,
            }
            if integration_ids:
                body["integrations"] = integration_ids
                integration_count = len(integration_ids)
            if chat_settings.system_prompt.strip():
                body["system_prompt"] = chat_settings.system_prompt
            if chat_settings.top_k is not None:
                body["top_k"] = chat_settings.top_k
            if chat_settings.min_p is not None:
                body["min_p"] = chat_settings.min_p
            if continuing:
                body["previous_response_id"] = state["response_id"]

            async def native_events(client, payload):
                # Recover stale state and isolate denied MCP servers without sacrificing the chat.
                working = dict(payload)
                configured_integrations = list(working.get("integrations") or [])
                max_attempts = len(configured_integrations) + 2
                for _attempt in range(max_attempts):
                    async with client.stream(
                        "POST", f"{MODEL_SERVER_URL}/api/v1/chat",
                        headers=model_server_headers(), json=working,
                    ) as response:
                        if response.is_error:
                            detail = (await response.aread()).decode("utf-8", errors="replace")
                            if (
                                working.get("previous_response_id")
                                and is_stale_native_response_error(response.status_code, detail)
                            ):
                                working.pop("previous_response_id", None)
                                working["input"] = format_native_chat_input(request.messages, 0)
                                continue

                            denied_plugin = denied_mcp_integration(detail)
                            current_integrations = list(working.get("integrations") or [])
                            if denied_plugin and denied_plugin in current_integrations:
                                remaining_integrations = [
                                    plugin_id for plugin_id in current_integrations
                                    if plugin_id != denied_plugin
                                ]
                                if remaining_integrations:
                                    working["integrations"] = remaining_integrations
                                else:
                                    working.pop("integrations", None)
                                nonlocal integration_count
                                integration_count = len(remaining_integrations)
                                yield {
                                    "type": "warning",
                                    "integration_id": denied_plugin,
                                    "message": (
                                        f'LM Studio denied MCP integration "{denied_plugin}". '
                                        "Workspace is continuing this model response without that integration; "
                                        "other configured integrations remain available."
                                    ),
                                }
                                continue

                            error_message = detail or f"LM Studio returned HTTP {response.status_code}."
                            error_message = format_mcp_permission_error(error_message)
                            yield {"type": "error", "message": error_message}
                            return
                        async for line in response.aiter_lines():
                            if not line.startswith("data:"):
                                continue
                            raw = line.partition(":")[2].strip()
                            if not raw:
                                continue
                            try:
                                yield json.loads(raw)
                            except json.JSONDecodeError:
                                continue
                        return
                yield {"type": "error", "message": "LM Studio could not complete the chat retry."}


            try:
                async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
                    async for event in native_events(client, body):
                        kind = event.get("type", "")

                        if kind == "prompt_processing.start":
                            prompt_started_at = perf_counter()
                        elif kind == "prompt_processing.end":
                            prompt_ended_at = perf_counter()
                        elif kind == "reasoning.delta":
                            fragment = event.get("content", "")
                            if fragment:
                                if first_generated_at is None:
                                    first_generated_at = perf_counter()
                                reasoning_text += fragment
                                yield make_event({"type": "reasoning", "content": fragment})
                        elif kind == "message.delta":
                            fragment = event.get("content", "")
                            if fragment:
                                if first_generated_at is None:
                                    first_generated_at = perf_counter()
                                response_text += fragment
                                yield make_event({"type": "delta", "content": fragment})
                        elif kind in {"tool_call.start", "tool_call.arguments", "tool_call.success", "tool_call.failure"}:
                            if first_generated_at is None:
                                first_generated_at = perf_counter()
                            tool_name = event.get("tool") or (event.get("metadata") or {}).get("tool_name") or "Unknown tool"
                            if kind == "tool_call.start":
                                call = {
                                    "call_id": str(len(tool_calls)),
                                    "tool": tool_name,
                                    "provider_info": event.get("provider_info") or {},
                                    "status": "running",
                                }
                                tool_calls.append(call)
                            else:
                                call = next(
                                    (item for item in reversed(tool_calls) if item["tool"] == tool_name and item["status"] == "running"),
                                    None,
                                )
                                if call is None:
                                    call = {
                                        "call_id": str(len(tool_calls)),
                                        "tool": tool_name,
                                        "provider_info": event.get("provider_info") or {},
                                        "status": "running",
                                    }
                                    tool_calls.append(call)
                            if kind == "tool_call.arguments":
                                call["arguments"] = event.get("arguments")
                            elif kind == "tool_call.success":
                                call["arguments"] = event.get("arguments", call.get("arguments"))
                                call["output"] = str(event.get("output", ""))[:12000]
                                call["status"] = "complete"
                            elif kind == "tool_call.failure":
                                call["reason"] = event.get("reason") or "The tool call failed."
                                call["metadata"] = event.get("metadata") or {}
                                call["status"] = "failed"
                            yield make_event({"type": "tool_call", "call": call})
                        elif kind == "warning":
                            yield make_event(event)
                        elif kind == "error":
                            error = event.get("error") or {}
                            error_message = error.get("message") or event.get("message") or "The model reported an error."
                            yield make_event({"type": "error", "message": error_message})
                        elif kind == "chat.end":
                            result = event.get("result") or {}
                            usage = result.get("stats") or {}
                            aggregate_message = "".join(
                                output.get("content", "")
                                for output in result.get("output") or []
                                if output.get("type") == "message"
                            )
                            aggregate_reasoning = "".join(
                                output.get("content", "")
                                for output in result.get("output") or []
                                if output.get("type") == "reasoning"
                            )
                            response_text, missing_message = merge_stream_aggregate(response_text, aggregate_message)
                            reasoning_text, missing_reasoning = merge_stream_aggregate(reasoning_text, aggregate_reasoning)
                            if missing_message:
                                yield make_event({"type": "delta", "content": missing_message})
                            if missing_reasoning:
                                yield make_event({"type": "reasoning", "content": missing_reasoning})

                            aggregate_tools = [
                                {
                                    "call_id": str(index),
                                    "tool": item.get("tool") or "Unknown tool",
                                    "arguments": item.get("arguments"),
                                    "output": str(item.get("output", ""))[:12000],
                                    "provider_info": item.get("provider_info") or {},
                                    "status": "complete",
                                }
                                for index, item in enumerate(result.get("output") or [])
                                if item.get("type") == "tool_call"
                            ]
                            if aggregate_tools:
                                for index, aggregate_call in enumerate(aggregate_tools):
                                    if index < len(tool_calls):
                                        streamed_call = tool_calls[index]
                                        call_id = streamed_call.get("call_id", str(index))
                                        status = streamed_call.get("status")
                                        merged_call = {**streamed_call, **aggregate_call, "call_id": call_id}
                                        if status == "failed":
                                            merged_call["status"] = "failed"
                                            if streamed_call.get("reason"):
                                                merged_call["reason"] = streamed_call["reason"]
                                        else:
                                            merged_call["status"] = "complete"
                                        tool_calls[index] = merged_call
                                    else:
                                        tool_calls.append(aggregate_call)
                                for call in tool_calls:
                                    if call.get("status") == "running":
                                        call["status"] = "interrupted"
                                        call.setdefault("reason", "The chat ended before this tool call returned a result.")
                                    yield make_event({"type": "tool_call", "call": call})

                            native_response_id = result.get("response_id")
                            if native_response_id:
                                save_native_chat_state(
                                    request.conversation_id,
                                    native_response_id,
                                    request.model,
                                    len(request.messages) + 1,
                                )
            except httpx.HTTPError as error:
                error_message = f"LM Studio request failed: {error}"
                yield make_event({"type": "error", "message": error_message})
        else:
            chat_messages = [message.model_dump() for message in request.messages]
            if chat_settings.system_prompt.strip():
                chat_messages.insert(0, {"role": "system", "content": chat_settings.system_prompt})
            body = {
                "model": request.model,
                "messages": chat_messages,
                "stream": True,
                "stream_options": {"include_usage": True},
                "temperature": chat_settings.temperature,
                "top_p": chat_settings.top_p,
                "max_tokens": chat_settings.max_output_tokens,
            }
            try:
                async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
                    async with client.stream(
                        "POST", f"{MODEL_SERVER_URL}/v1/chat/completions",
                        headers=model_server_headers(), json=body,
                    ) as response:
                        if response.is_error:
                            detail = (await response.aread()).decode("utf-8", errors="replace")
                            error_message = detail or f"Runtime returned HTTP {response.status_code}."
                            yield make_event({"type": "error", "message": error_message})
                        else:
                            async for line in response.aiter_lines():
                                if not line.startswith("data:"):
                                    continue
                                raw = line.partition(":")[2].strip()
                                if raw == "[DONE]":
                                    break
                                if not raw:
                                    continue
                                try:
                                    chunk = json.loads(raw)
                                except json.JSONDecodeError:
                                    continue
                                if isinstance(chunk.get("usage"), dict):
                                    usage = chunk["usage"]
                                choices = chunk.get("choices") or []
                                if not choices:
                                    continue
                                delta = choices[0].get("delta") or {}
                                thought = delta.get("reasoning") or delta.get("reasoning_content") or ""
                                if thought:
                                    if first_generated_at is None:
                                        first_generated_at = perf_counter()
                                    reasoning_text += thought
                                    yield make_event({"type": "reasoning", "content": thought})
                                text_delta = delta.get("content") or ""
                                if text_delta:
                                    if first_generated_at is None:
                                        first_generated_at = perf_counter()
                                    response_text += text_delta
                                    yield make_event({"type": "delta", "content": text_delta})
            except httpx.HTTPError as error:
                error_message = f"Runtime request failed: {error}"
                yield make_event({"type": "error", "message": error_message})

        finished = perf_counter()
        elapsed = finished - request_started
        if snapshot["api_mode"] == "lm_studio_native":
            prompt_tokens = usage.get("input_tokens")
            completion_tokens = usage.get("total_output_tokens")
            tokens_per_second = usage.get("tokens_per_second")
            prompt_ms = (
                float(usage["prompt_processing_ms"])
                if isinstance(usage.get("prompt_processing_ms"), (int, float))
                else ((prompt_ended_at - prompt_started_at) * 1000
                      if prompt_started_at is not None and prompt_ended_at is not None else None)
            )
            time_to_first_ms = (
                round(float(usage["time_to_first_token_seconds"]) * 1000, 1)
                if isinstance(usage.get("time_to_first_token_seconds"), (int, float))
                else (round((first_generated_at - request_started) * 1000, 1) if first_generated_at else None)
            )
            generation_ms = (
                round((completion_tokens / tokens_per_second) * 1000, 1)
                if isinstance(completion_tokens, (int, float)) and isinstance(tokens_per_second, (int, float)) and tokens_per_second > 0
                else (round((finished - first_generated_at) * 1000, 1) if first_generated_at else None)
            )
        else:
            completion_tokens = usage.get("completion_tokens") if usage else None
            prompt_tokens = usage.get("prompt_tokens") if usage else None
            tokens_per_second = (
                round(completion_tokens / (finished - first_generated_at), 2)
                if isinstance(completion_tokens, int) and first_generated_at and finished > first_generated_at
                else None
            )
            prompt_ms = None
            time_to_first_ms = round((first_generated_at - request_started) * 1000, 1) if first_generated_at else None
            generation_ms = round((finished - first_generated_at) * 1000, 1) if first_generated_at else None

        completion_details = usage.get("completion_tokens_details")
        if not isinstance(completion_details, dict):
            completion_details = {}
        reasoning_output_tokens = usage.get("reasoning_output_tokens")
        if reasoning_output_tokens is None:
            reasoning_output_tokens = completion_details.get("reasoning_tokens")

        metrics = {
            "input_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_output_tokens": completion_tokens,
            "reasoning_output_tokens": reasoning_output_tokens,
            "visible_output_tokens": (
                max(0, completion_tokens - reasoning_output_tokens)
                if isinstance(completion_tokens, int) and isinstance(reasoning_output_tokens, int)
                else None
            ),
            "prompt_processing_ms": round(prompt_ms, 1) if prompt_ms is not None else None,
            "time_to_first_token_ms": time_to_first_ms,
            "generation_duration_ms": generation_ms,
            "tokens_per_second": round(float(tokens_per_second), 2) if isinstance(tokens_per_second, (int, float)) else None,
            "output_tokens_per_second": round(float(tokens_per_second), 2) if isinstance(tokens_per_second, (int, float)) else None,
            "total_duration_ms": round(elapsed * 1000, 1),
            "runtime_api": snapshot["api_mode"],
            "integrations_available": integration_count if snapshot["api_mode"] == "lm_studio_native" else 0,
            "integrations_configured": len(integration_ids) if snapshot["api_mode"] == "lm_studio_native" else 0,
            "integration_tools_available": integration_tool_count,
            "tool_calls": tool_calls,
            "unsupported_settings": unsupported_settings,
            "usage_available": prompt_tokens is not None or completion_tokens is not None,
        }
        yield make_event({"type": "metrics", "metrics": metrics})
        yield make_event({"type": "done", "error": error_message})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
