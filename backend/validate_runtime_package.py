from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

import psutil
from fastapi.testclient import TestClient

import app as workspace_api

from llama_runtime import LlamaCppRuntimeManager, LlamaRuntimeError
from native_inference_runtime import NativeInferenceRuntimeManager, NativeInferenceRuntimeError
from runtime_adapters import (
    OpenAICompatibleAdapter,
    RuntimeEvent,
    RuntimeStreamError,
    WorkspaceRuntimeAdapter,
)


EXPECTED_MODEL_SHA256 = "fb044e93939a70469c905781334f5de1e6c8b608ced6cbc8c9249bd4127d9526"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


async def collect_stream(adapter: Any, payload: dict[str, Any]) -> dict[str, Any]:
    started = time.perf_counter()
    first_token_seconds: float | None = None
    text_parts: list[str] = []
    reasoning_characters = 0
    event_counts: dict[str, int] = {}
    finished_message = ""
    usage: dict[str, Any] = {}

    async for event in adapter.stream_chat(payload):
        if isinstance(event, RuntimeStreamError):
            raise RuntimeError(f"Inference stream failed with HTTP {event.status_code}: {event.message}")
        if not isinstance(event, RuntimeEvent):
            continue

        event_counts[event.kind] = event_counts.get(event.kind, 0) + 1
        if event.kind == "error":
            raise RuntimeError(str(event.data.get("message") or "The inference provider reported an error."))
        if event.kind in {"text_delta", "reasoning_delta"}:
            fragment = event.data.get("content")
            if isinstance(fragment, str) and fragment:
                if first_token_seconds is None:
                    first_token_seconds = time.perf_counter() - started
                if event.kind == "text_delta":
                    text_parts.append(fragment)
                else:
                    reasoning_characters += len(fragment)
        if event.kind == "usage":
            usage.update(event.data)
        elif event.kind == "finished":
            message = event.data.get("message")
            if isinstance(message, str) and message.strip():
                finished_message = message.strip()
            if isinstance(event.data.get("usage"), dict):
                usage.update(event.data["usage"])

    elapsed = time.perf_counter() - started
    # Some Workspace Runtime providers send their accumulated final message only
    # in the terminal event; streamed deltas remain preferred for TTFT.
    output = "".join(text_parts).strip() or finished_message
    if not output:
        raise RuntimeError(
            "The provider finished without a final text response. "
            f"Received events={event_counts}; reasoning_characters={reasoning_characters}; "
            f"usage={usage}."
        )
    prompt_tokens = usage.get("prompt_tokens", usage.get("input_tokens"))
    completion_tokens = usage.get(
        "completion_tokens",
        usage.get("output_tokens", usage.get("total_output_tokens")),
    )
    if not isinstance(prompt_tokens, int) or prompt_tokens < 1:
        raise RuntimeError(f"The provider did not report valid prompt-token usage: {usage}; events={event_counts}")
    if not isinstance(completion_tokens, int) or completion_tokens < 1:
        raise RuntimeError(f"The provider did not report valid completion-token usage: {usage}; events={event_counts}")

    timings = usage.get("timings") if isinstance(usage.get("timings"), dict) else {}
    return {
        "text": output,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "first_token_seconds": first_token_seconds,
        "elapsed_seconds": elapsed,
        "end_to_end_tokens_per_second": completion_tokens / elapsed if elapsed > 0 else 0.0,
        "prompt_per_second": timings.get("prompt_per_second"),
        "predicted_per_second": timings.get("predicted_per_second"),
        "timing_precision": usage.get("timing_precision", timings.get("timing_precision")),
    }


def run_stream(adapter: Any, payload: dict[str, Any]) -> dict[str, Any]:
    return asyncio.run(collect_stream(adapter, payload))


def install_and_select_through_workspace_api(
    native: NativeInferenceRuntimeManager,
    llama: LlamaCppRuntimeManager,
    archive: Path,
    model_id: str,
    context_length: int,
) -> dict[str, Any]:
    """Exercise the real FastAPI route and desktop CORS origin used by Tauri."""
    previous_native = workspace_api.native_inference_runtime_manager
    previous_llama = workspace_api.llama_runtime_manager
    workspace_api.native_inference_runtime_manager = native
    workspace_api.llama_runtime_manager = llama
    origin = "http://tauri.localhost"
    client = TestClient(
        workspace_api.app,
        base_url="http://127.0.0.1:8000",
        raise_server_exceptions=False,
    )
    try:
        # Do not enter TestClient's context manager here: it runs the app's
        # startup/shutdown hooks, and the normal shutdown hook stops runtimes.
        # This validator is testing the API route against already-owned
        # temporary runtime managers, not starting or stopping the whole app.
        preflight = client.options(
            "/api/runtime/native/install",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        if preflight.status_code != 200 or preflight.headers.get("access-control-allow-origin") != origin:
            raise RuntimeError(
                "Workspace's desktop-origin CORS preflight failed: "
                f"HTTP {preflight.status_code}; "
                f"allow-origin={preflight.headers.get('access-control-allow-origin')!r}; "
                f"body={preflight.text[:1000]!r}"
            )

        imported = client.post(
            "/api/runtime/native/install",
            headers={"Origin": origin},
            json={"path": str(archive)},
        )
        if imported.status_code != 200:
            raise RuntimeError(
                "Workspace's custom-package HTTP import route failed: "
                f"HTTP {imported.status_code}; body={imported.text[:2000]!r}; "
                f"allow-origin={imported.headers.get('access-control-allow-origin')!r}"
            )
        payload = imported.json()
        installed = payload.get("runtime") if isinstance(payload, dict) else None
        if not isinstance(installed, dict) or not installed.get("installed"):
            raise RuntimeError(f"Workspace's import API returned an invalid runtime result: {payload!r}")
        if installed.get("engine_id") != "new1" or installed.get("runtime_protocol") != "workspace_runtime_v1":
            raise RuntimeError(f"Workspace's import API installed an unexpected package: {installed!r}")

        selected = client.post(
            "/api/runtime/provider",
            headers={"Origin": origin},
            json={"provider": "native_inference"},
        )
        if selected.status_code != 200:
            raise RuntimeError(
                "Workspace could not select NEW_1 through its HTTP API: "
                f"HTTP {selected.status_code}; body={selected.text[:2000]!r}"
            )
        if native.selected_provider != "native_inference":
            raise RuntimeError("The Workspace HTTP API did not persist the NEW_1 provider selection.")

        validation = client.post(
            "/api/models/validate",
            headers={"Origin": origin},
            json={"model": model_id, "context_length": context_length},
        )
        if validation.status_code != 200:
            raise RuntimeError(
                "Workspace's model compatibility preflight failed for the pinned real 0.8B model: "
                f"HTTP {validation.status_code}; body={validation.text[:2000]!r}"
            )
        validation_body = validation.json()
        validation_result = validation_body.get("validation") if isinstance(validation_body, dict) else None
        if (
            not isinstance(validation_result, dict)
            or validation_result.get("compatible") is not True
            or validation_result.get("model_profile") != "Qwen3.5 0.8B"
        ):
            raise RuntimeError(
                "Workspace returned an invalid model compatibility preflight result: "
                f"{validation_body!r}"
            )
        print("PASS: Workspace HTTP model preflight accepted the pinned real Qwen3.5 0.8B GGUF.")
        return installed
    finally:
        client.close()
        workspace_api.native_inference_runtime_manager = previous_native
        workspace_api.llama_runtime_manager = previous_llama


def print_result(label: str, load_seconds: float, result: dict[str, Any], threads: int, context: int) -> None:
    print(
        f"{label}: threads={threads}; context={context}; "
        f"load_seconds={load_seconds:.3f}; "
        f"ttft_seconds={result['first_token_seconds']:.3f}" if result["first_token_seconds"] is not None
        else f"{label}: threads={threads}; context={context}; load_seconds={load_seconds:.3f}; ttft_seconds=unavailable"
    )
    print(
        f"{label}: prompt_tokens={result['prompt_tokens']}; "
        f"completion_tokens={result['completion_tokens']}; "
        f"end_to_end_tokens_per_second={result['end_to_end_tokens_per_second']:.3f}; "
        f"provider_predicted_tokens_per_second={result['predicted_per_second']}; "
        f"timing_precision={result['timing_precision']}"
    )
    print(f"{label}: response={result['text']!r}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Exercise the production Workspace managers against bundled llama.cpp CPU and the published NEW_1 runtime."
    )
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--model-path", required=True, type=Path)
    parser.add_argument("--bundled-runtime-dir", required=True, type=Path)
    parser.add_argument("--context-length", type=int, default=8192)
    parser.add_argument("--max-output-tokens", type=int, default=96)
    parser.add_argument("--expected-model-sha256", default=EXPECTED_MODEL_SHA256)
    args = parser.parse_args()

    archive = args.archive.expanduser().resolve(strict=True)
    model_path = args.model_path.expanduser().resolve(strict=True)
    bundled_runtime_dir = args.bundled_runtime_dir.expanduser().resolve(strict=True)

    if not archive.is_file() or archive.suffix.casefold() != ".zip":
        raise SystemExit("A NEW_1 Workspace runtime ZIP is required.")
    if not model_path.is_file() or model_path.suffix.casefold() != ".gguf":
        raise SystemExit("A complete Qwen3.5 GGUF model file is required.")
    if not bundled_runtime_dir.is_dir():
        raise SystemExit("The app's bundled llama.cpp runtime directory is missing.")
    if not 256 <= args.context_length <= 32768:
        raise SystemExit("Context length must be between 256 and 32768.")
    if not 1 <= args.max_output_tokens <= 4096:
        raise SystemExit("Maximum output tokens must be between 1 and 4096.")

    if sha256_file(model_path) != args.expected_model_sha256:
        raise SystemExit("The selected Qwen3.5 GGUF failed its pinned SHA-256 check.")
    with model_path.open("rb") as source:
        if source.read(4) != b"GGUF":
            raise SystemExit("The selected Qwen3.5 model is not a valid GGUF file.")

    physical_threads = psutil.cpu_count(logical=False)
    threads = max(1, int(physical_threads or 4))
    model_id = model_path.name
    prompt = "Reply with exactly the single word READY. Do not include analysis or explanation."
    request = {
        "model": model_id,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": args.max_output_tokens,
        "temperature": 0.0,
        "top_p": 1.0,
        "top_k": 1,
        "seed": 123,
        "stream": True,
        "stream_options": {"include_usage": True},
    }

    with tempfile.TemporaryDirectory(prefix="workspace-runtime-comparison-") as temporary:
        data_dir = Path(temporary) / "workspace-data"
        os.environ["WORKSPACE_BUNDLED_LLAMA_DIR"] = str(bundled_runtime_dir)
        llama = LlamaCppRuntimeManager(data_dir, startup_timeout=600.0)
        native = NativeInferenceRuntimeManager(data_dir, llama, startup_timeout=900.0)

        try:
            selected_models = llama.set_models_directory(model_path.parent)
            resolved_model = llama.resolve_model(model_id)
            if resolved_model != model_path:
                raise RuntimeError("Workspace did not resolve the exact verified GGUF selected for comparison.")

            if llama.binary_path is None or llama.bundled_binary_path is None:
                raise RuntimeError("The bundled llama.cpp CPU executable was not found by the production runtime manager.")
            if llama.status().get("runtime_source") != "bundled":
                raise RuntimeError("The baseline did not resolve to the app's bundled llama.cpp executable.")

            baseline_load = llama.start_model(
                model_id,
                context_length=args.context_length,
                threads=threads,
                reasoning_budget=0,
                concurrent_predictions=1,
                batch_size=512,
                ubatch_size=128,
            )
            if not llama.status().get("ready"):
                raise RuntimeError(f"Bundled llama.cpp did not become ready: {llama.status()}")
            baseline_adapter = OpenAICompatibleAdapter(
                llama.base_url,
                timeout=180.0,
            )
            baseline_result = run_stream(baseline_adapter, request)
            print_result(
                "BUNDLED_LLAMA_CPP_CPU",
                float(baseline_load["load_time_seconds"]),
                baseline_result,
                threads,
                args.context_length,
            )
            llama.stop()
            if llama.status().get("running"):
                raise RuntimeError("Bundled llama.cpp did not unload cleanly.")

            installed = install_and_select_through_workspace_api(
                native, llama, archive, model_id, args.context_length
            )
            print(
                "PASS: the real Workspace HTTP import route accepted the published NEW_1 ZIP "
                "from the Tauri desktop origin, passed CORS preflight, and selected the provider."
            )
            native_load = native.start_model(
                model_id,
                context_length=args.context_length,
                concurrent_predictions=1,
                batch_size=512,
                ubatch_size=128,
            )
            native_status = native.status()
            if not native_status.get("ready"):
                raise RuntimeError(f"NEW_1 did not become ready: {native_status}")
            native_threads = int(native_status.get("load_config", {}).get("threads", threads))
            if native_threads != threads:
                raise RuntimeError(
                    f"The two providers did not use the same physical-core thread count: "
                    f"llama.cpp={threads}, NEW_1={native_threads}."
                )

            native_adapter = WorkspaceRuntimeAdapter(
                native.base_url,
                timeout=180.0,
            )
            capabilities = asyncio.run(native_adapter.discover_capabilities())
            if not capabilities.chat_stream or "chat" not in capabilities.tasks:
                raise RuntimeError(f"NEW_1 did not advertise streamed chat support: {capabilities.as_dict()}")
            native_result = run_stream(native_adapter, request)
            print_result(
                "NEW1_NATIVE_Q4_CPU",
                float(native_load["load_time_seconds"]),
                native_result,
                native_threads,
                args.context_length,
            )
            native.stop()
            if native.status().get("running"):
                raise RuntimeError("NEW_1 did not unload cleanly.")

            native.select_provider("llama_cpp")
            if native.selected_provider != "llama_cpp":
                raise RuntimeError("Workspace could not switch back to its llama.cpp CPU baseline.")
            recovery_load = llama.start_model(
                model_id,
                context_length=args.context_length,
                threads=threads,
                reasoning_budget=0,
                concurrent_predictions=1,
                batch_size=512,
                ubatch_size=128,
            )
            if not llama.status().get("ready"):
                raise RuntimeError("llama.cpp did not become ready after switching back from NEW_1.")
            llama.stop()
            print(
                "PASS: production Workspace managers imported NEW_1, ran both providers with the same GGUF, "
                "context, CPU threads and streamed request, unloaded both, then switched back to bundled llama.cpp. "
                f"Recovery load={float(recovery_load['load_time_seconds']):.3f}s."
            )
        finally:
            native.shutdown()
            llama.shutdown()
            os.environ.pop("WORKSPACE_BUNDLED_LLAMA_DIR", None)

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f"Workspace runtime comparison acceptance failed: {error}", flush=True)
        raise SystemExit(1) from error
