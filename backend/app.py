import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Literal

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

APP_NAME = "Local AI Workspace API"
MODEL_SERVER_URL = os.getenv(
    "MODEL_SERVER_BASE_URL", "http://127.0.0.1:1234"
).rstrip("/")
MODEL_SERVER_API_KEY = os.getenv("MODEL_SERVER_API_KEY", "").strip()

DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DATABASE_PATH = Path(
    os.getenv("WORKSPACE_DB_PATH", str(DEFAULT_DATA_DIR / "workspace.sqlite3"))
)

app = FastAPI(title=APP_NAME, version="0.2.0")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def db_connection():
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DATABASE_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize_database() -> None:
    with db_connection() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                content TEXT NOT NULL,
                metrics_json TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (conversation_id)
                    REFERENCES conversations(id) ON DELETE CASCADE
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_conversation "
            "ON messages(conversation_id, created_at)"
        )


@app.on_event("startup")
def on_startup() -> None:
    initialize_database()


def model_server_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if MODEL_SERVER_API_KEY:
        headers["Authorization"] = f"Bearer {MODEL_SERVER_API_KEY}"
    return headers


def make_event(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1)


class ChatRequest(BaseModel):
    model: str = Field(min_length=1)
    messages: list[ChatMessage] = Field(min_length=1)


class ConversationCreate(BaseModel):
    title: str = "New conversation"


class StoredMessageCreate(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1)
    metrics: dict | None = None


@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "application": APP_NAME}


@app.get("/api/status")
async def status() -> dict:
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(
                f"{MODEL_SERVER_URL}/v1/models",
                headers=model_server_headers(),
            )
            response.raise_for_status()
            payload = response.json()

        models = [
            {"id": item["id"]}
            for item in payload.get("data", [])
            if isinstance(item, dict) and item.get("id")
        ]
        return {
            "connected": True,
            "base_url": MODEL_SERVER_URL,
            "models": models,
            "message": None if models else "The server is responding, but no models were reported.",
        }
    except (httpx.HTTPError, ValueError) as error:
        return {
            "connected": False,
            "base_url": MODEL_SERVER_URL,
            "models": [],
            "message": str(error) or "The model server returned an unreadable response.",
        }


@app.get("/api/conversations")
def list_conversations() -> dict:
    with db_connection() as connection:
        rows = connection.execute(
            """
            SELECT id, title, created_at, updated_at
            FROM conversations
            ORDER BY updated_at DESC
            """
        ).fetchall()
    return {"conversations": [dict(row) for row in rows]}


@app.post("/api/conversations", status_code=201)
def create_conversation(request: ConversationCreate) -> dict:
    conversation_id = uuid.uuid4().hex
    now = utc_now()
    title = request.title.strip()[:80] or "New conversation"

    with db_connection() as connection:
        connection.execute(
            """
            INSERT INTO conversations (id, title, created_at, updated_at)
            VALUES (?, ?, ?, ?)
            """,
            (conversation_id, title, now, now),
        )

    return {
        "id": conversation_id,
        "title": title,
        "created_at": now,
        "updated_at": now,
    }


@app.get("/api/conversations/{conversation_id}")
def get_conversation(conversation_id: str) -> dict:
    with db_connection() as connection:
        conversation = connection.execute(
            """
            SELECT id, title, created_at, updated_at
            FROM conversations WHERE id = ?
            """,
            (conversation_id,),
        ).fetchone()
        if conversation is None:
            raise HTTPException(status_code=404, detail="Conversation not found.")

        rows = connection.execute(
            """
            SELECT id, role, content, metrics_json, created_at
            FROM messages
            WHERE conversation_id = ?
            ORDER BY created_at, rowid
            """,
            (conversation_id,),
        ).fetchall()

    messages = []
    for row in rows:
        metrics = json.loads(row["metrics_json"]) if row["metrics_json"] else None
        messages.append({
            "id": row["id"],
            "role": row["role"],
            "content": row["content"],
            "metrics": metrics,
            "created_at": row["created_at"],
        })

    return {"conversation": dict(conversation), "messages": messages}


@app.post("/api/conversations/{conversation_id}/messages", status_code=201)
def save_message(conversation_id: str, request: StoredMessageCreate) -> dict:
    message_id = uuid.uuid4().hex
    now = utc_now()
    metrics_json = json.dumps(request.metrics) if request.metrics is not None else None

    with db_connection() as connection:
        conversation = connection.execute(
            "SELECT title FROM conversations WHERE id = ?",
            (conversation_id,),
        ).fetchone()
        if conversation is None:
            raise HTTPException(status_code=404, detail="Conversation not found.")

        connection.execute(
            """
            INSERT INTO messages (
                id, conversation_id, role, content, metrics_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (message_id, conversation_id, request.role, request.content, metrics_json, now),
        )

        title = conversation["title"]
        if request.role == "user" and title == "New conversation":
            first_line = request.content.strip().splitlines()[0]
            title = first_line[:77] + "..." if len(first_line) > 80 else first_line
            connection.execute(
                "UPDATE conversations SET title = ? WHERE id = ?",
                (title, conversation_id),
            )

        connection.execute(
            "UPDATE conversations SET updated_at = ? WHERE id = ?",
            (now, conversation_id),
        )

    return {
        "id": message_id,
        "role": request.role,
        "content": request.content,
        "metrics": request.metrics,
        "created_at": now,
    }


@app.post("/api/chat/stream")
async def chat_stream(request: ChatRequest) -> StreamingResponse:
    async def event_stream():
        request_started = perf_counter()
        first_generated_at = None
        output_characters = 0
        reasoning_characters = 0
        usage = None
        server_stats = {}

        body = {
            "model": request.model,
            "messages": [message.model_dump() for message in request.messages],
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        timeout = httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0)

        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                async with client.stream(
                    "POST",
                    f"{MODEL_SERVER_URL}/v1/chat/completions",
                    headers=model_server_headers(),
                    json=body,
                ) as response:
                    if response.is_error:
                        detail = (await response.aread()).decode("utf-8", errors="replace")
                        yield make_event({
                            "type": "error",
                            "message": detail.strip() or f"Model server returned HTTP {response.status_code}.",
                        })
                    else:
                        async for line in response.aiter_lines():
                            if not line.startswith("data:"):
                                continue

                            data = line.partition(":")[2].strip()
                            if data == "[DONE]":
                                break
                            if not data:
                                continue

                            try:
                                chunk = json.loads(data)
                            except json.JSONDecodeError:
                                continue

                            if isinstance(chunk.get("usage"), dict):
                                usage = chunk["usage"]
                            for stats_key in ("stats", "metrics", "timings"):
                                if isinstance(chunk.get(stats_key), dict):
                                    server_stats.update(chunk[stats_key])

                            if chunk.get("error"):
                                error = chunk["error"]
                                message = error.get("message", str(error)) if isinstance(error, dict) else str(error)
                                yield make_event({"type": "error", "message": message})
                                break

                            choices = chunk.get("choices") or []
                            if not choices:
                                continue

                            delta = choices[0].get("delta") or {}
                            reasoning = delta.get("reasoning")
                            if not isinstance(reasoning, str):
                                reasoning = delta.get("reasoning_content")
                            content = delta.get("content")

                            if isinstance(reasoning, str) and reasoning:
                                if first_generated_at is None:
                                    first_generated_at = perf_counter()
                                reasoning_characters += len(reasoning)

                            if isinstance(content, str) and content:
                                if first_generated_at is None:
                                    first_generated_at = perf_counter()
                                output_characters += len(content)
                                yield make_event({"type": "delta", "content": content})

        except httpx.ConnectError:
            yield make_event({
                "type": "error",
                "message": "Could not reach the model server. Check that its local server is running.",
            })
        except httpx.HTTPError as error:
            yield make_event({"type": "error", "message": f"Model server connection failed: {error}"})

        finished_at = perf_counter()
        total_duration = finished_at - request_started
        generation_duration = (
            finished_at - first_generated_at
            if first_generated_at is not None
            else None
        )

        prompt_tokens = usage.get("prompt_tokens") if usage else None
        completion_tokens = usage.get("completion_tokens") if usage else None
        total_tokens = usage.get("total_tokens") if usage else None
        completion_details = usage.get("completion_tokens_details") or {} if usage else {}
        reasoning_tokens = completion_details.get("reasoning_tokens")

        output_tokens_per_second = None
        if isinstance(completion_tokens, (int, float)) and generation_duration and generation_duration > 0:
            output_tokens_per_second = round(completion_tokens / generation_duration, 2)

        def first_number(*values):
            for value in values:
                if isinstance(value, (int, float)):
                    return float(value)
            return None

        server_ttft = first_number(
            server_stats.get("time_to_first_token_ms"),
            server_stats.get("time_to_first_token_seconds"),
            server_stats.get("time_to_first_token"),
        )
        if server_stats.get("time_to_first_token_ms") is None and server_ttft is not None:
            server_ttft *= 1000

        server_generation = first_number(
            server_stats.get("generation_duration_ms"),
            server_stats.get("generation_time"),
            server_stats.get("generation_time_seconds"),
        )
        if server_stats.get("generation_duration_ms") is None and server_generation is not None:
            server_generation *= 1000

        server_prompt = first_number(
            server_stats.get("prompt_processing_ms"),
            server_stats.get("prompt_eval_time_ms"),
            server_stats.get("prompt_processing_time"),
            server_stats.get("prompt_eval_time"),
        )
        if (
            server_stats.get("prompt_processing_ms") is None
            and server_stats.get("prompt_eval_time_ms") is None
            and server_prompt is not None
        ):
            server_prompt *= 1000

        server_rate = first_number(
            server_stats.get("tokens_per_second"),
            server_stats.get("output_tokens_per_second"),
        )

        if server_rate is not None:
            output_tokens_per_second = round(server_rate, 2)

        prompt_processing_ms = (
            round(server_prompt, 1) if server_prompt is not None else None
        )
        prompt_tokens_per_second = None
        if (
            isinstance(prompt_tokens, (int, float))
            and prompt_processing_ms is not None
            and prompt_processing_ms > 0
        ):
            prompt_tokens_per_second = round(prompt_tokens / (prompt_processing_ms / 1000), 2)

        yield make_event({
            "type": "metrics",
            "metrics": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
                "reasoning_tokens": reasoning_tokens,
                "usage_available": usage is not None,
                "time_to_first_token_ms": (
                    round(server_ttft, 1) if server_ttft is not None
                    else (
                        round((first_generated_at - request_started) * 1000, 1)
                        if first_generated_at is not None else None
                    )
                ),
                "prompt_processing_ms": prompt_processing_ms,
                "prompt_tokens_per_second": prompt_tokens_per_second,
                "generation_duration_ms": (
                    round(server_generation, 1) if server_generation is not None
                    else (
                        round(generation_duration * 1000, 1)
                        if generation_duration is not None else None
                    )
                ),
                "total_duration_ms": round(total_duration * 1000, 1),
                "output_tokens_per_second": output_tokens_per_second,
                "output_characters": output_characters,
                "reasoning_characters": reasoning_characters,
            },
        })
        yield make_event({"type": "done"})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
