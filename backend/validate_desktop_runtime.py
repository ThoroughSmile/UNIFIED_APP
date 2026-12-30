from __future__ import annotations

import argparse
import hashlib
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

        native_status = LiveRuntimeStatus(client)
        native_result = exercise_workspace_model_api(
            client,
            native_status,
            model_path.name,
            args.context_length,
            args.max_output_tokens,
            expected_backend="native_q4",
            label="Packaged desktop NEW_1 native Qwen3.5 0.8B Q4",
            chat_repetitions=1,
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
            "PASS: installed Tauri desktop launched the packaged backend sidecar; the live sidecar "
            "imported NEW_1, selected providers, discovered both real GGUFs, loaded/unloaded models, "
            "and completed real chat streams on native Q4, NEW_1's general llama.cpp fallback, "
            "and Workspace's bundled llama.cpp default.",
            flush=True,
        )
        print(
            "LIVE_DESKTOP_RESULTS: "
            f"native_load={native_result['load'].get('load_time_seconds')}s; "
            f"fallback_load={fallback_result['load'].get('load_time_seconds')}s; "
            f"default_load={default_result['load'].get('load_time_seconds')}s; "
            f"responses={[native_result['text'], fallback_result['text'], default_result['text']]!r}",
            flush=True,
        )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify model import, load, chat and unload over the actual packaged desktop sidecar."
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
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
