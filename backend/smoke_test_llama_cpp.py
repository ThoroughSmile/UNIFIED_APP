"""End-to-end smoke test for Workspace-owned llama.cpp inference.

CI supplies a verified small GGUF file through WORKSPACE_TEST_MODEL_PATH.
This script installs the pinned runtime, imports the file into Workspace storage,
starts the managed llama-server child, checks model identity, streams one reply,
and stops only the process owned by this manager.
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

import httpx

from llama_runtime import LlamaCppRuntimeManager
from runtime_adapters import OpenAICompatibleAdapter, RuntimeStreamError


async def verify_chat(base_url: str, model_id: str) -> str:
    timeout = httpx.Timeout(connect=8.0, read=120.0, write=30.0, pool=8.0)
    adapter = OpenAICompatibleAdapter(base_url, timeout=timeout)
    models = await adapter.list_models()
    identifiers = {item["id"] for item in models}
    if model_id not in identifiers:
        raise RuntimeError(
            f"llama-server did not advertise Workspace model ID {model_id!r}; got {sorted(identifiers)!r}."
        )

    text_parts: list[str] = []
    payload = {
        "model": model_id,
        "messages": [{
            "role": "user",
            "content": "Reply with exactly: WORKSPACE_MANAGED_LLAMA_OK",
        }],
        "temperature": 0,
        "max_tokens": 48,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    finished = False
    async for event in adapter.stream_chat(payload):
        if isinstance(event, RuntimeStreamError):
            raise RuntimeError(
                f"llama-server chat returned HTTP {event.status_code}: {event.message}"
            )
        if event.kind == "text_delta":
            fragment = event.data.get("content")
            if isinstance(fragment, str):
                text_parts.append(fragment)
        elif event.kind == "finished":
            finished = True

    answer = "".join(text_parts).strip()
    if not finished or not answer:
        raise RuntimeError("Managed llama.cpp did not produce a completed streamed answer.")
    return answer


def main() -> int:
    model_value = os.environ.get("WORKSPACE_TEST_MODEL_PATH", "").strip()
    data_value = os.environ.get("WORKSPACE_TEST_DATA_DIR", "").strip()
    if not model_value:
        print("WORKSPACE_TEST_MODEL_PATH is required.")
        return 2

    model_file = Path(model_value).expanduser().resolve()
    if not model_file.is_file() or model_file.suffix.casefold() != ".gguf":
        print("The managed runtime smoke test requires an existing GGUF test file.")
        return 2

    temporary_data = None
    if data_value:
        data_directory = Path(data_value).expanduser()
    else:
        temporary_data = tempfile.TemporaryDirectory(prefix="workspace-managed-llama-")
        data_directory = Path(temporary_data.name)

    manager = LlamaCppRuntimeManager(data_directory, startup_timeout=240.0)
    try:
        print("Installing the pinned llama.cpp runtime through Workspace...")
        install = manager.install_runtime()
        if not install.get("installed"):
            raise RuntimeError("Workspace did not report the llama.cpp runtime as installed.")

        print("Importing the GGUF into Workspace-owned model storage...")
        with model_file.open("rb") as source:
            model = manager.import_model(source, model_file.name)
        model_id = model["id"]

        print(f"Starting the Workspace-managed llama-server with {model_id}...")
        started = manager.start_model(
            model_id,
            context_length=2048,
            threads=2,
            gpu_layers=0,
        )
        base_url = manager.base_url
        if not base_url:
            raise RuntimeError("The manager did not retain a ready loopback URL.")

        status = manager.status()
        if not status.get("managed_by_workspace") or not status.get("ready"):
            raise RuntimeError(f"Managed llama-server is not ready: {status!r}")

        print("Checking model inventory and streamed chat...")
        answer = asyncio.run(verify_chat(base_url, model_id))
        print(f"Model load completed in {started['load_time_seconds']} seconds.")
        print(f"Model response: {answer}")
        print("RESULT: PASS — managed runtime install, GGUF import, launch, inventory, chat and shutdown.")

        return 0
    except Exception as error:
        print(f"RESULT: FAIL — {error}")
        try:
            print("Runtime log tail:")
            print(manager._read_log_tail(next(manager.logs_directory.glob("llama-server-*.log"))))
        except (OSError, StopIteration):
            pass
        return 1
    finally:
        try:
            stopped = manager.stop()
            print(f"Workspace runtime stopped: {not stopped.get('running', False)}")
        except Exception as error:
            print(f"Workspace runtime shutdown failed: {error}")
        if temporary_data is not None:
            temporary_data.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
