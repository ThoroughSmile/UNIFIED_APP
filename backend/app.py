import asyncio
import hmac
import io
import json
import os
import sqlite3
import threading
import traceback
import stat
import uuid
import zipfile
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
import psutil
from fastapi import FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, model_validator

from runtime_adapters import (
    RuntimeCapabilities,
    RuntimeEvent,
    RuntimeStreamError,
    UNAVAILABLE_RUNTIME_CAPABILITIES,
    create_runtime_adapter,
)
from llama_runtime import LlamaCppRuntimeManager, LlamaRuntimeError
from native_inference_runtime import NativeInferenceRuntimeManager, NativeInferenceRuntimeError
from gpu_devices import detect_system_gpu_devices
from mcp_directory import MCPDirectoryError, discover_mcp_server_directory

from mcp_services import (
    CredentialStoreError,
    MCPConfigConflictError,
    MCPConfigError,
    MCPConfigRepository,
    MCPConfigService,
)

from mcp_discovery import (
    _redact_text,
    _secret_values,
    MCPDiscoveryDisabledError,
    MCPDiscoveryError,
    MCPDiscoveryNotFoundError,
    MCPDiscoveryService,
)
from mcp_http import MCPHTTPProbe, MCPHTTPProbeError
from mcp_processes import MCPProcessSupervisor
from mcp_stdio import (
    MCPStdioProbe,
    MCPStdioProbeError,
    MCPStdioServerDisabledError,
    MCPStdioServerNotFoundError,
    MCPStdioTransportError,
)
from mcp_connections import MCPConnectionRegistry, MCPConnectionRegistryError
from mcp_policy import MCPToolPolicy, MCPToolPolicyError
from mcp_orchestration import (
    MCPToolCatalog,
    MCPToolOrchestrationError,
    MCPToolOrchestrator,
)
from workspace_paths import migrate_legacy_workspace_data, resolve_workspace_data_directory
from memory_store import MemoryStore, MemoryStoreError, migrate_legacy_memory_profiles
from workspace_mcp_integration import (
    WorkspaceMCPIntegrationError,
    save_workspace_controls,
    workspace_controls,
    migrate_legacy_workspace_settings,
)

APP_NAME = "Local AI Workspace API"
DESKTOP_SHUTDOWN_TOKEN = os.getenv("WORKSPACE_DESKTOP_SHUTDOWN_TOKEN", "")
DEFAULT_DATA_DIR = resolve_workspace_data_directory()
llama_runtime_manager = LlamaCppRuntimeManager(DEFAULT_DATA_DIR)
native_inference_runtime_manager = NativeInferenceRuntimeManager(DEFAULT_DATA_DIR, llama_runtime_manager)
LEGACY_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
MCP_CONFIG_PATH = Path(
    os.getenv("WORKSPACE_MCP_CONFIG_PATH") or str(DEFAULT_DATA_DIR / "mcp_servers.json")
).expanduser()
mcp_config_service = MCPConfigService(MCPConfigRepository(MCP_CONFIG_PATH))
mcp_process_supervisor = MCPProcessSupervisor(app_data_dir=DEFAULT_DATA_DIR)
memory_store = MemoryStore(DEFAULT_DATA_DIR / "memory")
mcp_stdio_probe = MCPStdioProbe(mcp_config_service, mcp_process_supervisor)
mcp_connection_registry = MCPConnectionRegistry(mcp_config_service, mcp_stdio_probe)
mcp_discovery_service = MCPDiscoveryService(
    mcp_config_service,
    mcp_stdio_probe,
    MCPHTTPProbe(mcp_config_service),
)
mcp_tool_orchestrator = MCPToolOrchestrator(
    mcp_config_service,
    mcp_connection_registry,
    mcp_discovery_service,
)
pending_mcp_approvals: dict[str, dict[str, Any]] = {}

DATABASE_PATH = Path(
    os.getenv("WORKSPACE_DB_PATH") or str(DEFAULT_DATA_DIR / "workspace.sqlite3")
).expanduser()
HTTP_TIMEOUT = httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0)


CHAT_ATTACHMENT_MAX_BYTES = 15 * 1024 * 1024
CHAT_ATTACHMENT_MAX_TEXT_CHARACTERS = 60_000
CHAT_ATTACHMENT_MAX_PDF_PAGES = 500
CHAT_ATTACHMENT_TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".jsonl",
    ".py", ".js", ".jsx", ".ts", ".tsx", ".html", ".htm", ".css",
    ".xml", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".log",
    ".sql", ".sh", ".bash", ".bat", ".cmd", ".ps1", ".c", ".h", ".hpp",
    ".cpp", ".rs", ".go", ".java", ".rb", ".php", ".swift", ".kt",
    ".ipynb",
}


def extract_chat_attachment_text(filename: str, payload: bytes) -> dict[str, Any]:
    """Extract bounded text from supported local chat document formats."""
    safe_name = str(filename or "attachment").replace(chr(92), "/").split("/")[-1].strip()
    if not safe_name or len(safe_name) > 180:
        raise HTTPException(status_code=422, detail="The attachment filename is invalid.")
    extension = Path(safe_name).suffix.casefold()
    if extension not in CHAT_ATTACHMENT_TEXT_EXTENSIONS | {".pdf", ".docx"}:
        raise HTTPException(
            status_code=415,
            detail="Unsupported file type. Upload a text document, PDF, Word DOCX, or source file.",
        )
    if not payload:
        raise HTTPException(status_code=422, detail="The selected file is empty.")
    if len(payload) > CHAT_ATTACHMENT_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Each attachment must be 15 MB or smaller.")

    try:
        if extension in CHAT_ATTACHMENT_TEXT_EXTENSIONS:
            extracted = payload.decode("utf-8-sig")
            if chr(0) in extracted:
                raise HTTPException(status_code=422, detail="The selected file is not a valid UTF-8 text document.")
        elif extension == ".docx":
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                try:
                    document_info = archive.getinfo("word/document.xml")
                except KeyError as error:
                    raise HTTPException(status_code=422, detail="The Word document does not contain readable document text.") from error
                if document_info.file_size > CHAT_ATTACHMENT_MAX_BYTES:
                    raise HTTPException(status_code=413, detail="The extracted Word document is too large.")
                document_xml = archive.read(document_info)
            root = ET.fromstring(document_xml)
            word_namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            paragraphs = []
            for paragraph in root.iter(word_namespace + "p"):
                paragraph_text = "".join(
                    node.text or "" for node in paragraph.iter(word_namespace + "t")
                )
                if paragraph_text.strip():
                    paragraphs.append(paragraph_text)
            extracted = chr(10).join(paragraphs)
        else:
            try:
                from pypdf import PdfReader
            except ImportError as error:
                raise HTTPException(
                    status_code=503,
                    detail="PDF extraction support is unavailable. Reinstall Workspace dependencies to enable it.",
                ) from error
            reader = PdfReader(io.BytesIO(payload), strict=False)
            if reader.is_encrypted:
                try:
                    decrypted = reader.decrypt("")
                except Exception:
                    decrypted = 0
                if not decrypted:
                    raise HTTPException(status_code=422, detail="Password-protected PDFs cannot be attached.")
            if len(reader.pages) > CHAT_ATTACHMENT_MAX_PDF_PAGES:
                raise HTTPException(status_code=413, detail="PDF attachments are limited to 500 pages.")
            extracted = (chr(10) * 2).join(page.extract_text() or "" for page in reader.pages)
    except HTTPException:
        raise
    except (UnicodeDecodeError, zipfile.BadZipFile, ET.ParseError) as error:
        raise HTTPException(status_code=422, detail="Workspace could not read this document. Check that the file is valid.") from error
    except Exception as error:
        raise HTTPException(status_code=422, detail="Workspace could not extract readable text from this document.") from error

    extracted = extracted.strip()
    if not extracted:
        detail = (
            "This PDF contains no selectable text. Scanned pages and images are not supported yet."
            if extension == ".pdf"
            else "No readable text was found in this document."
        )
        raise HTTPException(status_code=422, detail=detail)
    if len(extracted) > CHAT_ATTACHMENT_MAX_TEXT_CHARACTERS:
        raise HTTPException(
            status_code=413,
            detail="The extracted document exceeds the 60,000-character limit. Split it into smaller files.",
        )
    return {
        "name": safe_name,
        "extension": extension,
        "size_bytes": len(payload),
        "extracted_characters": len(extracted),
        "text": extracted,
    }


app = FastAPI(title=APP_NAME, version="0.3.0")


LOCAL_API_HOSTS = {"127.0.0.1", "localhost", "::1"}
LOCAL_API_PORT = 8000
LOCAL_FRONTEND_PORT = 5173
TAURI_APP_ORIGINS = {"tauri://localhost", "http://tauri.localhost"}
WORKSPACE_CORS_ORIGINS = sorted(
    TAURI_APP_ORIGINS
    | {
        "http://127.0.0.1:5173",
        "http://localhost:5173",
    }
)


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
        if origin in TAURI_APP_ORIGINS:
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


app.add_middleware(
    CORSMiddleware,
    allow_origins=WORKSPACE_CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)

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
    migrate_legacy_workspace_data(
        LEGACY_DATA_DIR,
        DEFAULT_DATA_DIR,
        migrate_database=not bool(os.getenv("WORKSPACE_DB_PATH")),
        migrate_mcp_config=not bool(os.getenv("WORKSPACE_MCP_CONFIG_PATH")),
    )
    initialize_database()


@app.on_event("shutdown")
def on_shutdown() -> None:
    try:
        llama_runtime_manager.shutdown()
    finally:
        try:
            native_inference_runtime_manager.shutdown()
        finally:
            try:
                mcp_connection_registry.disconnect_all()
            finally:
                # Also reap any child not retained by the connection registry after an error.
                mcp_process_supervisor.stop_all()


def make_event(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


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
    """Return the selected provider, shared model inventory, and declared capabilities."""
    selected_provider = native_inference_runtime_manager.selected_provider
    llama_status = llama_runtime_manager.status()
    native_status = native_inference_runtime_manager.status()

    if selected_provider == "native_inference":
        runtime = native_status
        models = llama_runtime_manager.list_models()
        for model in models:
            loaded = bool(runtime.get("ready") and model.get("id") == runtime.get("active_model"))
            model["is_loaded"] = loaded
            model["max_context_length"] = int(runtime.get("max_context_length") or 32768)
            model["loaded_instances"] = (
                [{"id": model["id"], "config": dict(runtime.get("load_config") or {})}]
                if loaded else []
            )
        declared = runtime.get("capabilities") if isinstance(runtime.get("capabilities"), dict) else {}
        capabilities = RuntimeCapabilities(
            model_inventory=True,
            chat_stream=bool(runtime.get("ready")),
            model_load=bool(runtime.get("installed")),
            model_unload=bool(runtime.get("installed")),
            normalizes_reasoning_events=True,
            normalizes_tool_events=True,
            chat_tool_calling=bool(declared.get("tool_calling", False)),
            chat_options=frozenset(declared.get("chat_options", [])),
            model_load_options=frozenset(declared.get("model_load_options", [])),
            tasks=frozenset(declared.get("tasks", ["chat"])),
            input_modalities=frozenset(declared.get("input_modalities", ["text"])),
            output_modalities=frozenset(declared.get("output_modalities", ["text"])),
        )
        api_mode = runtime.get("api_mode") if runtime.get("ready") else "unavailable"
        if not runtime.get("installed"):
            message = "Choose a custom inference engine package file in Settings > Advanced."
        elif not models:
            message = "Add a supported model to the Workspace model library."
        elif not runtime.get("ready"):
            message = "Choose a model and select Load to start the custom inference engine."
        else:
            message = None
        if runtime.get("ready") and runtime.get("base_url") and api_mode != "unavailable":
            try:
                adapter = create_runtime_adapter(api_mode, runtime["base_url"], timeout=HTTP_TIMEOUT)
                discover = getattr(adapter, "discover_capabilities", None)
                if callable(discover):
                    capabilities = await discover()
            except (httpx.HTTPError, ValueError, RuntimeError):
                message = "The selected inference engine stopped responding. Check its runtime log and reload the model."
                runtime = {**runtime, "ready": False, "running": False}
                api_mode = "unavailable"
                for model in models:
                    model["is_loaded"] = False
                    model["loaded_instances"] = []
    else:
        runtime = llama_status
        models = llama_runtime_manager.list_models()
        capabilities = RuntimeCapabilities(
            model_inventory=True,
            chat_stream=True,
            model_load=bool(runtime.get("installed")),
            model_unload=bool(runtime.get("installed")),
            normalizes_reasoning_events=True,
            chat_tool_calling=True,
            chat_options=frozenset({
                "temperature", "top_p", "top_k", "min_p", "repeat_penalty",
                "max_output_tokens", "thinking_mode", "system_prompt",
            }),
            model_load_options=frozenset({
                "context_length", "threads", "reasoning_budget",
                "concurrent_predictions", "batch_size", "ubatch_size",
            }),
            tasks=frozenset({"chat"}),
            input_modalities=frozenset({"text"}),
            output_modalities=frozenset({"text"}),
        )
        api_mode = "openai_compatible" if runtime.get("ready") else "unavailable"
        if not runtime.get("installed"):
            message = "The AI engine needs setup."
        elif not models:
            message = "Add a model to get started."
        elif not runtime.get("ready"):
            message = "Choose a model and load it to start chatting."
        else:
            message = None

    return {
        "connected": bool(runtime.get("ready")),
        "api_mode": api_mode,
        "runtime_provider": selected_provider,
        "runtime_providers": {
            "llama_cpp": {
                "provider": "llama.cpp",
                "installed": bool(llama_status.get("installed")),
                "running": bool(llama_status.get("running")),
            },
            "native_inference": {
                "provider": native_status.get("provider", "Custom inference engine"),
                "installed": bool(native_status.get("installed")),
                "running": bool(native_status.get("running")),
                "ready": bool(native_status.get("ready")),
                "version": native_status.get("runtime_version"),
                "name": native_status.get("engine_name"),
                "engine_id": native_status.get("engine_id"),
                "backend": native_status.get("backend", "cpu"),
                "gpu_supported": bool(native_status.get("gpu_supported", False)),
            },
        },
        "supports_model_management": bool(runtime.get("installed")),
        "runtime_capabilities": capabilities.as_dict(),
        "base_url": runtime.get("base_url"),
        "models": models,
        "integrations": [],
        "system_memory": system_memory_snapshot(),
        "runtime": runtime,
        "message": runtime.get("message") or message,
    }


def create_snapshot_runtime_adapter(snapshot: dict[str, Any]):
    """Build the adapter declared by the selected engine package."""
    adapter = create_runtime_adapter(
        snapshot["api_mode"],
        snapshot["base_url"],
        timeout=HTTP_TIMEOUT,
    )
    raw = snapshot.get("runtime_capabilities")
    if isinstance(raw, dict):
        capabilities = RuntimeCapabilities(
            model_inventory=bool(raw.get("model_inventory", False)),
            chat_stream=bool(raw.get("chat_stream", False)),
            model_load=bool(raw.get("model_load", False)),
            model_unload=bool(raw.get("model_unload", False)),
            response_continuation=bool(raw.get("response_continuation", False)),
            native_integrations=bool(raw.get("native_integrations", False)),
            normalizes_reasoning_events=bool(raw.get("normalizes_reasoning_events", False)),
            normalizes_tool_events=bool(raw.get("normalizes_tool_events", False)),
            chat_tool_calling=bool(raw.get("chat_tool_calling", False)),
            chat_options=frozenset(raw.get("chat_options", [])),
            model_load_options=frozenset(raw.get("model_load_options", [])),
            tasks=frozenset(raw.get("tasks", ["chat"])),
            input_modalities=frozenset(raw.get("input_modalities", ["text"])),
            output_modalities=frozenset(raw.get("output_modalities", ["text"])),
        )
        try:
            adapter.capabilities = capabilities
        except (AttributeError, TypeError):
            # Some external host/test adapters are immutable or protocol-only;
            # their own declarations (or the compatibility fallback) remain authoritative.
            pass
    return adapter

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


def normalize_finished_usage(value: Any) -> dict[str, Any]:
    """Normalize token-count names used by final runtime response aggregates."""
    if not isinstance(value, dict):
        return {}
    normalized = dict(value)
    aliases = {
        "prompt_tokens": ("input_tokens",),
        "completion_tokens": ("total_output_tokens",),
        "reasoning_output_tokens": ("reasoning_tokens",),
    }
    for target, candidates in aliases.items():
        if normalized.get(target) is None:
            for candidate in candidates:
                if normalized.get(candidate) is not None:
                    normalized[target] = normalized[candidate]
                    break
    details = normalized.get("completion_tokens_details") or normalized.get("output_tokens_details")
    if isinstance(details, dict) and normalized.get("reasoning_output_tokens") is None:
        normalized["reasoning_output_tokens"] = details.get("reasoning_tokens")
    return normalized


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str

    @model_validator(mode="after")
    def require_nonempty_nonassistant_content(self):
        # Empty assistant placeholders can occur when a user stops a response.
        # They are filtered before inference; user/system messages must contain text.
        if self.role != "assistant" and not self.content.strip():
            raise ValueError("Message content must not be empty.")
        return self


class ChatRequest(BaseModel):
    model: str = Field(min_length=1)
    messages: list[ChatMessage] = Field(min_length=1)
    conversation_id: str | None = None
    temperature: float = Field(default=0.7, ge=0, le=2.0)
    top_p: float = Field(default=0.95, ge=0, le=1.0)
    top_k: int = Field(default=40, ge=0, le=1000)
    min_p: float = Field(default=0.05, ge=0, le=1.0)
    repeat_penalty: float = Field(default=1.0, ge=0.5, le=2.0)
    max_output_tokens: int = Field(default=2048, ge=1, le=32768)
    thinking_mode: Literal["auto", "on", "off"] = "off"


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
    reasoning: Literal["auto", "off", "low", "medium", "high", "on"] = "auto"
    context_length: int | None = Field(default=None, ge=256, le=1048576)


class ModelLoadRequest(BaseModel):
    model: str = Field(min_length=1)
    context_length: int | None = Field(default=None, ge=256, le=1048576)
    reasoning_budget: int = Field(default=-1, ge=-1, le=32768)
    concurrent_predictions: int = Field(default=1, ge=1, le=16)
    batch_size: int = Field(default=512, ge=32, le=8192)
    ubatch_size: int = Field(default=128, ge=32, le=8192)


class ModelRevealRequest(BaseModel):
    model: str = Field(min_length=1)


class ModelRenameRequest(BaseModel):
    model: str = Field(min_length=1, max_length=4096)
    name: str = Field(default="", max_length=120)


class MCPToolApprovalRequest(BaseModel):
    approval: Literal["off", "allow", "ask"]


class ModelDownloadRequest(BaseModel):
    url: str = Field(min_length=1, max_length=4096)


class ModelDirectoryRequest(BaseModel):
    path: str = Field(min_length=1, max_length=4096)


class NativeRuntimeInstallRequest(BaseModel):
    path: str = Field(min_length=1, max_length=4096)


class RuntimeProviderRequest(BaseModel):
    provider: Literal["llama_cpp", "native_inference"]


class MCPApprovalModeRequest(BaseModel):
    approval_mode: Literal["per_tool", "allow_all", "ask_each_call"]


class MCPToolApprovalResolution(BaseModel):
    approval_id: str = Field(min_length=1, max_length=64)
    approved: bool


class MCPDirectoryImportRequest(BaseModel):
    path: str = Field(min_length=1, max_length=4096)


class ModelUnloadRequest(BaseModel):
    instance_id: str = Field(min_length=1)


def unsupported_lab_settings(
    request: LabRunRequest,
    runtime_capabilities: dict[str, Any],
) -> list[str]:
    """Identify non-default Model Lab options absent from the adapter contract."""
    supported_options = set(runtime_capabilities.get("chat_options", []))
    return [
        name
        for name, is_requested in (
            ("top_k", request.top_k is not None),
            ("min_p", request.min_p is not None),
            ("repeat_penalty", request.repeat_penalty != 1.0),
            ("reasoning", request.reasoning != "auto"),
            ("context_length", request.context_length is not None),
        )
        if is_requested and name not in supported_options
    ]


class LabFeedbackRequest(BaseModel):
    rating: int | None = Field(default=None, ge=1, le=5)
    notes: str = Field(default="", max_length=4000)


class MCPToolPermissionRequest(BaseModel):
    enabled: bool


class MCPToolCallRequest(BaseModel):
    arguments: dict[str, Any] = Field(default_factory=dict)


@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "application": APP_NAME}


@app.post("/api/desktop/shutdown")
async def desktop_shutdown(
    request: Request,
    x_workspace_desktop_token: str | None = Header(default=None),
) -> dict[str, str]:
    """Gracefully stop the packaged backend after an authenticated local host request."""
    expected_token = DESKTOP_SHUTDOWN_TOKEN
    if not expected_token:
        raise HTTPException(status_code=404, detail="Desktop shutdown is not enabled.")
    if (
        not x_workspace_desktop_token
        or not x_workspace_desktop_token.isascii()
        or not hmac.compare_digest(x_workspace_desktop_token, expected_token)
    ):
        raise HTTPException(status_code=403, detail="The desktop shutdown token is invalid.")

    server = getattr(request.app.state, "uvicorn_server", None)
    if server is None:
        raise HTTPException(status_code=503, detail="The desktop backend host is not available.")
    server.should_exit = True
    return {"status": "shutting_down"}


@app.get("/api/runtime/lifecycle")
async def runtime_lifecycle() -> dict:
    if native_inference_runtime_manager.selected_provider == "native_inference":
        return native_inference_runtime_manager.status()
    return llama_runtime_manager.status()


@app.post("/api/runtime/install")
async def install_runtime() -> dict:
    try:
        return await asyncio.to_thread(llama_runtime_manager.install_runtime)
    except LlamaRuntimeError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error


@app.post("/api/runtime/native/install")
async def install_native_runtime(request: NativeRuntimeInstallRequest) -> dict:
    try:
        status = await asyncio.to_thread(
            native_inference_runtime_manager.install_package, request.path
        )
        return {"success": True, "runtime": status}
    except NativeInferenceRuntimeError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except Exception as error:
        # Keep unexpected importer failures inside FastAPI's normal JSON/CORS
        # response path. An unhandled exception is converted by the outer
        # server-error middleware, which can omit CORS headers and appear to
        # the Tauri WebView as the unhelpful browser error "Failed to fetch".
        traceback.print_exc()
        detail = f"Unexpected {type(error).__name__} while installing the custom inference package: {error}"
        raise HTTPException(status_code=500, detail=detail) from error


@app.post("/api/runtime/provider")
async def select_runtime_provider(request: RuntimeProviderRequest) -> dict:
    if llama_runtime_manager.status().get("running") or native_inference_runtime_manager.status().get("running"):
        raise HTTPException(status_code=409, detail="Unload the active model before changing inference runtimes.")
    try:
        result = native_inference_runtime_manager.select_provider(request.provider)
        return {"success": True, **result}
    except NativeInferenceRuntimeError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.post("/api/runtime/start")
async def start_runtime() -> dict:
    if native_inference_runtime_manager.selected_provider == "native_inference":
        status = native_inference_runtime_manager.status()
        if not status.get("installed"):
            raise HTTPException(status_code=409, detail="Choose a custom inference package file before loading a model.")
        raise HTTPException(status_code=409, detail="Choose a model in Settings and select Load to start the custom inference engine.")
    status = llama_runtime_manager.status()
    if not status.get("installed"):
        raise HTTPException(status_code=409, detail="Set up the AI engine in Settings before loading a model.")
    raise HTTPException(status_code=409, detail="Choose a model in Settings and select Load to start chatting.")


@app.post("/api/runtime/stop")
async def stop_runtime() -> dict:
    try:
        if native_inference_runtime_manager.selected_provider == "native_inference":
            return await asyncio.to_thread(native_inference_runtime_manager.stop)
        return await asyncio.to_thread(llama_runtime_manager.stop)
    except (LlamaRuntimeError, NativeInferenceRuntimeError) as error:
        raise HTTPException(status_code=500, detail=str(error)) from error


@app.get("/api/status")
async def status() -> dict:
    return await get_runtime_snapshot()


@app.get("/api/models")
async def list_models() -> dict:
    return await get_runtime_snapshot()


@app.post("/api/models/directory")
async def set_models_directory(request: ModelDirectoryRequest) -> dict:
    if llama_runtime_manager.status().get("running") or native_inference_runtime_manager.status().get("running"):
        raise HTTPException(status_code=409, detail="Unload the active model before changing the model folder.")
    try:
        result = await asyncio.to_thread(llama_runtime_manager.set_models_directory, request.path)
        return {"success": True, **result}
    except LlamaRuntimeError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/models/reveal")
async def reveal_model(request: ModelRevealRequest) -> dict:
    try:
        result = await asyncio.to_thread(
            llama_runtime_manager.reveal_model_in_file_manager, request.model
        )
        return {"success": True, **result}
    except LlamaRuntimeError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.get("/api/models/hidden")
async def list_hidden_models() -> dict:
    try:
        models = await asyncio.to_thread(llama_runtime_manager.list_hidden_models)
        return {"models": models}
    except LlamaRuntimeError as error:
        raise HTTPException(status_code=500, detail=str(error)) from error


@app.post("/api/models/{model_id:path}/hide")
async def hide_model(model_id: str) -> dict:
    active_runtime = (
        native_inference_runtime_manager.status()
        if native_inference_runtime_manager.selected_provider == "native_inference"
        else llama_runtime_manager.status()
    )
    if active_runtime.get("running") and active_runtime.get("active_model") == model_id:
        raise HTTPException(status_code=409, detail="Unload this model before removing it from Workspace.")
    try:
        await asyncio.to_thread(llama_runtime_manager.hide_model, model_id)
        return {"success": True, "model_id": model_id, "file_kept": True}
    except LlamaRuntimeError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.post("/api/models/{model_id:path}/restore")
async def restore_model(model_id: str) -> dict:
    try:
        await asyncio.to_thread(llama_runtime_manager.restore_model, model_id)
        return {"success": True, "model_id": model_id}
    except LlamaRuntimeError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.post("/api/models/rename")
async def rename_model(request: ModelRenameRequest) -> dict:
    try:
        result = await asyncio.to_thread(llama_runtime_manager.rename_model, request.model, request.name)
        return {"success": True, "model": result}
    except LlamaRuntimeError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/models/import")
async def import_model(file: UploadFile = File(...)) -> dict:
    filename = file.filename or ""
    try:
        result = await asyncio.to_thread(llama_runtime_manager.import_model, file.file, filename)
        return {"success": True, "model": result}
    except LlamaRuntimeError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    finally:
        await file.close()


@app.post("/api/chat/attachments/extract")
async def extract_chat_attachment(file: UploadFile = File(...)) -> dict:
    try:
        filename = file.filename or "attachment"
        payload = await file.read(CHAT_ATTACHMENT_MAX_BYTES + 1)
        if len(payload) > CHAT_ATTACHMENT_MAX_BYTES:
            raise HTTPException(status_code=413, detail="Each attachment must be 15 MB or smaller.")
        attachment = await asyncio.to_thread(extract_chat_attachment_text, filename, payload)
        return {"success": True, "attachment": attachment}
    finally:
        await file.close()


@app.post("/api/models/download")
async def download_model(request: ModelDownloadRequest) -> dict:
    try:
        result = await asyncio.to_thread(llama_runtime_manager.download_model, request.url)
        return {"success": True, "model": result}
    except LlamaRuntimeError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.delete("/api/models/{model_id:path}")
async def delete_model(model_id: str) -> dict:
    active_runtime = (
        native_inference_runtime_manager.status()
        if native_inference_runtime_manager.selected_provider == "native_inference"
        else llama_runtime_manager.status()
    )
    if active_runtime.get("running") and active_runtime.get("active_model") == model_id:
        raise HTTPException(status_code=409, detail="Unload this model before permanently deleting its file.")
    try:
        await asyncio.to_thread(llama_runtime_manager.delete_model_file, model_id)
        return {"success": True, "model_id": model_id}
    except LlamaRuntimeError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.get("/api/hardware/gpus")
async def hardware_gpus() -> dict:
    return await asyncio.to_thread(detect_system_gpu_devices)


@app.post("/api/models/load/cancel")
async def cancel_model_load() -> dict:
    if native_inference_runtime_manager.selected_provider == "native_inference":
        raise HTTPException(
            status_code=409,
            detail="The selected inference provider does not expose a Workspace-managed model-load cancellation control.",
        )
    return {"success": True, **llama_runtime_manager.cancel_startup()}


@app.post("/api/models/validate")
async def validate_model(request: ModelLoadRequest) -> dict:
    """Preflight a model selection before the UI unloads its currently active model."""
    selected_provider = native_inference_runtime_manager.selected_provider
    runtime = (
        native_inference_runtime_manager.status()
        if selected_provider == "native_inference"
        else llama_runtime_manager.status()
    )
    if not runtime.get("installed"):
        detail = (
            "Choose a custom inference engine package file in Settings > Advanced before loading a model."
            if selected_provider == "native_inference"
            else "Install llama.cpp before loading a model."
        )
        raise HTTPException(status_code=409, detail=detail)

    try:
        if selected_provider == "native_inference":
            result = await asyncio.to_thread(
                native_inference_runtime_manager.validate_model,
                request.model,
                context_length=request.context_length or 4096,
            )
        else:
            context_length = request.context_length or 8192
            if not 256 <= context_length <= 1_048_576:
                raise LlamaRuntimeError("Context length must be between 256 and 1,048,576 tokens.")
            if request.ubatch_size > request.batch_size:
                raise LlamaRuntimeError("Micro-batch size must be between 32 and the batch size.")
            if llama_runtime_manager.binary_path is None:
                raise LlamaRuntimeError("The llama.cpp runtime is not installed. Set it up before loading a model.")
            await asyncio.to_thread(llama_runtime_manager.resolve_model, request.model)
            result = {
                "model_id": request.model,
                "compatible": True,
                "engine_id": "llama.cpp",
                "engine_name": "llama.cpp",
                "model_profile": None,
            }
    except (LlamaRuntimeError, NativeInferenceRuntimeError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {"success": True, "validation": result}


@app.get("/api/runtime/load-progress")
def runtime_load_progress() -> dict:
    """Read custom-engine download/startup progress without taking its model lock."""
    if native_inference_runtime_manager.selected_provider == "native_inference":
        return native_inference_runtime_manager.load_progress()
    return {"active": False, "stage": "idle", "message": "No custom engine load is in progress."}


@app.post("/api/models/load")
async def load_model(request: ModelLoadRequest) -> dict:
    selected_provider = native_inference_runtime_manager.selected_provider
    runtime = (
        native_inference_runtime_manager.status()
        if selected_provider == "native_inference"
        else llama_runtime_manager.status()
    )
    if not runtime.get("installed"):
        detail = (
            "Choose a custom inference engine package file in Settings > Advanced before loading a model."
            if selected_provider == "native_inference"
            else "Install llama.cpp before loading a model."
        )
        raise HTTPException(status_code=409, detail=detail)

    memory_before = psutil.virtual_memory()
    try:
        if selected_provider == "native_inference":
            result = await asyncio.to_thread(
                native_inference_runtime_manager.start_model,
                request.model,
                context_length=request.context_length or 4096,
                reasoning_budget=request.reasoning_budget,
                concurrent_predictions=request.concurrent_predictions,
                batch_size=request.batch_size,
                ubatch_size=request.ubatch_size,
            )
        else:
            result = await asyncio.to_thread(
                llama_runtime_manager.start_model,
                request.model,
                context_length=request.context_length or 8_192,
                reasoning_budget=request.reasoning_budget,
                concurrent_predictions=request.concurrent_predictions,
                batch_size=request.batch_size,
                ubatch_size=request.ubatch_size,
            )
    except (LlamaRuntimeError, NativeInferenceRuntimeError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error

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
    selected_provider = native_inference_runtime_manager.selected_provider
    runtime = (
        native_inference_runtime_manager.status()
        if selected_provider == "native_inference"
        else llama_runtime_manager.status()
    )
    active_model = runtime.get("active_model")
    if not runtime.get("running") or request.instance_id != active_model:
        raise HTTPException(status_code=409, detail="The requested model is not currently loaded by Workspace.")
    try:
        stop_manager = (
            native_inference_runtime_manager
            if selected_provider == "native_inference"
            else llama_runtime_manager
        )
        result = await asyncio.to_thread(stop_manager.stop)
        return {"success": True, "result": result}
    except (LlamaRuntimeError, NativeInferenceRuntimeError) as error:
        raise HTTPException(status_code=500, detail=str(error)) from error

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
        raise HTTPException(status_code=503, detail="No model is loaded. Open Settings and load a model before chatting.")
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
    runtime_adapter = create_snapshot_runtime_adapter(snapshot)

    async def event_stream():
        started_at = perf_counter()
        resource_tracking = start_resource_tracking()
        prompt_started_at = None
        prompt_ended_at = None
        prompt_processing_estimated = False
        first_output_at = None
        model_load_time = None
        response_text = ""
        reasoning_text = ""
        stats = {}
        error_message = None
        loaded_instances = model_info.get("loaded_instances") or []
        loaded_config = loaded_instances[0].get("config", {}) if loaded_instances else {}
        model_reasoning = model_info.get("reasoning") or {}
        runtime_capabilities = snapshot.get("runtime_capabilities", {})
        unsupported_settings = unsupported_lab_settings(request, runtime_capabilities)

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
            supported_options = set(runtime_capabilities.get("chat_options", []))
            body = {
                "model": request.model,
                "messages": (
                    ([{"role": "system", "content": request.system_prompt}] if request.system_prompt.strip() else [])
                    + [{"role": "user", "content": request.prompt}]
                ),
                "stream": True,
                "stream_options": {"include_usage": True},
            }
            if "temperature" in supported_options:
                body["temperature"] = request.temperature
            if "top_p" in supported_options:
                body["top_p"] = request.top_p
            if "max_output_tokens" in supported_options:
                body["max_tokens"] = min(
                    request.max_output_tokens,
                    int(runtime_capabilities.get("max_output_tokens_limit", request.max_output_tokens)),
                )
            if "repeat_penalty" in supported_options:
                body["repeat_penalty"] = request.repeat_penalty
            if request.top_k is not None and "top_k" in supported_options:
                body["top_k"] = request.top_k
            if request.min_p is not None and "min_p" in supported_options:
                body["min_p"] = request.min_p

            try:
                async for event in runtime_adapter.stream_chat(body):
                    if isinstance(event, RuntimeStreamError):
                        error_message = event.message
                        yield make_event({"type": "error", "message": error_message})
                        continue
                    if not isinstance(event, RuntimeEvent):
                        continue
                    sample_resource_tracking(resource_tracking)
                    data = event.data

                    if event.kind == "progress":
                        if data.get("stage") == "model_load" and data.get("progress") == 1:
                            duration = data.get("duration_seconds")
                            model_load_time = duration if isinstance(duration, (int, float)) else None
                        elif data.get("stage") == "prompt_processing":
                            if data.get("estimated"):
                                prompt_processing_estimated = True
                            if data.get("progress") == 0:
                                prompt_started_at = perf_counter()
                            elif data.get("progress") == 1:
                                prompt_ended_at = perf_counter()
                        yield make_event({"type": "progress", **data})
                    elif event.kind == "tool_approval_required":
                        yield make_event({"type": "tool_approval_required", **data})
                    elif event.kind == "reasoning_delta":
                        fragment = data.get("content", "")
                        if isinstance(fragment, str) and fragment:
                            if first_output_at is None:
                                first_output_at = perf_counter()
                            reasoning_text += fragment
                            yield make_event({"type": "reasoning", "content": fragment})
                    elif event.kind == "text_delta":
                        fragment = data.get("content", "")
                        if isinstance(fragment, str) and fragment:
                            if first_output_at is None:
                                first_output_at = perf_counter()
                            response_text += fragment
                            yield make_event({"type": "delta", "content": fragment})
                    elif event.kind == "usage":
                        usage = data
                        stats = {
                            "input_tokens": data.get("prompt_tokens"),
                            "total_output_tokens": data.get("completion_tokens"),
                            "reasoning_output_tokens": data.get("reasoning_output_tokens"),
                            "tokens_per_second": (
                                data.get("timings", {}).get("predicted_per_second")
                                if isinstance(data.get("timings"), dict) else None
                            ),
                            "time_to_first_token_seconds": None,
                            "timing_precision": data.get("timing_precision"),
                        }
                    elif event.kind == "finished":
                        aggregate_message = data.get("message")
                        if isinstance(aggregate_message, str):
                            response_text, missing = merge_stream_aggregate(
                                response_text, aggregate_message
                            )
                            if missing:
                                if first_output_at is None:
                                    first_output_at = perf_counter()
                                yield make_event({"type": "delta", "content": missing})
                        aggregate_reasoning = data.get("reasoning")
                        if isinstance(aggregate_reasoning, str):
                            reasoning_text, missing = merge_stream_aggregate(
                                reasoning_text, aggregate_reasoning
                            )
                            if missing:
                                if first_output_at is None:
                                    first_output_at = perf_counter()
                                yield make_event({"type": "reasoning", "content": missing})
                        final_usage = normalize_finished_usage(data.get("usage"))
                        for source_key, target_key in (
                            ("prompt_tokens", "input_tokens"),
                            ("completion_tokens", "total_output_tokens"),
                            ("reasoning_output_tokens", "reasoning_output_tokens"),
                        ):
                            value = final_usage.get(source_key)
                            if value is not None and stats.get(target_key) is None:
                                stats[target_key] = value
                    elif event.kind == "error":
                        error_message = data.get("message") or "The model reported an error."
                        yield make_event({"type": "error", "message": error_message})
            except httpx.HTTPError as error:
                error_message = "Runtime request failed: " + str(error)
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
                tokens_per_second = (
                    round(total_output_tokens / elapsed_after_first_output, 2)
                    if isinstance(total_output_tokens, (int, float))
                    and elapsed_after_first_output is not None and elapsed_after_first_output > 0
                    else None
                )
            ttft_seconds = stats.get("time_to_first_token_seconds")
            if not isinstance(ttft_seconds, (int, float)) and first_output_at is not None:
                ttft_seconds = first_output_at - started_at
            prompt_processing_estimated = (
                prompt_processing_estimated
                or stats.get("timing_precision") == "first_token_estimate"
            )
            if prompt_processing_ms is None and snapshot["api_mode"] in {"openai_compatible", "workspace_runtime_v1"} and first_output_at is not None:
                # TTFT is a client-side estimate for generic servers, not exact prefill time.
                prompt_processing_ms = round((first_output_at - started_at) * 1000, 1)
                prompt_processing_estimated = True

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
                "prompt_processing_estimated": prompt_processing_estimated,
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
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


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


MAX_MCP_TOOL_CALLS_PER_TURN = 8
MAX_MCP_TOOL_ROUNDS = 4
MAX_MCP_TOOL_DISCOVERY_CALLS = 3
MCP_DISCOVERY_FUNCTION_NAME = "mcp_discover"
MCP_DISCOVERY_TOOL_DEFINITION = {
    "type": "function",
    "function": {
        "name": MCP_DISCOVERY_FUNCTION_NAME,
        "description": "Find approved tools relevant to a task.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Task or capability needed.",
                    "minLength": 1,
                    "maxLength": 300,
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum matches (1-5).",
                    "minimum": 1,
                    "maximum": 5,
                    "default": 5,
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
}
MCP_TOOL_SSE_HEARTBEAT_SECONDS = 5.0

_NON_TOOL_CHAT_MESSAGES = frozenset({
    "hello", "hi", "hey", "hello there", "hi there", "hey there",
    "good morning", "good afternoon", "good evening",
    "how are you", "how are you doing", "how's it going", "what's up",
    "thanks", "thank you", "thanks a lot", "thank you very much",
    "ok", "okay", "got it", "understood", "sounds good", "great", "perfect",
})


def is_non_tool_chat_message(value: str) -> bool:
    """Skip MCP discovery for unambiguous greetings, thanks, and acknowledgements."""
    normalized = "".join(
        character if character.isalnum() or character.isspace() or character == "'"
        else " "
        for character in value.casefold()
    )
    normalized = " ".join(normalized.split())
    return normalized in _NON_TOOL_CHAT_MESSAGES


async def stream_with_heartbeats(source: Any, *, interval_seconds: float | None = None):
    """Keep every phase of an SSE chat alive, including model prefill and MCP work."""
    interval = interval_seconds or MCP_TOOL_SSE_HEARTBEAT_SECONDS
    if interval <= 0:
        raise ValueError("SSE heartbeat interval must be positive.")
    iterator = source.__aiter__()
    pending: asyncio.Task | None = None
    try:
        pending = asyncio.create_task(anext(iterator))
        while True:
            completed, _ = await asyncio.wait({pending}, timeout=interval)
            if not completed:
                yield RuntimeEvent("heartbeat", {"stage": "chat_stream"})
                continue
            try:
                event = pending.result()
            except StopAsyncIteration:
                return
            yield event
            pending = asyncio.create_task(anext(iterator))
    finally:
        if pending is not None:
            if not pending.done():
                pending.cancel()
            try:
                await pending
            except BaseException:
                pass
        close = getattr(iterator, "aclose", None)
        if close is not None:
            try:
                await close()
            except BaseException:
                pass


async def stream_chat_events_with_mcp_tools(
    runtime_adapter: Any,
    body: dict[str, Any],
    fallback_payload: dict[str, Any] | None,
    catalog: MCPToolCatalog,
    orchestrator: MCPToolOrchestrator,
    *,
    request_trace: list[dict[str, Any]] | None = None,
):
    """Expose relevant approved MCP tools on demand and route bounded tool rounds."""
    messages = [dict(message) for message in body.get("messages", [])]
    latest_user_text = next(
        (
            message.get("content", "")
            for message in reversed(messages)
            if message.get("role") == "user" and isinstance(message.get("content"), str)
        ),
        "",
    )

    def begin_request(
        request_number: int,
        request_messages: list[dict[str, Any]],
        tool_definitions: Any,
    ) -> dict[str, Any]:
        definitions = tool_definitions if isinstance(tool_definitions, list) else []
        full_mcp_schema_count = sum(
            1
            for definition in definitions
            if isinstance(definition, dict)
            and isinstance(definition.get("function"), dict)
            and isinstance(definition["function"].get("name"), str)
            and definition["function"]["name"] != MCP_DISCOVERY_FUNCTION_NAME
        )
        record = {
            "request": request_number,
            "messages_sent": len(request_messages),
            "mcp_tools_offered": full_mcp_schema_count,
            "input_tokens": None,
            "output_tokens": None,
            "reasoning_tokens": None,
        }
        if request_trace is not None:
            request_trace.append(record)
        return record

    def record_request_usage(record: dict[str, Any], raw_usage: Any) -> None:
        normalized = normalize_finished_usage(raw_usage)
        for source_key, target_key in (
            ("prompt_tokens", "input_tokens"),
            ("completion_tokens", "output_tokens"),
            ("reasoning_output_tokens", "reasoning_tokens"),
        ):
            value = normalized.get(source_key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                record[target_key] = value

    # A greeting or acknowledgement has no useful MCP action. Avoid adding even
    # the compact discovery schema to these ordinary chat requests.
    adapter_capability = getattr(
        getattr(runtime_adapter, "capabilities", None),
        "chat_tool_calling",
        None,
    )
    if adapter_capability is None:
        adapter_capability = getattr(runtime_adapter, "api_mode", None) == "openai_compatible"
    if (
        not adapter_capability
        or not catalog.definitions
        or is_non_tool_chat_message(latest_user_text)
    ):
        request_record = begin_request(1, messages, body.get("tools"))
        async for event in runtime_adapter.stream_chat(
            body,
            fallback_payload=fallback_payload,
        ):
            if isinstance(event, RuntimeEvent):
                if event.kind == "usage":
                    record_request_usage(request_record, event.data)
                elif event.kind == "finished":
                    record_request_usage(request_record, event.data.get("usage"))
            yield event
        return

    # Make an inexpensive first pass against the latest user request. Only matching
    # approved tools receive full schemas; the discovery function stays available
    # for requests whose intent is indirect or was not matched by this pass.
    initial_matches = orchestrator.find_relevant_tools(catalog, latest_user_text, limit=3)
    active_definitions = list(initial_matches)
    active_targets = {
        definition["function"]["name"]: catalog.targets[definition["function"]["name"]]
        for definition in initial_matches
        if definition.get("function", {}).get("name") in catalog.targets
    }
    active_catalog = MCPToolCatalog(definitions=active_definitions, targets=active_targets)
    active_tool_names = set(active_targets)
    discovery_calls = 0
    executed_calls = 0
    consecutive_failed_tool_rounds = 0
    force_final_answer = False

    tool_guidance = (
        "Use listed tools; discover when needed. Only call listed tools. "
        "Inspect results; never invent them."
    )
    system_index = next(
        (index for index, message in enumerate(messages) if message.get("role") == "system"),
        None,
    )
    if system_index is None:
        messages.insert(0, {"role": "system", "content": tool_guidance})
    else:
        existing = messages[system_index].get("content", "")
        messages[system_index]["content"] = tool_guidance + (
            "\n\n" + existing if isinstance(existing, str) and existing else ""
        )

    def model_tool_inventory() -> list[dict[str, Any]]:
        return [
            MCP_DISCOVERY_TOOL_DEFINITION,
            *[
                definition for definition in active_catalog.definitions
                if definition.get("function", {}).get("name") in active_tool_names
            ],
        ]

    for tool_round in range(MAX_MCP_TOOL_ROUNDS + 1):
        request_body = dict(body)
        request_body["messages"] = messages
        allow_tools = tool_round < MAX_MCP_TOOL_ROUNDS and not force_final_answer
        if allow_tools:
            request_body["tools"] = model_tool_inventory()
            request_body["tool_choice"] = "auto"
        else:
            request_body.pop("tools", None)
            request_body.pop("tool_choice", None)
            request_body["messages"] = [
                *messages,
                {
                    "role": "system",
                    "content": (
                        "Tool execution is closed for this turn. Do not call tools or emit raw tool-call syntax. "
                        "Answer using the results already present in the conversation. If they are insufficient, "
                        "state exactly what remains unknown instead of retrying a tool."
                    ),
                },
            ]

        request_record = begin_request(
            tool_round + 1,
            request_body.get("messages", []),
            request_body.get("tools"),
        )
        requested_calls: list[dict[str, Any]] = []
        round_text = ""
        finished_event: RuntimeEvent | None = None
        async for event in runtime_adapter.stream_chat(request_body):
            if isinstance(event, RuntimeStreamError):
                yield event
                return
            if not isinstance(event, RuntimeEvent):
                continue
            if event.kind == "tool_call_requested":
                requested_calls.append(event.data)
                continue
            if event.kind == "finished":
                record_request_usage(request_record, event.data.get("usage"))
                finished_event = event
                continue
            if event.kind == "usage":
                record_request_usage(request_record, event.data)
            if event.kind == "tool_call_rejected":
                data = event.data
                yield RuntimeEvent("tool_failed", {
                    "call_id": str(data.get("id") or ""),
                    "tool": str(data.get("name") or "Unknown MCP tool"),
                    "reason": str(data.get("reason") or "The model returned an invalid tool call."),
                    "provider_info": {"source": "workspace_mcp"},
                })
                continue
            if event.kind == "text_delta":
                fragment = event.data.get("content", "")
                if isinstance(fragment, str):
                    round_text += fragment
            yield event

        if not requested_calls:
            if finished_event is not None:
                yield finished_event
            return

        if not allow_tools:
            for index, call in enumerate(requested_calls):
                call_id = call.get("id")
                if not isinstance(call_id, str) or not call_id:
                    call_id = f"mcp-call-{tool_round}-{index}"
                name = call.get("name")
                yield RuntimeEvent("tool_failed", {
                    "call_id": call_id,
                    "tool": name if isinstance(name, str) else "Unknown MCP tool",
                    "reason": "Tool execution is closed for this turn; no further calls were executed.",
                    "provider_info": {"source": "workspace_mcp"},
                })
            if finished_event is not None:
                yield finished_event
            return

        if tool_round >= MAX_MCP_TOOL_ROUNDS:
            for index, call in enumerate(requested_calls):
                call_id = call.get("id")
                if not isinstance(call_id, str) or not call_id:
                    call_id = f"mcp-call-{tool_round}-{index}"
                name = call.get("name")
                yield RuntimeEvent("tool_started", {
                    "call_id": call_id,
                    "tool": name if isinstance(name, str) else "Unknown MCP tool",
                    "arguments": call.get("arguments", {}),
                    "provider_info": {"source": "workspace_mcp"},
                })
                yield RuntimeEvent("tool_failed", {
                    "call_id": call_id,
                    "tool": name if isinstance(name, str) else "Unknown MCP tool",
                    "reason": "The maximum MCP tool-call rounds were reached; this additional call was not executed.",
                    "provider_info": {"source": "workspace_mcp"},
                })
            if finished_event is not None:
                yield finished_event
            return

        assistant_tool_calls: list[dict[str, Any]] = []
        tool_messages: list[dict[str, Any]] = []
        successful_tool_names_this_round: set[str] = set()
        round_tool_successes = 0
        round_tool_failures = 0
        for index, call in enumerate(requested_calls):
            call_id = call.get("id")
            if not isinstance(call_id, str) or not call_id:
                call_id = f"mcp-call-{tool_round}-{index}"
            function_name = call.get("name")
            if not isinstance(function_name, str) or not function_name:
                function_name = "unknown_mcp_tool"
            arguments = call.get("arguments")
            if not isinstance(arguments, dict):
                arguments = {}

            try:
                encoded_arguments = json.dumps(
                    arguments,
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                )
            except (TypeError, ValueError):
                encoded_arguments = "{}"
            assistant_tool_calls.append({
                "id": call_id,
                "type": "function",
                "function": {"name": function_name, "arguments": encoded_arguments},
            })

            # Discovery is handled inside Workspace. It returns compact tool
            # summaries; complete schemas are attached only to the next model call.
            if function_name == MCP_DISCOVERY_FUNCTION_NAME:
                discovery_calls += 1
                query = arguments.get("query")
                if not isinstance(query, str) or not query.strip():
                    tool_content = json.dumps({
                        "error": "Provide a short description of the capability or task you need."
                    })
                elif discovery_calls > MAX_MCP_TOOL_DISCOVERY_CALLS:
                    tool_content = json.dumps({
                        "error": "The discovery-call limit was reached. Use the tools already listed."
                    })
                else:
                    try:
                        requested_limit = arguments.get("limit", 5)
                        if isinstance(requested_limit, bool):
                            requested_limit = 5
                        requested_limit = max(1, min(5, int(requested_limit)))
                    except (TypeError, ValueError, OverflowError):
                        requested_limit = 5
                    matches = orchestrator.find_relevant_tools(
                        catalog, query.strip(), limit=requested_limit
                    )
                    for definition in matches:
                        function = definition.get("function", {})
                        alias = function.get("name")
                        target = catalog.targets.get(alias)
                        if not isinstance(alias, str) or target is None:
                            continue
                        if alias not in active_tool_names:
                            active_definitions.append(definition)
                            active_targets[alias] = target
                            active_tool_names.add(alias)
                    active_catalog = MCPToolCatalog(
                        definitions=list(active_definitions),
                        targets=dict(active_targets),
                    )
                    # The next model request receives the complete matching schemas.
                    # Repeating their names, descriptions, and parameter list here
                    # would add context without supplying any additional capability.
                    tool_content = (
                        "Matching tool schemas are now available."
                        if matches else
                        "No matching approved tools were found."
                    )
                tool_messages.append({
                    "role": "tool", "tool_call_id": call_id, "content": tool_content,
                })
                continue

            target = active_catalog.targets.get(function_name)
            display_name = target.display_name if target is not None else function_name
            call_data = {
                "call_id": call_id,
                "tool": display_name,
                "arguments": arguments,
                "provider_info": {"source": "workspace_mcp"},
            }
            yield RuntimeEvent("tool_started", call_data)

            try:
                if executed_calls >= MAX_MCP_TOOL_CALLS_PER_TURN:
                    raise MCPToolOrchestrationError(
                        f"The chat reached its {MAX_MCP_TOOL_CALLS_PER_TURN}-call MCP execution limit."
                    )
                if target is None:
                    raise MCPToolOrchestrationError(
                        "This tool was not discovered for the current request; discover it before calling."
                    )
                executed_calls += 1
                try:
                    config = orchestrator.config_service.repository.load()
                    configured_servers = config.get("servers", []) if isinstance(config, dict) else []
                    selected_server = next(
                        (
                            item for item in configured_servers
                            if isinstance(item, dict) and item.get("id") == target.server_id
                        ),
                        None,
                    )
                    tool_approval = (
                        MCPToolPolicy.get_tool_approval(selected_server, target.tool_name)
                        if selected_server is not None and target is not None else "off"
                    )
                except Exception:
                    selected_server = None
                    tool_approval = "off"

                approved_for_call = False
                if tool_approval == "ask":
                    approval_id = uuid.uuid4().hex
                    approval_future = asyncio.get_running_loop().create_future()
                    pending_mcp_approvals[approval_id] = {
                        "future": approval_future,
                        "server_id": target.server_id,
                        "call_id": call_id,
                    }
                    yield RuntimeEvent("tool_approval_required", {
                        "approval_id": approval_id,
                        "call_id": call_id,
                        "tool": display_name,
                        "server": selected_server.get("name", "MCP server") if selected_server else "MCP server",
                        "arguments": arguments,
                    })
                    try:
                        approved_for_call = await asyncio.wait_for(approval_future, timeout=120.0)
                    except asyncio.TimeoutError:
                        approved_for_call = False
                    finally:
                        pending_mcp_approvals.pop(approval_id, None)
                    if not approved_for_call:
                        raise MCPToolOrchestrationError(
                            "The user denied this MCP call or approval timed out; the tool was not executed."
                        )

                cancel_event = threading.Event()
                tool_call_options = {"cancel_event": cancel_event}
                if approved_for_call:
                    tool_call_options["approved_for_call"] = True
                tool_task = asyncio.create_task(
                    asyncio.to_thread(
                        orchestrator.execute,
                        active_catalog,
                        function_name,
                        arguments,
                        **tool_call_options,
                    )
                )
                try:
                    result = await asyncio.shield(tool_task)
                except (asyncio.CancelledError, GeneratorExit):
                    cancel_event.set()
                    tool_task.add_done_callback(
                        lambda finished: None if finished.cancelled() else finished.exception()
                    )
                    raise
                tool_content = orchestrator.result_for_model(result)
                round_tool_successes += 1
                successful_tool_names_this_round.add(function_name)
                yield RuntimeEvent("tool_succeeded", {
                    **call_data,
                    "output": tool_content[:12_000],
                })
            except (
                MCPToolOrchestrationError,
                MCPToolPolicyError,
                MCPConnectionRegistryError,
                MCPStdioProbeError,
                CredentialStoreError,
            ) as error:
                round_tool_failures += 1
                reason = str(error)[:600]
                tool_content = json.dumps({"error": reason}, ensure_ascii=False)
                yield RuntimeEvent("tool_failed", {
                    **call_data,
                    "reason": reason,
                })
            except Exception as error:
                secrets: set[str] = set()
                if target is not None:
                    try:
                        credentials = orchestrator.config_service.get_credentials(target.server_id)
                        if isinstance(credentials, dict):
                            secrets = _secret_values(credentials)
                    except Exception:
                        pass
                diagnostic = _redact_text(
                    "".join(traceback.format_exception(error)),
                    secrets,
                )[-8_000:]
                print(
                    f"[MCP tool failure] call_id={call_id!r} tool={display_name!r} "
                    f"exception={type(error).__name__}: {diagnostic}",
                    flush=True,
                )
                round_tool_failures += 1
                reason = "The MCP tool execution failed; its result was discarded."
                tool_content = json.dumps({"error": reason})
                yield RuntimeEvent("tool_failed", {
                    **call_data,
                    "reason": reason,
                })

            tool_messages.append({
                "role": "tool",
                "tool_call_id": call_id,
                "content": tool_content,
            })

        if not assistant_tool_calls:
            return
        messages.append({
            "role": "assistant",
            "content": round_text or None,
            "tool_calls": assistant_tool_calls,
        })
        messages.extend(tool_messages)

        # A full tool schema is offered for the call that needs it, then retired.
        # The model can explicitly rediscover it for a later operation instead
        # of paying the schema cost again on every follow-up request.
        if successful_tool_names_this_round:
            active_tool_names.difference_update(successful_tool_names_this_round)
            active_catalog = MCPToolCatalog(
                definitions=[
                    definition for definition in active_catalog.definitions
                    if definition.get("function", {}).get("name") in active_tool_names
                ],
                targets={
                    name: target for name, target in active_catalog.targets.items()
                    if name in active_tool_names
                },
            )

        if round_tool_failures and not round_tool_successes:
            consecutive_failed_tool_rounds += 1
        else:
            consecutive_failed_tool_rounds = 0
        if consecutive_failed_tool_rounds >= 2:
            force_final_answer = True




def build_chat_request_body(
    request: ChatRequest,
    chat_messages: list[dict],
    runtime_capabilities: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Translate Workspace settings using only options supported by the selected provider."""
    supported = (
        set(runtime_capabilities.get("chat_options", []))
        if isinstance(runtime_capabilities, dict) else None
    )
    allows = lambda name: supported is None or name in supported
    body: dict[str, Any] = {
        "model": request.model,
        "messages": chat_messages,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if allows("temperature"):
        body["temperature"] = request.temperature
    if allows("top_p"):
        body["top_p"] = request.top_p
    if allows("max_output_tokens"):
        max_output_tokens = request.max_output_tokens
        maximum = runtime_capabilities.get("max_output_tokens_limit") if isinstance(runtime_capabilities, dict) else None
        if isinstance(maximum, int) and not isinstance(maximum, bool) and maximum > 0:
            max_output_tokens = min(max_output_tokens, maximum)
        body["max_tokens"] = max_output_tokens
    if allows("repeat_penalty"):
        body["repeat_penalty"] = request.repeat_penalty
    if request.top_k > 0 and allows("top_k"):
        body["top_k"] = request.top_k
    if request.min_p > 0 and allows("min_p"):
        body["min_p"] = request.min_p
    if request.thinking_mode == "off" and allows("thinking_mode"):
        body["reasoning_effort"] = "none"
        body["chat_template_kwargs"] = {"enable_thinking": False}
    elif request.thinking_mode == "on" and allows("thinking_mode"):
        body["chat_template_kwargs"] = {"enable_thinking": True}
    return body


@app.post("/api/chat/tool-approval")
async def resolve_mcp_tool_approval(request: MCPToolApprovalResolution) -> dict:
    pending = pending_mcp_approvals.get(request.approval_id)
    if pending is None:
        raise HTTPException(status_code=404, detail="This MCP approval request has expired.")
    future = pending.get("future")
    if not isinstance(future, asyncio.Future) or future.done():
        raise HTTPException(status_code=409, detail="This MCP approval request is no longer active.")
    future.set_result(request.approved)
    return {"success": True}


@app.post("/api/chat/stream")
async def chat_stream(request: ChatRequest) -> StreamingResponse:
    snapshot = await get_runtime_snapshot()
    if not snapshot["connected"]:
        raise HTTPException(status_code=503, detail="No model is loaded. Open Settings and load a model before chatting.")

    mcp_tool_catalog = MCPToolCatalog(definitions=[], targets={})
    mcp_catalog_error: str | None = None
    declared_tool_calling = snapshot.get("runtime_capabilities", {}).get("chat_tool_calling")
    if declared_tool_calling is None:
        declared_tool_calling = snapshot.get("api_mode") == "openai_compatible"
    if (
        declared_tool_calling
        and mcp_connection_registry.config_service is mcp_config_service
        and mcp_discovery_service.config_service is mcp_config_service
    ):
        try:
            mcp_tool_catalog = await asyncio.to_thread(
                mcp_tool_orchestrator.build_catalog
            )
        except MCPToolOrchestrationError as error:
            # Keep chat available, but preserve the reason no MCP functions were offered.
            mcp_catalog_error = str(error)[:600]
            mcp_tool_catalog = MCPToolCatalog(definitions=[], targets={})

    effective_api_mode = snapshot["api_mode"]

    runtime_adapter = create_snapshot_runtime_adapter(snapshot)

    async def event_stream():
        request_started = perf_counter()
        resource_tracking = start_resource_tracking()
        first_generated_at = None
        first_visible_generated_at = None
        prompt_started_at = None
        prompt_ended_at = None
        prompt_processing_estimated = False
        usage: dict[str, Any] = {}
        request_trace: list[dict[str, Any]] = []
        latest_prompt_tokens: int | float | None = None
        latest_completion_tokens: int | float | None = None
        response_text = ""
        reasoning_text = ""
        tool_calls: list[dict[str, Any]] = []
        error_message = None
        chat_messages = [
            message.model_dump()
            for message in request.messages
            if message.role != "assistant" or message.content.strip()
        ]
        body = build_chat_request_body(
            request, chat_messages, snapshot.get("runtime_capabilities")
        )

        try:
            event_source = stream_chat_events_with_mcp_tools(
                runtime_adapter,
                body,
                None,
                mcp_tool_catalog,
                mcp_tool_orchestrator,
                request_trace=request_trace,
            )
            async for event in stream_with_heartbeats(event_source):
                sample_resource_tracking(resource_tracking)
                if isinstance(event, RuntimeStreamError):
                    error_message = event.message
                    yield make_event({"type": "error", "message": error_message})
                    continue
                if not isinstance(event, RuntimeEvent):
                    continue
                data = event.data

                if event.kind == "heartbeat":
                    # Use a data frame rather than a comment-only keepalive so
                    # embedded webviews and intermediaries see active traffic.
                    yield make_event({"type": "heartbeat", "stage": data.get("stage", "chat_stream")})
                elif event.kind == "progress":
                    if data.get("stage") == "prompt_processing":
                        if data.get("estimated"):
                            prompt_processing_estimated = True
                        if data.get("progress") == 0:
                            prompt_started_at = perf_counter()
                        elif data.get("progress") == 1:
                            prompt_ended_at = perf_counter()
                elif event.kind == "tool_approval_required":
                    yield make_event({"type": "tool_approval_required", **data})
                elif event.kind == "reasoning_delta":
                    fragment = data.get("content", "")
                    if isinstance(fragment, str) and fragment:
                        if first_generated_at is None:
                            first_generated_at = perf_counter()
                        reasoning_text += fragment
                        yield make_event({"type": "reasoning", "content": fragment})
                elif event.kind == "text_delta":
                    fragment = data.get("content", "")
                    if isinstance(fragment, str) and fragment:
                        now = perf_counter()
                        if first_generated_at is None:
                            first_generated_at = now
                        if first_visible_generated_at is None:
                            first_visible_generated_at = now
                        response_text += fragment
                        yield make_event({"type": "delta", "content": fragment})
                elif event.kind == "usage":
                    for key, value in data.items():
                        if (
                            key in {"prompt_tokens", "completion_tokens", "total_tokens"}
                            and isinstance(value, (int, float))
                            and not isinstance(value, bool)
                        ):
                            usage[key] = usage.get(key, 0) + value
                            if key == "prompt_tokens":
                                latest_prompt_tokens = value
                            elif key == "completion_tokens":
                                latest_completion_tokens = value
                        else:
                            usage[key] = value
                elif event.kind in {
                    "tool_started",
                    "tool_arguments",
                    "tool_succeeded",
                    "tool_failed",
                }:
                    if first_generated_at is None:
                        first_generated_at = perf_counter()
                    tool_name = data.get("tool") or "Unknown tool"
                    provider_info = data.get("provider_info")
                    if not isinstance(provider_info, dict):
                        provider_info = {}
                    call_id_value = data.get("call_id")
                    explicit_call_id = (
                        call_id_value
                        if isinstance(call_id_value, str) and call_id_value
                        else None
                    )
                    if event.kind == "tool_started":
                        call = None
                    elif explicit_call_id is not None:
                        call = next(
                            (
                                item for item in reversed(tool_calls)
                                if item["call_id"] == explicit_call_id and item["status"] == "running"
                            ),
                            None,
                        )
                    else:
                        # Match a call without an explicit ID by its active tool name.
                        call = next(
                            (
                                item for item in reversed(tool_calls)
                                if item["tool"] == tool_name and item["status"] == "running"
                            ),
                            None,
                        )
                    if call is None:
                        call_id = explicit_call_id or str(len(tool_calls))
                        call = {
                            "call_id": call_id,
                            "tool": tool_name,
                            "provider_info": provider_info,
                            "status": "running",
                        }
                        tool_calls.append(call)
                    else:
                        call_id = call["call_id"]
                    if event.kind == "tool_arguments":
                        call["arguments"] = data.get("arguments")
                    elif event.kind == "tool_succeeded":
                        call["arguments"] = data.get("arguments", call.get("arguments"))
                        call["output"] = str(data.get("output", ""))[:12_000]
                        call["status"] = "complete"
                    elif event.kind == "tool_failed":
                        call["reason"] = data.get("reason") or "The tool call failed."
                        metadata = data.get("metadata")
                        call["metadata"] = metadata if isinstance(metadata, dict) else {}
                        call["status"] = "failed"
                    yield make_event({"type": "tool_call", "call": call})
                elif event.kind == "error":
                    error_message = data.get("message") or "The model reported an error."
                    yield make_event({"type": "error", "message": error_message})
                elif event.kind == "finished":
                    aggregate_message = data.get("message")
                    if isinstance(aggregate_message, str) and aggregate_message:
                        if not response_text:
                            response_text = aggregate_message
                            now = perf_counter()
                            if first_generated_at is None:
                                first_generated_at = now
                            if first_visible_generated_at is None:
                                first_visible_generated_at = now
                            yield make_event({"type": "delta", "content": aggregate_message})
                        elif aggregate_message.startswith(response_text):
                            missing = aggregate_message[len(response_text):]
                            response_text = aggregate_message
                            if missing:
                                now = perf_counter()
                                if first_generated_at is None:
                                    first_generated_at = now
                                if first_visible_generated_at is None:
                                    first_visible_generated_at = now
                                yield make_event({"type": "delta", "content": missing})
                        elif aggregate_message != response_text:
                            # Trust the complete response over a conflicting
                            # partial stream. Never save or display bad fragments
                            # as the final assistant answer.
                            response_text = aggregate_message
                            now = perf_counter()
                            if first_generated_at is None:
                                first_generated_at = now
                            if first_visible_generated_at is None:
                                first_visible_generated_at = now
                            yield make_event({"type": "replace", "content": aggregate_message})
                    aggregate_reasoning = data.get("reasoning")
                    if isinstance(aggregate_reasoning, str):
                        reasoning_text, missing = merge_stream_aggregate(
                            reasoning_text, aggregate_reasoning
                        )
                        if missing:
                            if first_generated_at is None:
                                first_generated_at = perf_counter()
                            yield make_event({"type": "reasoning", "content": missing})
                    final_usage = normalize_finished_usage(data.get("usage"))
                    for key, value in final_usage.items():
                        if key not in usage and value is not None:
                            usage[key] = value
        except httpx.HTTPError as error:
            error_message = "Runtime request failed: " + str(error)
            yield make_event({"type": "error", "message": error_message})
        except Exception as error:
            error_message = (
                f"Unexpected chat stream failure ({type(error).__name__}): "
                f"{str(error)[:600]}"
            )
            print(error_message, flush=True)
            traceback.print_exc()
            yield make_event({"type": "error", "message": error_message})

        if not response_text.strip() and not error_message:
            error_message = "The model completed inference but returned no visible answer text."
            yield make_event({"type": "error", "message": error_message})

        resource_metrics = finish_resource_tracking(resource_tracking)
        finished = perf_counter()
        elapsed = finished - request_started
        completion_tokens = usage.get("completion_tokens") if usage else None
        prompt_tokens = usage.get("prompt_tokens") if usage else None
        trace_inputs = [item.get("input_tokens") for item in request_trace]
        trace_outputs = [item.get("output_tokens") for item in request_trace]
        if request_trace and all(
            isinstance(value, (int, float)) and not isinstance(value, bool)
            for value in trace_inputs
        ):
            prompt_tokens = sum(trace_inputs)
        if request_trace and all(
            isinstance(value, (int, float)) and not isinstance(value, bool)
            for value in trace_outputs
        ):
            completion_tokens = sum(trace_outputs)
        timing_details = usage.get("timings") or {}
        if not isinstance(timing_details, dict):
            timing_details = {}
        context_prompt_tokens = latest_prompt_tokens
        context_completion_tokens = latest_completion_tokens
        if request_trace:
            latest_request = request_trace[-1]
            if isinstance(latest_request.get("input_tokens"), (int, float)):
                context_prompt_tokens = latest_request["input_tokens"]
            if isinstance(latest_request.get("output_tokens"), (int, float)):
                context_completion_tokens = latest_request["output_tokens"]
        if context_prompt_tokens is None:
            context_prompt_tokens = timing_details.get("prompt_n")
        if context_completion_tokens is None:
            context_completion_tokens = timing_details.get("predicted_n")
        context_tokens = None
        if (
            isinstance(context_prompt_tokens, (int, float))
            and not isinstance(context_prompt_tokens, bool)
        ):
            context_tokens = round(
                context_prompt_tokens
                + (
                    context_completion_tokens
                    if isinstance(context_completion_tokens, (int, float))
                    and not isinstance(context_completion_tokens, bool)
                    else 0
                )
            )
        token_details = usage.get("completion_tokens_details") or usage.get("output_tokens_details") or {}
        if not isinstance(token_details, dict):
            token_details = {}
        if prompt_tokens is None and isinstance(timing_details.get("prompt_n"), (int, float)):
            prompt_tokens = timing_details["prompt_n"]
        if completion_tokens is None and isinstance(timing_details.get("predicted_n"), (int, float)):
            completion_tokens = timing_details["predicted_n"]
        reasoning_tokens = (
            usage.get("reasoning_output_tokens")
            if usage.get("reasoning_output_tokens") is not None
            else usage.get("reasoning_tokens", token_details.get("reasoning_tokens"))
        )
        trace_reasoning = [item.get("reasoning_tokens") for item in request_trace]
        if request_trace and all(
            isinstance(value, (int, float)) and not isinstance(value, bool)
            for value in trace_reasoning
        ):
            reasoning_tokens = sum(trace_reasoning)
        visible_output_tokens = (
            max(0, completion_tokens - reasoning_tokens)
            if isinstance(completion_tokens, (int, float))
            and isinstance(reasoning_tokens, (int, float))
            else None
        )
        reported_generation_rate = timing_details.get("predicted_per_second")
        tokens_per_second = (
            round(float(reported_generation_rate), 2)
            if isinstance(reported_generation_rate, (int, float)) and reported_generation_rate > 0
            else (
                round(completion_tokens / (finished - first_generated_at), 2)
                if isinstance(completion_tokens, (int, float)) and first_generated_at and finished > first_generated_at
                else None
            )
        )
        prompt_ms = (
            (prompt_ended_at - prompt_started_at) * 1000
            if prompt_ended_at is not None and prompt_started_at is not None
            else None
        )
        if prompt_ms is None and isinstance(timing_details.get("prompt_ms"), (int, float)):
            prompt_ms = float(timing_details["prompt_ms"])
        prompt_processing_estimated = (
            prompt_processing_estimated
            or usage.get("timing_precision") == "first_token_estimate"
        )
        if prompt_ms is None and effective_api_mode in {"openai_compatible", "workspace_runtime_v1"} and first_generated_at is not None:
            # This TTFT-derived estimate includes transport and queue time;
            # it is not a server-native prefill measurement.
            prompt_ms = (first_generated_at - request_started) * 1000
            prompt_processing_estimated = True
        time_to_first_ms = round((first_generated_at - request_started) * 1000, 1) if first_generated_at else None
        time_to_first_visible_ms = round((first_visible_generated_at - request_started) * 1000, 1) if first_visible_generated_at else None
        generation_ms = round((finished - first_generated_at) * 1000, 1) if first_generated_at else None
        if generation_ms is None and isinstance(timing_details.get("predicted_ms"), (int, float)):
            generation_ms = round(float(timing_details["predicted_ms"]), 1)

        reported_prompt_rate = timing_details.get("prompt_per_second")
        prompt_tokens_per_second = (
            round(float(reported_prompt_rate), 2)
            if isinstance(reported_prompt_rate, (int, float)) and reported_prompt_rate > 0
            else (
                round(prompt_tokens / (prompt_ms / 1000), 2)
                if isinstance(prompt_tokens, (int, float)) and prompt_ms is not None and prompt_ms > 0
                else None
            )
        )
        runtime_status = (
            native_inference_runtime_manager.status()
            if native_inference_runtime_manager.selected_provider == "native_inference"
            else llama_runtime_manager.status()
        )
        integrations_available = len({
            target.server_id for target in mcp_tool_catalog.targets.values()
        })
        metrics = {
            "input_tokens": prompt_tokens,
            "context_tokens": context_tokens,
            "completion_tokens": completion_tokens,
            "total_output_tokens": completion_tokens,
            "reasoning_output_tokens": reasoning_tokens,
            "visible_output_tokens": visible_output_tokens,
            "prompt_processing_ms": round(prompt_ms, 1) if prompt_ms is not None else None,
            "prompt_processing_estimated": prompt_processing_estimated,
            "timing_precision": usage.get("timing_precision"),
            "prompt_tokens_per_second": prompt_tokens_per_second,
            "time_to_first_token_ms": time_to_first_ms,
            "time_to_first_visible_token_ms": time_to_first_visible_ms,
            "generation_duration_ms": generation_ms,
            "tokens_per_second": round(float(tokens_per_second), 2) if isinstance(tokens_per_second, (int, float)) else None,
            "output_tokens_per_second": round(float(tokens_per_second), 2) if isinstance(tokens_per_second, (int, float)) else None,
            "model_load_time_ms": runtime_status.get("model_load_time_ms"),
            "total_duration_ms": round(elapsed * 1000, 1),
            "runtime_api": effective_api_mode,
            "integrations_available": integrations_available,
            "mcp_tools_available": len(mcp_tool_catalog.definitions),
            "mcp_catalog_error": mcp_catalog_error,
            "tool_calls": tool_calls,
            "model_requests": len(request_trace),
            "request_usage": request_trace,
            "usage_available": prompt_tokens is not None or completion_tokens is not None,
            **resource_metrics,
        }
        yield make_event({"type": "metrics", "metrics": metrics})
        yield make_event({"type": "done", "error": error_message})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

def _mcp_server_record(server_id: str) -> dict[str, Any]:
    config = mcp_config_service.repository.load()
    servers = config.get("servers") if isinstance(config, dict) else None
    server = next(
        (item for item in servers or [] if isinstance(item, dict) and item.get("id") == server_id),
        None,
    )
    if server is None:
        raise HTTPException(status_code=404, detail="MCP server not found.")
    enriched = dict(server)
    try:
        credentials = mcp_config_service.get_credentials(server_id)
        enriched["env"] = credentials.get("env", {})
    except (CredentialStoreError, KeyError):
        enriched["env"] = {}
    return enriched


@app.get("/api/mcp/servers")
def list_mcp_servers() -> dict:
    """List UI-safe MCP metadata plus controls for first-party AI Workspace MCP integrations."""
    try:
        raw_config = mcp_config_service.repository.load()
        raw_servers = raw_config.get("servers", [])
        by_id = {
            str(item.get("id")): item for item in raw_servers
            if isinstance(item, dict) and item.get("id")
        }
        visible_servers = mcp_config_service.list_servers()
        for visible in visible_servers:
            raw = dict(by_id.get(visible["id"], {}))
            if raw:
                role = raw.get("integration_role")
                visible["integration_role"] = role if role in {"memory", "workspace"} else None
                visible["memory_supported"] = role == "memory"
                if role == "workspace":
                    try:
                        visible["workspace_controls"] = workspace_controls(raw, DEFAULT_DATA_DIR)
                    except (OSError, ValueError, json.JSONDecodeError, WorkspaceMCPIntegrationError):
                        visible["workspace_controls"] = None
                else:
                    visible["workspace_controls"] = None
            else:
                visible["integration_role"] = None
                visible["memory_supported"] = False
                visible["workspace_controls"] = None
        return {"servers": visible_servers}
    except MCPConfigError as error:
        raise HTTPException(status_code=500, detail=str(error)) from error


def _was_mcp_connection_active(server_id: str) -> bool:
    if mcp_connection_registry.config_service is not mcp_config_service:
        return False
    return mcp_connection_registry.status(server_id).connected


def _refresh_mcp_connection_after_update(
    server_id: str,
    was_connected: bool,
    updated: dict[str, Any],
) -> dict[str, Any] | None:
    """Keep a previously active local stdio server active after config changes."""
    if mcp_connection_registry.config_service is not mcp_config_service:
        return None
    if was_connected and updated.get("enabled") is True and updated.get("transport") == "stdio":
        return mcp_connection_registry.connect(server_id).as_dict()
    return mcp_connection_registry.status(server_id).as_dict()


@app.post("/api/mcp/servers/{server_id}/approval-mode")
def set_mcp_approval_mode(server_id: str, payload: MCPApprovalModeRequest) -> dict:
    try:
        was_connected = _was_mcp_connection_active(server_id)
        updated = mcp_config_service.update_server(server_id, {"approval_mode": payload.approval_mode})
        connection = _refresh_mcp_connection_after_update(server_id, was_connected, updated)
        return {"server": updated, "connection": connection}
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except CredentialStoreError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except MCPStdioProbeError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    except MCPConnectionRegistryError as error:
        raise HTTPException(status_code=500, detail=str(error)) from error
    except MCPConfigError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.get("/api/mcp/servers/{server_id}/workspace-controls")
def get_mcp_workspace_controls(server_id: str) -> dict:
    server = _mcp_server_record(server_id)
    try:
        controls = workspace_controls(server, DEFAULT_DATA_DIR)
    except (OSError, ValueError, json.JSONDecodeError, WorkspaceMCPIntegrationError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    if controls is None:
        raise HTTPException(status_code=404, detail="This server is not an AI Workspace Workspace MCP integration.")
    return {"workspace_controls": controls}


@app.post("/api/mcp/servers/{server_id}/workspace-controls")
def update_mcp_workspace_controls(server_id: str, payload: dict) -> dict:
    server = _mcp_server_record(server_id)
    try:
        controls = save_workspace_controls(server, payload, DEFAULT_DATA_DIR)
    except (OSError, ValueError, json.JSONDecodeError, WorkspaceMCPIntegrationError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error

    # A live stdio session caches the advertised tool list. Reconnect after
    # changing Safe/Operator mode so the Workspace MCP can add/remove edit.
    connection_refreshed = False
    connection_refresh_error = None
    try:
        current = mcp_connection_registry.status(server_id)
        if current.connected:
            mcp_connection_registry.disconnect(server_id)
            mcp_connection_registry.connect(server_id)
            connection_refreshed = True
    except MCPConnectionRegistryError as error:
        connection_refresh_error = str(error)

    return {
        "workspace_controls": controls,
        "connection_refreshed": connection_refreshed,
        "connection_refresh_error": connection_refresh_error,
    }


def _require_memory_mcp(server_id: str) -> dict[str, Any]:
    server = _mcp_server_record(server_id)
    if server.get("integration_role") != "memory":
        raise HTTPException(status_code=404, detail="The selected server is not the AI Workspace Memory MCP.")
    return server


@app.get("/api/memory/state")
def get_memory_state(server_id: str) -> dict:
    _require_memory_mcp(server_id)
    try:
        return {"state": memory_store.initialize()}
    except MemoryStoreError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.get("/api/memory/memories")
def get_memories(server_id: str, fileName: str) -> dict:
    _require_memory_mcp(server_id)
    try:
        return memory_store.list_memories(fileName)
    except MemoryStoreError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/memory/active")
def set_active_memory(payload: dict) -> dict:
    _require_memory_mcp(str(payload.get("server_id", "")))
    try:
        return {"result": memory_store.set_active(payload.get("fileName"))}
    except MemoryStoreError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/memory/files")
def create_memory_file(payload: dict) -> dict:
    _require_memory_mcp(str(payload.get("server_id", "")))
    try:
        return {"result": memory_store.create_file(payload.get("label"))}
    except MemoryStoreError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.delete("/api/memory/files")
def delete_memory_file(payload: dict) -> dict:
    _require_memory_mcp(str(payload.get("server_id", "")))
    try:
        return {"result": memory_store.delete_file(payload.get("fileName"))}
    except MemoryStoreError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/memory/memories")
def save_memory(payload: dict) -> dict:
    _require_memory_mcp(str(payload.get("server_id", "")))
    try:
        fields = ("fileName", "id", "category", "scope", "title", "content", "source")
        return {"result": memory_store.save({key: payload.get(key) for key in fields})}
    except MemoryStoreError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/memory/memories/delete")
def delete_memory(payload: dict) -> dict:
    _require_memory_mcp(str(payload.get("server_id", "")))
    try:
        return {"result": memory_store.delete(payload.get("fileName"), payload.get("id"))}
    except MemoryStoreError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/memory/copy")
def copy_memories(payload: dict) -> dict:
    _require_memory_mcp(str(payload.get("server_id", "")))
    try:
        return {"result": memory_store.copy(
            payload.get("sourceFileName"), payload.get("targetFileName"), payload.get("ids")
        )}
    except MemoryStoreError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/mcp/servers")
def create_mcp_server(payload: dict) -> dict:
    """Save an MCP definition; this endpoint does not launch or probe it."""
    try:
        return {"server": mcp_config_service.create_server(payload)}
    except MCPConfigConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except CredentialStoreError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except MCPConfigError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.post("/api/mcp/servers/import-directory")
def import_mcp_server_directory(request: MCPDirectoryImportRequest) -> dict:
    try:
        definition = discover_mcp_server_directory(request.path)
        created = mcp_config_service.create_server(definition)
        migrated_workspace_settings = False
        memory_migration = {"migrated": False, "profiles": [], "reason": "not_applicable"}
        if definition.get("integration_role") == "memory":
            memory_migration = {"migrated": False, "profiles": [], "reason": "legacy_store_not_found"}
            try:
                configuration = mcp_config_service.repository.load()
                for legacy in configuration.get("servers", []):
                    if not isinstance(legacy, dict) or legacy.get("id") == created.get("id"):
                        continue
                    if legacy.get("integration_role") in {"memory", "workspace"}:
                        continue
                    legacy_server = dict(legacy)
                    try:
                        legacy_server["env"] = mcp_config_service.get_credentials(
                            str(legacy.get("id", ""))
                        ).get("env", {})
                    except (CredentialStoreError, KeyError):
                        legacy_server["env"] = {}
                    memory_migration = migrate_legacy_memory_profiles(legacy_server, memory_store)
                    if memory_migration.get("migrated"):
                        break
                    if memory_migration.get("reason") == "destination_already_contains_data":
                        break
            except (OSError, ValueError, json.JSONDecodeError, MCPConfigError) as error:
                memory_migration = {
                    "migrated": False, "profiles": [], "reason": "migration_error",
                    "error": str(error),
                }
        if definition.get("integration_role") == "workspace":
            try:
                configuration = mcp_config_service.repository.load()
                for legacy in configuration.get("servers", []):
                    if not isinstance(legacy, dict) or legacy.get("id") == created.get("id"):
                        continue
                    if legacy.get("integration_role") in {"memory", "workspace"}:
                        continue
                    legacy_server = dict(legacy)
                    try:
                        legacy_server["env"] = mcp_config_service.get_credentials(
                            str(legacy.get("id", ""))
                        ).get("env", {})
                    except (CredentialStoreError, KeyError):
                        legacy_server["env"] = {}
                    if migrate_legacy_workspace_settings(
                        legacy_server, created, DEFAULT_DATA_DIR
                    ):
                        migrated_workspace_settings = True
                        break
            except (OSError, ValueError, json.JSONDecodeError, MCPConfigError):
                # Import remains usable when a legacy settings file is unavailable;
                # the new server starts with its own safe defaults.
                migrated_workspace_settings = False
        return {
            "server": created,
            "workspace_settings_migrated": migrated_workspace_settings,
            "memory_profiles_migrated": bool(memory_migration.get("migrated")),
            "memory_profiles": memory_migration.get("profiles", []),
            "memory_migration_warning": memory_migration.get("error"),
        }
    except MCPDirectoryError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except MCPConfigConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except CredentialStoreError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except MCPConfigError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.patch("/api/mcp/servers/{server_id}")
def update_mcp_server(server_id: str, payload: dict) -> dict:
    """Update an MCP definition while retaining secret fields omitted from the patch."""
    try:
        was_connected = _was_mcp_connection_active(server_id)
        updated = mcp_config_service.update_server(server_id, payload)
        connection_payload = _refresh_mcp_connection_after_update(
            server_id, was_connected, updated
        )
        return {"server": updated, "connection": connection_payload}
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except MCPConfigConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except CredentialStoreError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except MCPStdioProbeError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    except MCPConnectionRegistryError as error:
        raise HTTPException(status_code=500, detail=str(error)) from error
    except MCPConfigError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.post("/api/mcp/servers/{server_id}/test")
def test_mcp_server(server_id: str) -> dict:
    """Run one-shot MCP discovery and return safe tool metadata; never invoke tools."""
    try:
        cached_discovery = None
        if mcp_connection_registry.config_service is mcp_discovery_service.config_service:
            cached_discovery = mcp_connection_registry.discovery_result(server_id)
        return mcp_discovery_service.test_server(
            server_id,
            cached_discovery=cached_discovery,
        )
    except (MCPDiscoveryNotFoundError, MCPStdioServerNotFoundError) as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except MCPDiscoveryDisabledError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except CredentialStoreError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except MCPConfigError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except (MCPStdioProbeError, MCPHTTPProbeError, MCPDiscoveryError) as error:
        raise HTTPException(status_code=502, detail=str(error)) from error


@app.post("/api/mcp/servers/{server_id}/tools/{tool_name}/permission")
def set_mcp_tool_permission(
    server_id: str,
    tool_name: str,
    payload: MCPToolPermissionRequest,
) -> dict:
    """Persist or revoke explicit user approval for one currently discovered tool."""
    try:
        cached_discovery = None
        if mcp_connection_registry.config_service is mcp_discovery_service.config_service:
            cached_discovery = mcp_connection_registry.discovery_result(server_id)
        discovery = mcp_discovery_service.test_server(
            server_id,
            cached_discovery=cached_discovery,
        )
        if not any(item.get("name") == tool_name for item in discovery.get("tools", [])):
            raise HTTPException(status_code=404, detail="The requested tool is not in the current MCP inventory.")

        config = mcp_config_service.repository.load()
        servers = config.get("servers") if isinstance(config, dict) else None
        current = next(
            (item for item in servers or [] if isinstance(item, dict) and item.get("id") == server_id),
            None,
        )
        if current is None:
            raise HTTPException(status_code=404, detail="MCP server not found.")
        allowed = list(current.get("allowed_tools", []))
        if payload.enabled and tool_name not in allowed:
            allowed.append(tool_name)
        elif not payload.enabled:
            allowed = [name for name in allowed if name != tool_name]

        was_connected = _was_mcp_connection_active(server_id)
        updated = mcp_config_service.update_server(server_id, {"allowed_tools": allowed})
        connection = _refresh_mcp_connection_after_update(server_id, was_connected, updated)
        return {
            "server": updated,
            "tool": tool_name,
            "approved": payload.enabled,
            "connection": connection,
        }
    except HTTPException:
        raise
    except (MCPDiscoveryNotFoundError, MCPStdioServerNotFoundError, KeyError) as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except MCPDiscoveryDisabledError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except CredentialStoreError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except (MCPConfigConflictError, MCPConfigError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except MCPConnectionRegistryError as error:
        raise HTTPException(status_code=500, detail=str(error)) from error
    except (MCPStdioProbeError, MCPHTTPProbeError, MCPDiscoveryError) as error:
        raise HTTPException(status_code=502, detail=str(error)) from error


@app.post("/api/mcp/servers/{server_id}/tools/{tool_name}/approval")
def set_mcp_tool_approval(
    server_id: str,
    tool_name: str,
    payload: MCPToolApprovalRequest,
) -> dict:
    """Set one discovered tool to Off, Ask each time, or Allow automatically."""
    try:
        cached_discovery = None
        if mcp_connection_registry.config_service is mcp_discovery_service.config_service:
            cached_discovery = mcp_connection_registry.discovery_result(server_id)
        discovery = mcp_discovery_service.test_server(server_id, cached_discovery=cached_discovery)
        if not any(item.get("name") == tool_name for item in discovery.get("tools", [])):
            raise HTTPException(status_code=404, detail="The requested tool is not in the current MCP inventory.")

        config = mcp_config_service.repository.load()
        servers = config.get("servers") if isinstance(config, dict) else None
        current = next(
            (item for item in servers or [] if isinstance(item, dict) and item.get("id") == server_id),
            None,
        )
        if current is None:
            raise HTTPException(status_code=404, detail="MCP server not found.")

        approvals = dict(current.get("tool_approvals", {}))
        approvals[tool_name] = payload.approval
        allowed = [name for name in current.get("allowed_tools", []) if name != tool_name]
        disabled = [name for name in current.get("disabled_tools", []) if name != tool_name]
        was_connected = _was_mcp_connection_active(server_id)
        updated = mcp_config_service.update_server(server_id, {
            "tool_approvals": approvals,
            "allowed_tools": allowed,
            "disabled_tools": disabled,
        })
        connection = _refresh_mcp_connection_after_update(server_id, was_connected, updated)
        return {"server": updated, "tool": tool_name, "approval": payload.approval, "connection": connection}
    except HTTPException:
        raise
    except (MCPDiscoveryNotFoundError, MCPStdioServerNotFoundError, KeyError) as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except MCPDiscoveryDisabledError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except CredentialStoreError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except (MCPConfigConflictError, MCPConfigError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except MCPConnectionRegistryError as error:
        raise HTTPException(status_code=500, detail=str(error)) from error
    except (MCPStdioProbeError, MCPHTTPProbeError, MCPDiscoveryError) as error:
        raise HTTPException(status_code=502, detail=str(error)) from error


@app.post("/api/mcp/servers/{server_id}/tools/{tool_name}/call")
def call_mcp_tool(
    server_id: str,
    tool_name: str,
    payload: MCPToolCallRequest,
) -> dict:
    """Invoke one explicitly approved stdio or request-scoped HTTP MCP tool."""
    try:
        config = mcp_config_service.repository.load()
        servers = config.get("servers") if isinstance(config, dict) else None
        server = next(
            (
                item for item in servers or []
                if isinstance(item, dict) and item.get("id") == server_id
            ),
            None,
        )
        if server is None:
            raise HTTPException(status_code=404, detail="MCP server not found.")
        if server.get("enabled") is not True:
            raise HTTPException(status_code=409, detail="This MCP server is disabled.")

        call_options = (
            {"approved_for_call": True}
            if server.get("approval_mode", "per_tool") == "ask_each_call"
            else {}
        )
        if server.get("transport") == "http":
            return mcp_discovery_service.call_tool(
                server_id, tool_name, payload.arguments, **call_options
            )

        return mcp_connection_registry.call_tool(
            server_id, tool_name, payload.arguments, **call_options
        )
    except HTTPException:
        raise
    except MCPToolPolicyError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except CredentialStoreError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except (MCPDiscoveryNotFoundError, MCPStdioServerNotFoundError) as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (MCPDiscoveryDisabledError, MCPConnectionRegistryError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (MCPDiscoveryError, MCPHTTPProbeError, MCPStdioProbeError) as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    except MCPConfigError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.delete("/api/mcp/servers/{server_id}")
def delete_mcp_server(server_id: str) -> dict:
    """Delete a stored MCP definition without stopping or deleting external software."""
    try:
        if mcp_connection_registry.config_service is mcp_config_service:
            mcp_connection_registry.disconnect(server_id)
        cleanup_pending = mcp_config_service.delete_server(server_id)
        return {"deleted": True, "credential_cleanup_pending": cleanup_pending}
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except MCPConfigError as error:
        raise HTTPException(status_code=500, detail=str(error)) from error

@app.get("/api/mcp/connections")
def list_mcp_connections() -> dict:
    """Return safe health metadata for configured MCP connections."""
    try:
        return {"connections": mcp_connection_registry.list_status()}
    except MCPConnectionRegistryError as error:
        raise HTTPException(status_code=500, detail=str(error)) from error


@app.post("/api/mcp/servers/{server_id}/connect")
def connect_mcp_server(server_id: str) -> dict:
    """Establish or reuse a persistent local stdio MCP session."""
    try:
        return {"connection": mcp_connection_registry.connect(server_id).as_dict()}
    except MCPStdioServerNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (MCPStdioServerDisabledError, MCPStdioTransportError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except CredentialStoreError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except MCPStdioProbeError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    except MCPConnectionRegistryError as error:
        raise HTTPException(status_code=500, detail=str(error)) from error


@app.delete("/api/mcp/connections/{server_id}")
def disconnect_mcp_server(server_id: str) -> dict:
    """Stop one persistent local stdio MCP session."""
    try:
        return {"connection": mcp_connection_registry.disconnect(server_id).as_dict()}
    except MCPConnectionRegistryError as error:
        raise HTTPException(status_code=500, detail=str(error)) from error
