import json
import os
from typing import Literal

import httpx
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

APP_NAME = "Local AI Workspace API"
MODEL_SERVER_URL = os.getenv(
    "MODEL_SERVER_BASE_URL", "http://127.0.0.1:1234"
).rstrip("/")
MODEL_SERVER_API_KEY = os.getenv("MODEL_SERVER_API_KEY", "").strip()

app = FastAPI(title=APP_NAME, version="0.1.0")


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


@app.post("/api/chat/stream")
async def chat_stream(request: ChatRequest) -> StreamingResponse:
    async def event_stream():
        body = {
            "model": request.model,
            "messages": [message.model_dump() for message in request.messages],
            "stream": True,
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
                        yield make_event({"type": "done"})
                        return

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

                        if chunk.get("error"):
                            error = chunk["error"]
                            message = error.get("message", str(error)) if isinstance(error, dict) else str(error)
                            yield make_event({"type": "error", "message": message})
                            break

                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        content = delta.get("content")
                        if isinstance(content, str) and content:
                            yield make_event({"type": "delta", "content": content})

            yield make_event({"type": "done"})
        except httpx.ConnectError:
            yield make_event({
                "type": "error",
                "message": "Could not reach the model server. Check that its local server is running.",
            })
            yield make_event({"type": "done"})
        except httpx.HTTPError as error:
            yield make_event({"type": "error", "message": f"Model server connection failed: {error}"})
            yield make_event({"type": "done"})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
