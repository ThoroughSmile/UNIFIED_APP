from __future__ import annotations

import argparse
import hashlib
import time
from pathlib import Path
from typing import Any

import httpx

from validate_runtime_package import _configure_console_encoding, exercise_workspace_model_api

_configure_console_encoding()


EXPECTED_MODEL_SHA256 = "fb044e93939a70469c905781334f5de1e6c8b608ced6cbc8c9249bd4127d9526"
EXPECTED_FALLBACK_MODEL_SHA256 = "25082a7dd3776cc3c741c6347d3bd04523f05796607b3fbc32fa3a25dfa1418c"
DESKTOP_ORIGIN = "http://tauri.localhost"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def require_ok(response: httpx.Response, label: str) -> dict[str, Any]:
    if response.status_code != 200:
        raise RuntimeError(
            f"{label} failed: HTTP {response.status_code}; body={response.text[:3000]!r}"
        )
    try:
        payload = response.json()
    except ValueError as error:
        raise RuntimeError(f"{label} returned invalid JSON: {response.text[:1000]!r}") from error
    if not isinstance(payload, dict):
        raise RuntimeError(f"{label} returned an unexpected response: {payload!r}")
    return payload


class LiveRuntimeStatus:
    """Read runtime state from the packaged sidecar rather than test-process objects."""

    def __init__(self, client: httpx.Client):
        self.client = client

    def status(self) -> dict[str, Any]:
        return require_ok(
            self.client.get("/api/runtime/lifecycle"),
            "Live runtime lifecycle query",
        )


def exercise_rendered_desktop_chat(debug_url: str, model_id: str, client: httpx.Client) -> dict[str, Any]:
    """Drive the actual Tauri WebView2 through CDP and assert answer text renders in React."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as error:
        raise RuntimeError(
            "The rendered-chat acceptance requires the build-only Playwright dependency."
        ) from error

    prompt = "Reply with exactly this token and no other text: WORKSPACE_RENDERED_CHAT_OK"
    page_errors: list[str] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(debug_url, timeout=30_000)
        try:
            pages = [
                page
                for context in browser.contexts
                for page in context.pages
            ]
            page = next(
                (
                    item for item in pages
                    if item.url.startswith("http://tauri.localhost")
                    or item.url.startswith("tauri://localhost")
                ),
                None,
            )
            if page is None:
                raise RuntimeError(
                    "The WebView2 debugging endpoint did not expose the Local AI Workspace Tauri window. "
                    f"Observed pages={[item.url for item in pages]!r}."
                )
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.reload(wait_until="domcontentloaded", timeout=45_000)
            page.wait_for_selector('[data-testid="chat-composer"]', state="visible", timeout=60_000)
            model_select = page.locator("#chat-model")
            page.wait_for_function(
                "(modelId) => { const select = document.querySelector('#chat-model'); "
                "return !!select && Array.from(select.options).some((option) => option.value === modelId); }",
                arg=model_id,
                timeout=60_000,
            )

            # Observe download/startup progress in the actual chat surface.
            page.evaluate(
                """() => {
                  window.__workspaceLoadStatusMessages = [];
                  const collect = () => {
                    for (const node of document.querySelectorAll(
                      '[data-testid="workspace-status-message"]'
                    )) {
                      const message = (node.textContent || "").trim();
                      if (message) window.__workspaceLoadStatusMessages.push(message);
                    }
                  };
                  collect();
                  window.__workspaceLoadStatusObserver = new MutationObserver(collect);
                  window.__workspaceLoadStatusObserver.observe(document.body, {
                    childList: true, subtree: true, characterData: true
                  });
                }"""
            )

            # Use the same visible model selector the user uses. This must load
            # the GGUF through the UI's real model-load workflow.
            model_select.select_option(value=model_id, timeout=30_000)

            # The selection starts an asynchronous load. Require a visible
            # loading stage; input enabled/disabled alone is not authoritative.
            page.wait_for_function(
                """() => Array.from(document.querySelectorAll(
                  '[data-testid="workspace-status-message"]'
                )).some((node) => /preparing model|checking cached assets|downloading model assets/i
                  .test(node.textContent || ""))""",
                timeout=30_000,
            )

            # Confirm readiness independently from the running sidecar. The
            # lifecycle endpoint is nonblocking during startup.
            ready_deadline = time.monotonic() + 180.0
            latest_status: dict[str, Any] = {}
            while time.monotonic() < ready_deadline:
                status_response = client.get(
                    "/api/status",
                    headers={"Origin": DESKTOP_ORIGIN},
                )
                if status_response.status_code == 200:
                    payload = status_response.json()
                    if isinstance(payload, dict):
                        latest_status = payload
                        runtime = payload.get("runtime") if isinstance(payload.get("runtime"), dict) else {}
                        if (
                            payload.get("runtime_provider") == "native_inference"
                            and payload.get("connected") is True
                            and runtime.get("ready") is True
                            and runtime.get("active_model") == model_id
                        ):
                            break
                time.sleep(0.5)
            else:
                raise RuntimeError(
                    "The native model selected through the Tauri UI did not become ready within "
                    "180 seconds. "
                    f"Latest sidecar status={latest_status!r}; UI status messages="
                    f"{page.evaluate('window.__workspaceLoadStatusMessages || []')!r}."
                )

            # The composer stays disabled through the complete React model
            # switch, including the sidecar load, connection refresh and busy-state
            # cleanup. The independent sidecar-ready check above must also pass.
            page.wait_for_function(
                """() => {
                  const input = document.querySelector('[data-testid="chat-input"]');
                  return !!input && !input.disabled;
                }""",
                timeout=30_000,
            )

            load_status_messages = page.evaluate(
                "window.__workspaceLoadStatusMessages || []"
            )
            download_messages = [
                message for message in load_status_messages
                if "downloading model assets" in message.casefold()
            ]
            if not download_messages:
                raise RuntimeError(
                    "The actual chat UI did not display the native model asset download stage. "
                    f"Observed status messages={load_status_messages!r}."
                )

            assistant_messages = page.locator('[data-testid="assistant-message"]')
            previous_count = assistant_messages.count()
            page.evaluate(
                """() => {
                  const root = document.querySelector(".chat-area");
                  if (!root) throw new Error("The rendered chat area is missing.");
                  window.__workspaceAssistantMutations = 0;
                  window.__workspaceAssistantObserver = new MutationObserver(() => {
                    const nodes = document.querySelectorAll(
                      '[data-testid="assistant-message"] .message-content'
                    );
                    if (Array.from(nodes).some((node) => node.textContent.trim().length > 0)) {
                      window.__workspaceAssistantMutations += 1;
                    }
                  });
                  window.__workspaceAssistantObserver.observe(root, {
                    childList: true, subtree: true, characterData: true
                  });
                }"""
            )
            chat_input = page.locator('[data-testid="chat-input"]')
            chat_input.fill(prompt)
            page.wait_for_function(
                """() => {
                  const send = document.querySelector('[data-testid="chat-send"]');
                  return !!send && !send.disabled;
                }""",
                timeout=10_000,
            )
            page.locator('[data-testid="chat-send"]').click()

            page.wait_for_function(
                """(previousCount) => {
                  const nodes = Array.from(document.querySelectorAll(
                    '[data-testid="assistant-message"] .message-content'
                  ));
                  return nodes.length > previousCount
                    && nodes[nodes.length - 1].textContent.trim().length > 0;
                }""",
                arg=previous_count,
                timeout=90_000,
            )
            # The first DOM mutation is only the first streamed fragment.
            # Wait until App.jsx has consumed the terminal event, saved the
            # assistant response, and released chatSending before reading it.
            page.wait_for_function(
                """() => {
                  const input = document.querySelector('[data-testid="chat-input"]');
                  return !!input && !input.disabled;
                }""",
                timeout=90_000,
            )
            answers = page.locator('[data-testid="assistant-message"] .message-content')
            answer = answers.last.inner_text().strip()
            if "WORKSPACE_RENDERED_CHAT_OK" not in answer.upper():
                raise RuntimeError(
                    "The Tauri chat window rendered an answer, but it did not complete the unique UI test prompt. "
                    f"Rendered answer={answer[:1200]!r}."
                )
            mutation_count = int(page.evaluate("window.__workspaceAssistantMutations || 0"))
            if mutation_count < 1:
                raise RuntimeError(
                    "The assistant answer was not observed mutating in the rendered chat DOM."
                )
            if page_errors:
                raise RuntimeError(
                    "The Tauri WebView reported uncaught frontend errors during rendered chat: "
                    + "; ".join(page_errors[:5])
                )
            page.evaluate(
                "() => window.__workspaceAssistantObserver?.disconnect()"
            )
            page.evaluate(
                "() => window.__workspaceLoadStatusObserver?.disconnect()"
            )
            print(
                "PASS: actual Tauri WebView2 chat UI displayed native asset-download progress, "
                "selected the model, submitted a prompt, and rendered assistant text "
                f"({mutation_count} observed DOM updates): {answer!r}",
                flush=True,
            )
            return {
                "model_id": model_id,
                "answer": answer,
                "assistant_dom_mutations": mutation_count,
                "load_status_messages": load_status_messages,
                "download_status_messages": download_messages,
                "page_url": page.url,
            }
        finally:
            # Disconnecting from CDP must not close the desktop application.
            browser.close()


def run_acceptance(args: argparse.Namespace) -> None:
    archive = args.archive.expanduser().resolve(strict=True)
    model_path = args.model_path.expanduser().resolve(strict=True)
    fallback_model_path = args.fallback_model_path.expanduser().resolve(strict=True)

    for path, label in (
        (archive, "NEW_1 Workspace package"),
        (model_path, "Qwen3.5 0.8B GGUF"),
        (fallback_model_path, "Qwen3.5 4B GGUF"),
    ):
        if not path.is_file():
            raise SystemExit(f"{label} is not a file: {path}")
    if archive.suffix.casefold() != ".zip":
        raise SystemExit("The NEW_1 runtime package must be a ZIP file.")
    if model_path.suffix.casefold() != ".gguf" or fallback_model_path.suffix.casefold() != ".gguf":
        raise SystemExit("Both model files must use the GGUF format.")
    if model_path.parent != fallback_model_path.parent:
        raise SystemExit("The two verified models must be stored in the same test model directory.")
    if sha256_file(model_path) != args.expected_model_sha256:
        raise SystemExit("The Qwen3.5 0.8B GGUF failed its pinned SHA-256 check.")
    if sha256_file(fallback_model_path) != args.fallback_expected_model_sha256:
        raise SystemExit("The Qwen3.5 4B GGUF failed its pinned SHA-256 check.")
    for path in (model_path, fallback_model_path):
        with path.open("rb") as source:
            if source.read(4) != b"GGUF":
                raise SystemExit(f"The selected model is not a valid GGUF file: {path.name}")
    if not 256 <= args.context_length <= 32768:
        raise SystemExit("Context length must be between 256 and 32,768 tokens.")
    if not 1 <= args.max_output_tokens <= 32768:
        raise SystemExit("Maximum output tokens must be between 1 and 32,768.")

    timeout = httpx.Timeout(connect=15.0, read=900.0, write=900.0, pool=30.0)
    with httpx.Client(
        base_url=args.base_url.rstrip("/"),
        timeout=timeout,
        trust_env=False,
        headers={"Origin": DESKTOP_ORIGIN},
    ) as client:
        health = require_ok(client.get("/api/health"), "Packaged desktop backend health check")
        if health.get("application") != "Local AI Workspace API":
            raise RuntimeError(f"Unexpected backend application identity: {health!r}")

        snapshot = require_ok(client.get("/api/status"), "Initial Workspace status")
        if snapshot.get("runtime_provider") != "llama_cpp":
            raise RuntimeError(
                "A fresh desktop profile did not start with the bundled llama.cpp provider: "
                f"{snapshot.get('runtime_provider')!r}"
            )

        model_directory = require_ok(
            client.post("/api/models/directory", json={"path": str(model_path.parent)}),
            "Set isolated test model directory",
        )
        if model_directory.get("success") is not True:
            raise RuntimeError(f"Workspace rejected the test model directory: {model_directory!r}")

        snapshot = require_ok(client.get("/api/status"), "Workspace model inventory")
        available_ids = {
            str(item.get("id"))
            for item in snapshot.get("models", [])
            if isinstance(item, dict)
        }
        required_ids = {model_path.name, fallback_model_path.name}
        if not required_ids.issubset(available_ids):
            raise RuntimeError(
                "The live Workspace sidecar did not discover both verified GGUF files. "
                f"Missing={sorted(required_ids - available_ids)!r}; available={sorted(available_ids)!r}"
            )
        print(
            "PASS: live desktop sidecar discovered both verified GGUF models in its configured model folder.",
            flush=True,
        )

        preflight = client.options(
            "/api/runtime/native/install",
            headers={
                "Origin": DESKTOP_ORIGIN,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        if (
            preflight.status_code != 200
            or preflight.headers.get("access-control-allow-origin") != DESKTOP_ORIGIN
        ):
            raise RuntimeError(
                "Tauri desktop-origin CORS preflight failed against the live sidecar: "
                f"HTTP {preflight.status_code}; allow-origin="
                f"{preflight.headers.get('access-control-allow-origin')!r}"
            )

        installed = require_ok(
            client.post("/api/runtime/native/install", json={"path": str(archive)}),
            "Import NEW_1 ZIP through the live packaged Workspace sidecar",
        )
        runtime = installed.get("runtime")
        if (
            installed.get("success") is not True
            or not isinstance(runtime, dict)
            or runtime.get("installed") is not True
            or runtime.get("engine_id") != "new1"
            or runtime.get("runtime_protocol") != "workspace_runtime_v1"
        ):
            raise RuntimeError(f"Live sidecar returned an invalid NEW_1 installation result: {installed!r}")
        print("PASS: NEW_1 ZIP imported by the packaged desktop's live backend process.", flush=True)

        selected = require_ok(
            client.post("/api/runtime/provider", json={"provider": "native_inference"}),
            "Select NEW_1 through the live sidecar",
        )
        if selected.get("provider") != "native_inference":
            raise RuntimeError(f"Live sidecar did not select NEW_1: {selected!r}")

        if not args.ui_debug_url:
            raise RuntimeError(
                "Rendered chat UI acceptance was not enabled; the actual Tauri WebView2 cannot be skipped."
            )
        # First NEW_1 load must happen through the visible chat UI with a
        # fresh isolated desktop profile. This exercises cold asset download.
        ui_result = exercise_rendered_desktop_chat(args.ui_debug_url, model_path.name, client)
        cold_snapshot = require_ok(client.get("/api/status"), "Workspace status after cold native UI load")
        if cold_snapshot.get("runtime_provider") != "native_inference" or not cold_snapshot.get("connected"):
            raise RuntimeError(
                "The model selected through the Tauri UI did not remain loaded in NEW_1: "
                f"{cold_snapshot!r}"
            )
        cold_runtime = cold_snapshot.get("runtime") if isinstance(cold_snapshot.get("runtime"), dict) else {}
        cold_load_ms = cold_runtime.get("model_load_time_ms")
        if not isinstance(cold_load_ms, (int, float)) or cold_load_ms <= 0 or cold_load_ms > 180_000:
            raise RuntimeError(
                "The initial native load including first-use assets exceeded the 180-second limit "
                f"or had no valid timer: {cold_load_ms!r}; runtime={cold_runtime!r}"
            )
        cold_model = next(
            (item for item in cold_snapshot.get("models", [])
             if isinstance(item, dict) and item.get("id") == model_path.name),
            None,
        )
        cold_instances = cold_model.get("loaded_instances", []) if isinstance(cold_model, dict) else []
        if not cold_instances or not cold_instances[0].get("id"):
            raise RuntimeError("Workspace could not identify the model instance loaded through the chat UI.")
        unloaded_cold = client.post(
            "/api/models/unload",
            headers={"Origin": DESKTOP_ORIGIN},
            json={"instance_id": cold_instances[0]["id"]},
        )
        if unloaded_cold.status_code != 200:
            raise RuntimeError(
                "Could not unload the model after cold UI acceptance: "
                f"HTTP {unloaded_cold.status_code}; body={unloaded_cold.text[:2000]!r}"
            )
        after_cold_unload = require_ok(client.get("/api/status"), "Runtime state after cold UI unload")
        if after_cold_unload.get("connected"):
            raise RuntimeError("NEW_1 remained active after the cold UI model was unloaded.")

        native_status = LiveRuntimeStatus(client)
        native_result = exercise_workspace_model_api(
            client,
            native_status,
            model_path.name,
            args.context_length,
            args.max_output_tokens,
            expected_backend="native_q4",
            label="Packaged desktop NEW_1 native Qwen3.5 0.8B Q4 warm-cache reload",
            chat_repetitions=1,
        )
        warm_load_seconds = native_result.get("load_elapsed_seconds")
        if not isinstance(warm_load_seconds, (int, float)) or warm_load_seconds > 30.0:
            raise RuntimeError(
                "The native model's cached second load exceeded the 30-second limit: "
                f"{warm_load_seconds!r}; result={native_result.get('load')!r}"
            )
        fallback_result = exercise_workspace_model_api(
            client,
            native_status,
            fallback_model_path.name,
            args.context_length,
            args.max_output_tokens,
            expected_backend="llama.cpp",
            label="Packaged desktop NEW_1 general GGUF fallback Qwen3.5 4B",
            chat_repetitions=1,
        )

        selected = require_ok(
            client.post("/api/runtime/provider", json={"provider": "llama_cpp"}),
            "Switch back to bundled llama.cpp through the live sidecar",
        )
        if selected.get("provider") != "llama_cpp":
            raise RuntimeError(f"Live sidecar did not restore bundled llama.cpp: {selected!r}")

        default_result = exercise_workspace_model_api(
            client,
            LiveRuntimeStatus(client),
            model_path.name,
            args.context_length,
            args.max_output_tokens,
            expected_backend=None,
            label="Packaged desktop bundled llama.cpp Qwen3.5 0.8B",
            chat_repetitions=1,
        )

        final_snapshot = require_ok(client.get("/api/status"), "Final Workspace status")
        if final_snapshot.get("runtime_provider") != "llama_cpp" or final_snapshot.get("connected"):
            raise RuntimeError(
                "The packaged desktop backend did not return to an unloaded default state after acceptance: "
                f"{final_snapshot!r}"
            )

        print(
            "PASS: installed Tauri desktop and packaged sidecar completed native Q4, NEW_1 fallback, "
            "bundled llama.cpp, and an actual rendered chat submission inside the Tauri WebView2.",
            flush=True,
        )
        print(
            "LIVE_DESKTOP_RESULTS: "
            f"native_load={native_result['load'].get('load_time_seconds')}s; "
            f"fallback_load={fallback_result['load'].get('load_time_seconds')}s; "
            f"default_load={default_result['load'].get('load_time_seconds')}s; "
            f"responses={[native_result['text'], fallback_result['text'], default_result['text']]!r}; "
            f"cold_native_ui_load={cold_load_ms / 1000:.3f}s; "
            f"cold_download_status_updates={len(ui_result['download_status_messages'])}; "
            f"warm_native_reload={warm_load_seconds:.3f}s; "
            f"rendered_ui_answer={ui_result['answer']!r}; "
            f"ui_mutations={ui_result['assistant_dom_mutations']}",
            flush=True,
        )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify model import, load, chat and unload over the actual packaged desktop sidecar."
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--ui-debug-url", default=None, help="WebView2 CDP endpoint used to test the actual Tauri chat window.")
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--model-path", required=True, type=Path)
    parser.add_argument("--fallback-model-path", required=True, type=Path)
    parser.add_argument("--context-length", type=int, default=8192)
    parser.add_argument("--max-output-tokens", type=int, default=2048)
    parser.add_argument("--expected-model-sha256", default=EXPECTED_MODEL_SHA256)
    parser.add_argument("--fallback-expected-model-sha256", default=EXPECTED_FALLBACK_MODEL_SHA256)
    args = parser.parse_args()
    run_acceptance(args)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f"Packaged desktop live model acceptance failed: {error}", flush=True)
        raise SystemExit(1) from error
