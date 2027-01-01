"""Exercise a real NEW_1 GGUF through the frozen Workspace app and chat UI."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

MODEL_SETTINGS_KEY = "workspace.modelSettings.v1"


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def response_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
        detail = payload.get("detail", payload.get("message", payload)) if isinstance(payload, dict) else payload
        rendered = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
    except ValueError:
        rendered = response.text[:2000]
    return f"HTTP {response.status_code}: {rendered}"


def json_request(client: httpx.Client, method: str, path: str, payload: dict[str, Any] | None = None,
                 *, timeout: float = 60.0) -> dict[str, Any]:
    response = client.request(method, path, json=payload, timeout=timeout)
    if response.is_error:
        raise RuntimeError(f"{method} {path} failed: {response_detail(response)}")
    try:
        result = response.json()
    except ValueError as error:
        raise RuntimeError(f"{method} {path} returned invalid JSON.") from error
    require(isinstance(result, dict), f"{method} {path} did not return a JSON object.")
    return result


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def wait_for_backend(client: httpx.Client, process: subprocess.Popen[bytes] | None) -> None:
    deadline = time.monotonic() + 90
    last_error = "No response from Workspace backend."
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise RuntimeError(f"Workspace backend exited early with code {process.returncode}.")
        try:
            health = json_request(client, "GET", "/api/health", timeout=3)
            require(health.get("application") == "Local AI Workspace API",
                    "Port 8000 is not serving Local AI Workspace.")
            return
        except Exception as error:
            last_error = str(error)
            time.sleep(0.5)
    raise RuntimeError(f"Workspace backend did not become ready: {last_error}")


def stream_workspace_chat(client: httpx.Client, model_id: str) -> tuple[str, dict[str, Any]]:
    payload = {
        "model": model_id,
        "messages": [{"role": "user", "content": "In one short sentence, explain what a local inference engine does."}],
        "temperature": 0.1,
        "top_p": 0.9,
        "top_k": 20,
        "max_output_tokens": 48,
        "thinking_mode": "off",
    }
    answer_parts: list[str] = []
    metrics: dict[str, Any] = {}
    errors: list[str] = []
    timeout = httpx.Timeout(connect=20, read=300, write=60, pool=20)
    with client.stream("POST", "/api/chat/stream", json=payload, timeout=timeout) as response:
        if response.is_error:
            raise RuntimeError(f"Workspace chat request failed: {response_detail(response)}")
        for line in response.iter_lines():
            if not line.startswith("data:"):
                continue
            encoded = line.partition(":")[2].strip()
            if not encoded or encoded == "[DONE]":
                continue
            try:
                event = json.loads(encoded)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind in {"delta", "replace"} and isinstance(event.get("content"), str):
                if kind == "replace":
                    answer_parts = [event["content"]]
                else:
                    answer_parts.append(event["content"])
            elif kind == "error":
                errors.append(str(event.get("message") or "Workspace reported a chat error."))
            elif kind == "metrics" and isinstance(event.get("metrics"), dict):
                metrics = event["metrics"]
            elif kind == "done" and event.get("error"):
                errors.append(str(event["error"]))

    answer = "".join(answer_parts).strip()
    require(not errors, "Workspace chat returned an error: " + " | ".join(errors))
    require(len(answer) >= 8, f"Workspace chat did not produce visible answer text: {answer!r}")
    require(metrics.get("runtime_api") == "workspace_runtime_v1",
            f"Chat used the wrong provider adapter: {metrics.get('runtime_api')!r}")
    return answer, metrics


async def stream_desktop_chat(model_id: str, cdp_url: str) -> str:
    try:
        from playwright.async_api import async_playwright
    except ImportError as error:
        raise RuntimeError("The desktop UI acceptance test requires Playwright.") from error

    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.connect_over_cdp(cdp_url, timeout=20_000)
        except Exception as error:
            raise RuntimeError(f"Could not attach to Workspace WebView2 at {cdp_url}: {error}") from error

        page = None
        for context in browser.contexts:
            for candidate in context.pages:
                try:
                    if await candidate.locator('[data-testid="chat-input"]').count():
                        page = candidate
                        break
                except Exception:
                    continue
            if page is not None:
                break
        require(page is not None, "The running desktop did not expose its chat page through WebView2 remote debugging.")

        settings = {
            "__schemaVersion": 4,
            model_id: {
                "contextLength": "2048",
                "reasoningBudget": "0",
                "concurrentPredictions": "1",
                "batchSize": "256",
                "ubatchSize": "64",
                "maxOutputTokens": "48",
                "thinkingMode": "off",
                "temperature": "0.1",
                "topP": "0.9",
                "topK": "20",
                "minP": "0",
                "repeatPenalty": "1.0",
            },
        }
        await page.evaluate(
            "({key, value}) => window.localStorage.setItem(key, JSON.stringify(value))",
            {"key": MODEL_SETTINGS_KEY, "value": settings},
        )
        await page.reload(wait_until="domcontentloaded", timeout=60_000)
        input_box = page.locator('[data-testid="chat-input"]')
        await input_box.wait_for(state="visible", timeout=60_000)
        await page.wait_for_function(
            "() => { const input = document.querySelector('[data-testid=chat-input]'); return !!input && !input.disabled; }",
            timeout=60_000,
        )
        await input_box.fill("In one short sentence, explain why this chat is running locally.")
        await page.locator('[data-testid="chat-send"]').click(timeout=15_000)
        answer = page.locator('[data-testid="assistant-message"] .message-content').last
        await answer.wait_for(state="visible", timeout=300_000)
        await page.locator('[data-testid="chat-send"]').wait_for(state="visible", timeout=300_000)
        visible_answer = (await answer.inner_text()).strip()
        require(len(visible_answer) >= 8, f"The desktop did not render a visible answer: {visible_answer!r}")
        return visible_answer


def start_backend(backend_directory: Path, data_root: Path, log_path: Path) -> subprocess.Popen[bytes]:
    entry = backend_directory / "desktop_server.py"
    require(entry.is_file(), f"Workspace backend entry point is missing: {entry}")
    data_root.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["LOCALAPPDATA"] = str(data_root.resolve())
    log_handle = log_path.open("wb")
    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
    process = subprocess.Popen(
        [sys.executable, str(entry)],
        cwd=str(backend_directory),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        creationflags=creationflags,
    )
    process._workspace_log_handle = log_handle  # type: ignore[attr-defined]
    return process


def stop_backend(process: subprocess.Popen[bytes]) -> None:
    try:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
    finally:
        handle = getattr(process, "_workspace_log_handle", None)
        if handle is not None:
            handle.close()


def run_acceptance(args: argparse.Namespace) -> None:
    runtime_zip = args.runtime_zip.resolve(strict=True)
    model_path = args.model_file.resolve(strict=True)
    require(runtime_zip.is_file() and runtime_zip.suffix.casefold() == ".zip",
            "The NEW_1 Code ZIP is missing or invalid.")
    require(model_path.is_file() and model_path.suffix.casefold() == ".gguf",
            "The real Qwen GGUF acceptance model is missing or invalid.")
    actual_hash = sha256_file(model_path)
    require(actual_hash == args.model_sha256.casefold(),
            f"The GGUF fixture SHA-256 is incorrect: {actual_hash}")
    print(f"PASS: verified real GGUF fixture SHA-256 ({actual_hash})", flush=True)

    backend_process: subprocess.Popen[bytes] | None = None
    if args.start_backend_from is not None:
        require(args.data_root is not None, "--data-root is required with --start-backend-from.")
        backend_process = start_backend(
            args.start_backend_from.resolve(strict=True),
            args.data_root.resolve(),
            args.backend_log.resolve(),
        )

    timeout = httpx.Timeout(connect=20, read=900, write=900, pool=30)
    client = httpx.Client(base_url=args.base_url.rstrip("/"), timeout=timeout, trust_env=False)
    model_id: str | None = None
    load_attempted = False
    try:
        wait_for_backend(client, backend_process)
        before = json_request(client, "GET", "/api/status")
        require(before.get("runtime_provider") == "native_inference",
                f"Workspace did not default to custom inference: {before.get('runtime_provider')!r}")
        print("PASS: Workspace backend is live and custom inference is selected", flush=True)

        imported_runtime = json_request(client, "POST", "/api/runtime/native/install",
                                        {"path": str(runtime_zip)})
        runtime = imported_runtime.get("runtime", {})
        require(runtime.get("installed") is True and runtime.get("engine_id") == "new1",
                "Workspace did not install the NEW_1 repository Code ZIP.")
        print(f"PASS: Workspace imported NEW_1 Code ZIP version {runtime.get('runtime_version')}", flush=True)

        selected = json_request(client, "POST", "/api/runtime/provider",
                                {"provider": "native_inference"})
        require(selected.get("provider") == "native_inference",
                "Workspace did not select the imported NEW_1 engine.")

        with model_path.open("rb") as source:
            response = client.post(
                "/api/models/import",
                files={"file": (model_path.name, source, "application/octet-stream")},
                timeout=httpx.Timeout(connect=20, read=900, write=900, pool=30),
            )
        if response.is_error:
            raise RuntimeError(f"Workspace could not import the real GGUF: {response_detail(response)}")
        model_record = response.json().get("model")
        require(isinstance(model_record, dict), "Workspace returned no imported model record.")
        model_id = model_record.get("id")
        require(isinstance(model_id, str) and model_id.endswith(".gguf"),
                "Workspace returned an invalid imported model ID.")
        print(f"PASS: Workspace imported the real GGUF model ({model_id})", flush=True)

        status = json_request(client, "GET", "/api/status")
        providers = status.get("runtime_providers", {})
        require(providers.get("native_inference", {}).get("installed") is True,
                "Workspace no longer reports NEW_1 as installed.")
        require(providers.get("llama_cpp", {}).get("running") is False,
                "llama.cpp started while NEW_1 was selected.")

        validation = json_request(client, "POST", "/api/models/validate", {
            "model": model_id, "context_length": args.context_length, "reasoning_budget": -1,
        })
        require(validation.get("success") is True
                and validation.get("validation", {}).get("engine_id") == "new1",
                "Workspace's real GGUF model preflight did not accept NEW_1.")
        print("PASS: Workspace validated the imported GGUF against NEW_1", flush=True)

        load_attempted = True
        loaded = json_request(client, "POST", "/api/models/load", {
            "model": model_id, "context_length": args.context_length, "reasoning_budget": -1,
        }, timeout=900)
        require(loaded.get("success") is True, "Workspace did not finish loading the real model.")
        status = json_request(client, "GET", "/api/status")
        providers = status.get("runtime_providers", {})
        native = providers.get("native_inference", {})
        require(status.get("connected") is True, "Workspace did not report the loaded model connected.")
        require(status.get("api_mode") == "workspace_runtime_v1",
                f"Workspace chose the wrong runtime adapter: {status.get('api_mode')!r}")
        require(native.get("running") is True and native.get("ready") is True,
                "Workspace did not report NEW_1 ready after the real model load.")
        require(status.get("runtime", {}).get("active_model") == model_id,
                "Workspace is not managing the expected loaded GGUF.")
        require(providers.get("llama_cpp", {}).get("running") is False,
                "llama.cpp unexpectedly started while loading NEW_1.")
        load_time = loaded.get("result", {}).get("load_time_seconds")
        print(f"PASS: Workspace loaded the model through NEW_1 (load time {load_time}s)", flush=True)

        answer, metrics = stream_workspace_chat(client, model_id)
        print("PASS: Workspace's provider adapter completed a real streaming chat through NEW_1", flush=True)
        print(f"WORKSPACE API ANSWER: {answer}", flush=True)
        print("WORKSPACE CHAT METRICS: " + json.dumps({
            "runtime_api": metrics.get("runtime_api"),
            "input_tokens": metrics.get("input_tokens"),
            "output_tokens": metrics.get("total_output_tokens"),
            "tokens_per_second": metrics.get("tokens_per_second"),
        }, ensure_ascii=False), flush=True)

        if args.ui:
            visible_answer = asyncio.run(stream_desktop_chat(model_id, args.cdp_url))
            print("PASS: the installed Workspace desktop chat UI rendered a real NEW_1 answer", flush=True)
            print(f"WORKSPACE DESKTOP ANSWER: {visible_answer}", flush=True)
    finally:
        if load_attempted and model_id is not None:
            try:
                json_request(client, "POST", "/api/models/unload", {"instance_id": model_id}, timeout=120)
            except Exception:
                try:
                    json_request(client, "POST", "/api/runtime/stop", {}, timeout=120)
                except Exception:
                    pass
        try:
            final_status = json_request(client, "GET", "/api/status", timeout=30)
            providers = final_status.get("runtime_providers", {})
            require(providers.get("native_inference", {}).get("running") is False,
                    "NEW_1 remained running after acceptance cleanup.")
            require(providers.get("llama_cpp", {}).get("running") is False,
                    "llama.cpp was running after acceptance cleanup.")
            print("PASS: NEW_1 stopped cleanly; no llama.cpp fallback was left running", flush=True)
        finally:
            client.close()
            if backend_process is not None:
                stop_backend(backend_process)

    print("WORKSPACE PRODUCT ACCEPTANCE: PASSED", flush=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Prove a real NEW_1 model can be imported, loaded, and used through Workspace."
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--runtime-zip", type=Path, required=True)
    parser.add_argument("--model-file", type=Path, required=True)
    parser.add_argument("--model-sha256", required=True)
    parser.add_argument("--context-length", type=int, default=2048)
    parser.add_argument("--ui", action="store_true")
    parser.add_argument("--cdp-url", default="http://127.0.0.1:9222")
    parser.add_argument("--start-backend-from", type=Path)
    parser.add_argument("--data-root", type=Path)
    parser.add_argument("--backend-log", type=Path, default=Path("workspace-backend-acceptance.log"))
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        run_acceptance(args)
    except Exception as error:
        print(f"WORKSPACE PRODUCT ACCEPTANCE: FAILED: {error}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
