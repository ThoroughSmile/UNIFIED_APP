from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import psutil
from fastapi.testclient import TestClient

import app as workspace_api

from llama_runtime import LlamaCppRuntimeManager, LlamaRuntimeError
from native_inference_runtime import NativeInferenceRuntimeManager, NativeInferenceRuntimeError
from runtime_lifecycle import RuntimeLifecycleCoordinator
from runtime_adapters import (
    OpenAICompatibleAdapter,
    RuntimeEvent,
    RuntimeStreamError,
    WorkspaceRuntimeAdapter,
)


EXPECTED_MODEL_SHA256 = "fb044e93939a70469c905781334f5de1e6c8b608ced6cbc8c9249bd4127d9526"
EXPECTED_FALLBACK_MODEL_SHA256 = "25082a7dd3776cc3c741c6347d3bd04523f05796607b3fbc32fa3a25dfa1418c"


def _configure_console_encoding() -> None:
    # GitHub's Windows PowerShell runner can inherit cp1252. Model output may
    # contain emoji or other Unicode; printing it must not fail the acceptance.
    for output_stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(output_stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="backslashreplace")
            except (OSError, ValueError):
                pass


_configure_console_encoding()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


async def collect_stream(adapter: Any, payload: dict[str, Any]) -> dict[str, Any]:
    started = time.perf_counter()
    first_token_seconds: float | None = None
    first_generated_token_seconds: float | None = None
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
                elapsed = time.perf_counter() - started
                if first_generated_token_seconds is None:
                    first_generated_token_seconds = elapsed
                if event.kind == "text_delta":
                    if first_token_seconds is None:
                        first_token_seconds = elapsed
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
        "first_generated_token_seconds": first_generated_token_seconds,
        "elapsed_seconds": elapsed,
        "end_to_end_tokens_per_second": completion_tokens / elapsed if elapsed > 0 else 0.0,
        "prompt_per_second": timings.get("prompt_per_second"),
        "predicted_per_second": timings.get("predicted_per_second"),
        "timing_precision": usage.get("timing_precision", timings.get("timing_precision")),
    }


def run_stream(adapter: Any, payload: dict[str, Any]) -> dict[str, Any]:
    return asyncio.run(collect_stream(adapter, payload))


def exercise_workspace_model_api(
    client: TestClient,
    manager: Any,
    model_id: str,
    context_length: int,
    max_output_tokens: int,
    *,
    expected_backend: str | None,
    label: str,
    chat_repetitions: int = 1,
) -> dict[str, Any]:
    """Load, chat-stream and unload through the same HTTP routes as the Workspace UI."""
    headers = {"Origin": "http://tauri.localhost"}
    load_options = {
        "model": model_id,
        "context_length": context_length,
        "reasoning_budget": 0,
        "concurrent_predictions": 1,
        "batch_size": 256,
        "ubatch_size": 64,
    }
    validation = client.post("/api/models/validate", headers=headers, json=load_options)
    if validation.status_code != 200:
        raise RuntimeError(
            f"{label}: model preflight failed: HTTP {validation.status_code}; body={validation.text[:2000]!r}"
        )
    validation_body = validation.json()
    validation_result = validation_body.get("validation") if isinstance(validation_body, dict) else None
    if not isinstance(validation_result, dict) or validation_result.get("compatible") is not True:
        raise RuntimeError(f"{label}: invalid model-preflight response: {validation_body!r}")
    if expected_backend is not None and validation_result.get("execution_backend") != expected_backend:
        raise RuntimeError(
            f"{label}: route selected {validation_result.get('execution_backend')!r}, "
            f"expected {expected_backend!r}."
        )

    started_load = time.perf_counter()
    loaded = client.post("/api/models/load", headers=headers, json=load_options)
    if loaded.status_code != 200:
        raise RuntimeError(
            f"{label}: model-load route failed: HTTP {loaded.status_code}; body={loaded.text[:3000]!r}"
        )
    load_body = loaded.json()
    load_result = load_body.get("result") if isinstance(load_body, dict) else None
    if not isinstance(load_result, dict) or load_result.get("model_id") != model_id:
        raise RuntimeError(f"{label}: invalid model-load response: {load_body!r}")
    load_elapsed = time.perf_counter() - started_load

    status = manager.status()
    if not status.get("running") or not status.get("ready") or status.get("active_model") != model_id:
        raise RuntimeError(f"{label}: runtime manager is not ready after HTTP load: {status!r}")
    actual_backend = status.get("load_config", {}).get("execution_backend")
    if expected_backend is not None and actual_backend != expected_backend:
        raise RuntimeError(
            f"{label}: live runtime reports {actual_backend!r}, expected {expected_backend!r}."
        )

    def runtime_log_tail() -> str:
        logs_directory = getattr(manager, "logs_directory", None)
        if logs_directory is None:
            return ""
        safe_log_name = hashlib.sha256(model_id.encode("utf-8")).hexdigest()[:16]
        log_path = Path(logs_directory) / f"custom-inference-{safe_log_name}.log"
        try:
            if log_path.is_file():
                return log_path.read_text(encoding="utf-8", errors="replace")[-6000:]
        except OSError:
            pass
        return ""

    if not 1 <= chat_repetitions <= 8:
        raise ValueError("chat_repetitions must be between 1 and 8.")

    outputs: list[str] = []
    chat_elapsed = 0.0
    metrics: dict[str, Any] = {}
    for repetition in range(1, chat_repetitions + 1):
        started_chat = time.perf_counter()
        response_parts: list[str] = []
        errors: list[str] = []
        repetition_metrics: dict[str, Any] = {}
        event_types: list[str] = []
        first_visible_seconds: float | None = None
        reasoning_characters = 0
        heartbeat_events = 0
        with client.stream(
            "POST",
            "/api/chat/stream",
            headers=headers,
            json={
                "model": model_id,
                "messages": [{
                    "role": "user",
                    "content": "Reply with exactly the single word READY. Do not include analysis or explanation.",
                }],
                # Match the app's shipped fast-answer settings. Reasoning is opt-in.
                "temperature": 0.7,
                "top_p": 0.95,
                "top_k": 40,
                "repeat_penalty": 1.0,
                "max_output_tokens": max_output_tokens,
                "thinking_mode": "off",
            },
        ) as response:
            if response.status_code != 200:
                body = response.read().decode("utf-8", errors="replace")
                raise RuntimeError(
                    f"{label}: chat-stream repetition {repetition}/{chat_repetitions} failed: "
                    f"HTTP {response.status_code}; body={body[:3000]!r}"
                )
            for line in response.iter_lines():
                if not line.startswith("data:"):
                    continue
                raw = line.partition(":")[2].strip()
                if not raw:
                    continue
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError as error:
                    raise RuntimeError(
                        f"{label}: malformed Workspace SSE data on repetition {repetition}: {raw[:500]!r}"
                    ) from error
                if not isinstance(event, dict):
                    continue
                event_type = event.get("type")
                event_types.append(str(event_type))
                if event_type == "delta" and isinstance(event.get("content"), str):
                    if event["content"] and first_visible_seconds is None:
                        first_visible_seconds = time.perf_counter() - started_chat
                    response_parts.append(event["content"])
                elif event_type == "replace" and isinstance(event.get("content"), str):
                    if event["content"] and first_visible_seconds is None:
                        first_visible_seconds = time.perf_counter() - started_chat
                    response_parts = [event["content"]]
                elif event_type == "reasoning":
                    reasoning_characters += len(str(event.get("content") or ""))
                elif event_type == "heartbeat":
                    heartbeat_events += 1
                elif event_type == "error":
                    errors.append(str(event.get("message") or "Unknown stream error"))
                elif event_type == "done" and event.get("error"):
                    errors.append(str(event["error"]))
                elif event_type == "metrics" and isinstance(event.get("metrics"), dict):
                    repetition_metrics = event["metrics"]

        repetition_elapsed = time.perf_counter() - started_chat
        chat_elapsed += repetition_elapsed
        output = "".join(response_parts).strip()
        if first_visible_seconds is None:
            raise RuntimeError(
                f"{label}: no visible answer text was streamed. Elapsed={repetition_elapsed:.1f}s; "
                f"reasoning_characters={reasoning_characters}; heartbeats={heartbeat_events}; "
                f"events={event_types!r}; metrics={repetition_metrics!r}"
            )
        if first_visible_seconds > 90.0:
            raise RuntimeError(
                f"{label}: first visible answer text arrived after {first_visible_seconds:.1f}s "
                f"(90s maximum); reasoning_characters={reasoning_characters}; "
                f"heartbeats={heartbeat_events}; metrics={repetition_metrics!r}"
            )
        if errors:
            raise RuntimeError(
                f"{label}: repetition {repetition}/{chat_repetitions} reported errors: "
                f"{errors!r}; events={event_types!r}"
            )
        if "done" not in event_types:
            raise RuntimeError(
                f"{label}: repetition {repetition}/{chat_repetitions} ended without a terminal SSE event; "
                f"events={event_types!r}"
            )
        if not output:
            raise RuntimeError(
                f"{label}: repetition {repetition}/{chat_repetitions} returned no text. "
                f"Events={event_types!r}; metrics={repetition_metrics!r}"
            )
        if "READY" not in output.upper():
            raise RuntimeError(
                f"{label}: repetition {repetition}/{chat_repetitions} did not complete the READY instruction. "
                f"Output={output[:1000]!r}; metrics={repetition_metrics!r}"
            )

        active = manager.status()
        if not active.get("running") or not active.get("ready") or active.get("active_model") != model_id:
            raise RuntimeError(
                f"{label}: runtime became unhealthy after chat repetition {repetition}/{chat_repetitions}: "
                f"{active!r}"
            )
        active_backend = active.get("load_config", {}).get("execution_backend")
        if expected_backend is not None and active_backend != expected_backend:
            raise RuntimeError(
                f"{label}: execution backend changed during inference: "
                f"{active_backend!r}, expected {expected_backend!r}."
            )

        outputs.append(output)
        metrics = repetition_metrics
        print(
            f"PASS: {label} chat {repetition}/{chat_repetitions}: "
            f"elapsed={repetition_elapsed:.3f}s, visible_ttft={first_visible_seconds:.3f}s, "
            f"heartbeat_events={heartbeat_events}, output={output!r}, metrics={repetition_metrics!r}",
            flush=True,
        )

    if expected_backend == "native_q4":
        # Repeated READY requests above use Workspace's shipped sampling defaults.
        # Also qualify the literal greeting that previously returned no visible
        # text and a longer free-running answer using Qwen's recommended preset.
        sampled_cases = (
            ("user_hello_temperature_0_1", "hello", 0.1, 0.95, 40, 3, 1),
            (
                "qwen_recommended_sampling",
                "Give three useful suggestions for organizing a small software project. "
                "Write one complete sentence for each suggestion.",
                1.0, 1.0, 20, 50, 10,
            ),
        )
        for case_name, sampled_prompt, temperature, top_p, top_k, min_chars, min_words in sampled_cases:
            sampled_started = time.perf_counter()
            sampled_response = client.post(
                "/api/chat/stream",
                headers=headers,
                json={
                    "model": model_id,
                    "messages": [{"role": "user", "content": sampled_prompt}],
                    "temperature": temperature,
                    "top_p": top_p,
                    "top_k": top_k,
                    "repeat_penalty": 1.0,
                    "max_output_tokens": max_output_tokens,
                    "thinking_mode": "off",
                },
            )
            sampled_elapsed = time.perf_counter() - sampled_started
            chat_elapsed += sampled_elapsed
            if sampled_response.status_code != 200:
                raise RuntimeError(
                    f"{label}: {case_name} chat failed: HTTP {sampled_response.status_code}; "
                    f"body={sampled_response.text[:3000]!r}"
                )

            sampled_parts: list[str] = []
            sampled_errors: list[str] = []
            sampled_event_types: list[str] = []
            sampled_metrics: dict[str, Any] = {}
            for line in sampled_response.iter_lines():
                if not line.startswith("data:"):
                    continue
                raw = line.partition(":")[2].strip()
                if not raw:
                    continue
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError as error:
                    raise RuntimeError(
                        f"{label}: malformed {case_name} Workspace SSE data: {raw[:500]!r}"
                    ) from error
                if not isinstance(event, dict):
                    continue
                event_type = event.get("type")
                sampled_event_types.append(str(event_type))
                if event_type == "delta" and isinstance(event.get("content"), str):
                    sampled_parts.append(event["content"])
                elif event_type == "error":
                    sampled_errors.append(str(event.get("message") or "Unknown stream error"))
                elif event_type == "done" and event.get("error"):
                    sampled_errors.append(str(event["error"]))
                elif event_type == "metrics" and isinstance(event.get("metrics"), dict):
                    sampled_metrics = event["metrics"]

            sampled_output = "".join(sampled_parts).strip()
            if sampled_errors:
                raise RuntimeError(
                    f"{label}: {case_name} reported errors: {sampled_errors!r}; "
                    f"events={sampled_event_types!r}; runtime_log={runtime_log_tail()!r}"
                )
            if "done" not in sampled_event_types:
                raise RuntimeError(
                    f"{label}: {case_name} ended without a terminal event; "
                    f"events={sampled_event_types!r}; runtime_log={runtime_log_tail()!r}"
                )
            if len(sampled_output) < min_chars or len(sampled_output.split()) < min_words:
                raise RuntimeError(
                    f"{label}: {case_name} returned empty or unusably short visible text: "
                    f"{sampled_output!r}; metrics={sampled_metrics!r}; "
                    f"runtime_log={runtime_log_tail()!r}"
                )
            if sampled_metrics.get("timing_precision") != "engine_measured":
                raise RuntimeError(
                    f"{label}: {case_name} did not report engine-measured timings: "
                    f"output={sampled_output!r}; metrics={sampled_metrics!r}"
                )
            if sampled_metrics.get("prompt_processing_estimated") is not False:
                raise RuntimeError(
                    f"{label}: {case_name} still reports estimated prompt timing: {sampled_metrics!r}"
                )
            for metric_name in (
                "tokens_per_second",
                "prompt_tokens_per_second",
                "generation_duration_ms",
            ):
                metric_value = sampled_metrics.get(metric_name)
                if not isinstance(metric_value, (int, float)) or metric_value <= 0:
                    raise RuntimeError(
                        f"{label}: {case_name} returned invalid {metric_name}: {sampled_metrics!r}"
                    )

            active = manager.status()
            if not active.get("running") or not active.get("ready") or active.get("active_model") != model_id:
                raise RuntimeError(
                    f"{label}: native runtime became unhealthy after {case_name}: {active!r}"
                )
            if active.get("load_config", {}).get("execution_backend") != "native_q4":
                raise RuntimeError(
                    f"{label}: native Q4 route changed during {case_name}: {active!r}"
                )

            outputs.append(sampled_output)
            metrics = sampled_metrics
            print(
                f"PASS: {label} {case_name}: temperature={temperature}, top_p={top_p}, "
                f"top_k={top_k}, max_output_tokens={max_output_tokens}, elapsed={sampled_elapsed:.3f}s, "
                f"output={sampled_output[:500]!r}, metrics={sampled_metrics!r}",
                flush=True,
            )

    unloaded = client.post(
        "/api/models/unload",
        headers=headers,
        json={"instance_id": model_id},
    )
    if unloaded.status_code != 200:
        raise RuntimeError(
            f"{label}: unload route failed: HTTP {unloaded.status_code}; body={unloaded.text[:2000]!r}"
        )
    if manager.status().get("running"):
        raise RuntimeError(f"{label}: runtime manager still reports a process after HTTP unload.")

    print(
        f"PASS: {label}: load={load_result.get('load_time_seconds')}s, "
        f"chat_runs={len(outputs)}, total_chat_elapsed={chat_elapsed:.3f}s, "
        f"last_output={outputs[-1]!r}",
        flush=True,
    )
    return {
        "load": load_result,
        "load_elapsed_seconds": load_elapsed,
        "chat_elapsed_seconds": chat_elapsed,
        "chat_runs": len(outputs),
        "outputs": outputs,
        "text": outputs[-1],
        "metrics": metrics,
    }


def install_and_select_through_workspace_api(
    native: NativeInferenceRuntimeManager,
    llama: LlamaCppRuntimeManager,
    archive: Path,
    native_model_id: str,
    fallback_model_id: str,
    context_length: int,
    max_output_tokens: int,
) -> dict[str, Any]:
    """Import and exercise all Workspace model routes through the actual HTTP API."""
    previous_native = workspace_api.native_inference_runtime_manager
    previous_llama = workspace_api.llama_runtime_manager
    previous_coordinator = workspace_api.runtime_lifecycle_coordinator
    workspace_api.native_inference_runtime_manager = native
    workspace_api.llama_runtime_manager = llama
    workspace_api.runtime_lifecycle_coordinator = RuntimeLifecycleCoordinator(native, llama)
    origin = "http://tauri.localhost"
    headers = {"Origin": origin}
    client = TestClient(
        workspace_api.app,
        base_url="http://127.0.0.1:8000",
        raise_server_exceptions=False,
    )
    try:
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
                "Workspace desktop-origin CORS preflight failed: "
                f"HTTP {preflight.status_code}; allow-origin={preflight.headers.get('access-control-allow-origin')!r}"
            )

        imported = client.post(
            "/api/runtime/native/install",
            headers=headers,
            json={"path": str(archive)},
        )
        if imported.status_code != 200:
            raise RuntimeError(
                "Workspace custom-package HTTP import failed: "
                f"HTTP {imported.status_code}; body={imported.text[:3000]!r}"
            )
        payload = imported.json()
        installed = payload.get("runtime") if isinstance(payload, dict) else None
        if not isinstance(installed, dict) or not installed.get("installed"):
            raise RuntimeError(f"Workspace import returned an invalid runtime result: {payload!r}")
        if installed.get("engine_id") != "new1" or installed.get("runtime_protocol") != "workspace_runtime_v1":
            raise RuntimeError(f"Workspace imported an unexpected package: {installed!r}")
        native_status = native.status()
        native_capabilities = native_status.get("capabilities", {})
        native_chat_options = native_capabilities.get("chat_options", [])
        missing_options = {
            "max_output_tokens", "presence_penalty"
        }.difference(native_chat_options if isinstance(native_chat_options, list) else [])
        if missing_options:
            raise RuntimeError(
                "The imported NEW_1 package is missing advertised chat options: "
                f"{sorted(missing_options)!r}; capabilities={native_capabilities!r}"
            )

        selected = client.post(
            "/api/runtime/provider",
            headers=headers,
            json={"provider": "native_inference"},
        )
        if selected.status_code != 200 or native.selected_provider != "native_inference":
            raise RuntimeError(
                f"Workspace could not select NEW_1: HTTP {selected.status_code}; body={selected.text[:2000]!r}"
            )

        native_result = exercise_workspace_model_api(
            client, native, native_model_id, context_length, max_output_tokens,
            expected_backend="native_q4",
            label="NEW_1 native Qwen3.5 0.8B Q4",
            chat_repetitions=4,
        )
        fallback_result = exercise_workspace_model_api(
            client, native, fallback_model_id, context_length, max_output_tokens,
            expected_backend="llama.cpp",
            label="NEW_1 general llama.cpp Qwen3.5 4B fallback",
            chat_repetitions=2,
        )

        selected = client.post(
            "/api/runtime/provider",
            headers=headers,
            json={"provider": "llama_cpp"},
        )
        if selected.status_code != 200 or native.selected_provider != "llama_cpp":
            raise RuntimeError(
                f"Workspace could not restore bundled llama.cpp: "
                f"HTTP {selected.status_code}; body={selected.text[:2000]!r}"
            )
        default_result = exercise_workspace_model_api(
            client, llama, native_model_id, context_length, max_output_tokens,
            expected_backend=None,
            label="Workspace default bundled llama.cpp",
            chat_repetitions=2,
        )
        return {
            "installed": installed,
            "native": native_result,
            "fallback": fallback_result,
            "default": default_result,
        }
    finally:
        client.close()
        workspace_api.native_inference_runtime_manager = previous_native
        workspace_api.llama_runtime_manager = previous_llama
        workspace_api.runtime_lifecycle_coordinator = previous_coordinator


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
    parser.add_argument("--max-output-tokens", type=int, default=2048)
    parser.add_argument("--expected-model-sha256", default=EXPECTED_MODEL_SHA256)
    parser.add_argument("--fallback-model-path", required=True, type=Path)
    parser.add_argument("--fallback-expected-model-sha256", default=EXPECTED_FALLBACK_MODEL_SHA256)
    args = parser.parse_args()

    archive = args.archive.expanduser().resolve(strict=True)
    model_path = args.model_path.expanduser().resolve(strict=True)
    fallback_model_path = args.fallback_model_path.expanduser().resolve(strict=True)
    bundled_runtime_dir = args.bundled_runtime_dir.expanduser().resolve(strict=True)

    if not archive.is_file() or archive.suffix.casefold() != ".zip":
        raise SystemExit("A NEW_1 Workspace runtime ZIP is required.")
    if not model_path.is_file() or model_path.suffix.casefold() != ".gguf":
        raise SystemExit("A complete Qwen3.5 GGUF model file is required.")
    if not fallback_model_path.is_file() or fallback_model_path.suffix.casefold() != ".gguf":
        raise SystemExit("A complete Qwen3.5 4B fallback GGUF model file is required.")
    if fallback_model_path.parent != model_path.parent:
        raise SystemExit("Both verified GGUF models must be in the same Workspace model directory.")
    if not bundled_runtime_dir.is_dir():
        raise SystemExit("The app's bundled llama.cpp runtime directory is missing.")
    if not 256 <= args.context_length <= 32768:
        raise SystemExit("Context length must be between 256 and 32768.")
    if not 1 <= args.max_output_tokens <= 32768:
        raise SystemExit("Maximum output tokens must be between 1 and 32,768.")

    if sha256_file(model_path) != args.expected_model_sha256:
        raise SystemExit("The selected Qwen3.5 GGUF failed its pinned SHA-256 check.")
    with model_path.open("rb") as source:
        if source.read(4) != b"GGUF":
            raise SystemExit("The selected Qwen3.5 model is not a valid GGUF file.")
    if sha256_file(fallback_model_path) != args.fallback_expected_model_sha256:
        raise SystemExit("The selected Qwen3.5 4B fallback GGUF failed its pinned SHA-256 check.")
    with fallback_model_path.open("rb") as source:
        if source.read(4) != b"GGUF":
            raise SystemExit("The selected Qwen3.5 4B fallback model is not a valid GGUF file.")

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
            llama.set_models_directory(model_path.parent)
            resolved_model = llama.resolve_model(model_id)
            resolved_fallback_model = llama.resolve_model(fallback_model_path.name)
            if resolved_model != model_path or resolved_fallback_model != fallback_model_path:
                raise RuntimeError("Workspace did not resolve both exact verified GGUFs from the shared model directory.")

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

            api_results = install_and_select_through_workspace_api(
                native,
                llama,
                archive,
                model_id,
                fallback_model_path.name,
                args.context_length,
                args.max_output_tokens,
            )
            native_result = api_results["native"]
            print(
                "PASS: Workspace's actual HTTP importer, provider selector, model validator, model loader, "
                "chat-stream route, unload route, general 4B llama.cpp fallback, and default llama.cpp route "
                "all completed with real GGUF files."
            )
            print(
                "NEW1_NATIVE_Q4_CPU_VIA_WORKSPACE_API: "
                f"load_seconds={native_result['load'].get('load_time_seconds')}; "
                f"chat_seconds={native_result['chat_elapsed_seconds']:.3f}; "
                f"response={native_result['text']!r}; metrics={native_result['metrics']!r}"
            )
            print(
                "NEW1_GENERAL_GGUF_FALLBACK: "
                f"response={api_results['fallback']['text']!r}; "
                f"load={api_results['fallback']['load'].get('load_time_seconds')}s"
            )
            print(
                "WORKSPACE_DEFAULT_LLAMA_CPP: "
                f"response={api_results['default']['text']!r}; "
                f"load={api_results['default']['load'].get('load_time_seconds')}s"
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
