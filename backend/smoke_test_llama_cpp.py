"""One-shot live smoke test for llama.cpp's OpenAI-compatible server mode.

Run from the repository root with test-llama-cpp.bat. The test only lists
models and submits one short chat request; it never loads or unloads models.
"""
from __future__ import annotations

import asyncio
import os
import sys
from urllib.parse import urlsplit

import httpx

from runtime_adapters import (
    OpenAICompatibleAdapter,
    RuntimeStreamError,
)


def resolve_server_url() -> str:
    value = (
        os.getenv("LLAMA_CPP_BASE_URL")
        or os.getenv("MODEL_SERVER_BASE_URL")
        or "http://127.0.0.1:9931"
    ).strip()
    parsed = urlsplit(value)

    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Use a full server origin such as http://127.0.0.1:9931.")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("The server URL must not contain credentials, a query, or a fragment.")
    if parsed.path not in {"", "/"}:
        raise ValueError(
            "Use the server origin only, without /v1, /v1/models, or another endpoint path."
        )

    return value.rstrip("/")


async def run_smoke_test() -> bool:
    try:
        base_url = resolve_server_url()
    except ValueError as error:
        print(f"Configuration error: {error}")
        return False

    api_key = (
        os.getenv("LLAMA_CPP_API_KEY")
        or os.getenv("MODEL_SERVER_API_KEY")
        or ""
    ).strip()
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    timeout = httpx.Timeout(connect=8.0, read=120.0, write=15.0, pool=8.0)
    adapter = OpenAICompatibleAdapter(base_url, headers, timeout=timeout)

    print(f"Checking llama.cpp server at {base_url} ...")
    try:
        models = await adapter.list_models()
    except (httpx.HTTPError, RuntimeError, ValueError) as error:
        print(f"Model inventory check failed: {error}")
        print("Confirm llama-server is running, the address is reachable, and any API key is correct.")
        return False

    if not models:
        print("The server returned no loaded models.")
        print("This check expects a loaded single-model server (started with -m or -hf).")
        print("Router-mode model management is not part of the current Workspace adapter.")
        return False

    model_id = models[0]["id"]
    print(f"Inventory check passed: {len(models)} model(s) visible.")
    print(f"Testing chat with model: {model_id}")

    payload = {
        "model": model_id,
        "messages": [
            {
                "role": "user",
                "content": "Reply with exactly: LLAMA_CPP_WORKSPACE_OK",
            }
        ],
        "temperature": 0,
        "max_tokens": 32,
        "stream": True,
    }

    text_parts: list[str] = []
    finished = False
    try:
        async for event in adapter.stream_chat(payload):
            if isinstance(event, RuntimeStreamError):
                print(f"Chat request failed with HTTP {event.status_code}: {event.message}")
                return False
            if event.kind == "text_delta":
                content = event.data.get("content")
                if isinstance(content, str):
                    text_parts.append(content)
            elif event.kind == "finished":
                finished = True
    except (httpx.HTTPError, RuntimeError, ValueError) as error:
        print(f"Chat stream failed: {error}")
        return False

    answer = "".join(text_parts).strip()
    if not finished or not answer:
        print("Chat stream did not produce a completed text response.")
        return False

    print("Chat stream check passed.")
    print(f"Model response: {answer}")
    print("RESULT: PASS — model inventory and streamed chat both worked.")
    return True


def main() -> int:
    try:
        passed = asyncio.run(run_smoke_test())
    except KeyboardInterrupt:
        print("\nSmoke test cancelled.")
        return 130
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
