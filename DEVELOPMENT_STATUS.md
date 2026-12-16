# AI Workspace — Development Checkpoint

**Updated:** December 16, 2026 — post-CI installer checkpoint  
**Repository:** `ThoroughSmile/UNIFIED_APP`  
**Active branch:** `architecture/normalized-runtime-events`  
**PR:** [#8 — Complete shared runtime, MCP and Windows desktop foundation](https://github.com/ThoroughSmile/UNIFIED_APP/pull/8)  
**Source code head described:** `d6ec66b3d713de486cffea947fad0ee84c538fa1`  
**PR status:** Open and unmerged. Do not merge without explicit user direction.

## Objective

Complete the shared Windows desktop foundation and move to installed-app testing as soon as the managed inference path is validated.

**Non-negotiable runtime architecture:** AI Workspace manages local inference using llama.cpp. The application downloads and verifies the runtime, manages GGUF storage, launches/monitors/stops its own `llama-server` process, and routes Chat and Model Lab through that owned process. LM Studio is not a dependency and is not used in the app's local inference path.

No unrelated features or scope expansion during this milestone.

## Current implementation

### Workspace-managed llama.cpp
- Added `backend/llama_runtime.py` with pinned llama.cpp b13382 Windows x64 CPU and Ubuntu/Linux x64 CPU release assets and SHA-256 verification.
- Runtime download/extraction is staged and bounded. Tar symbolic links and hard links are accepted only when their targets remain inside the Workspace runtime directory.
- Runtime binaries are selected by PE/ELF signature; candidate selection skips non-binary wrappers and reports diagnostic header information when no valid binary is found.
- Installs under the Workspace per-user data directory; does not install system-wide.
- GGUF import copies files into Workspace storage, validates the GGUF header, avoids overwriting existing models, and constrains file paths to the managed models directory.
- Starts one local `llama-server` bound to loopback on a dynamically selected port with the selected GGUF, context length, CPU thread count, and zero GPU layers in this initial profile.
- Verifies server health and that it advertises the exact model it launched.
- Persists process ownership and revalidates process identity after backend restart. Stops only the process Workspace owns.
- Stops the managed process on application shutdown.

### Backend and frontend integration
- `/api/runtime/install` provisions the pinned runtime.
- `/api/runtime/lifecycle` reports installed/running/ready/ownership state.
- `/api/runtime/stop` stops the managed process.
- `/api/models/import` imports a GGUF into Workspace storage.
- `/api/models` and `/api/status` return the Workspace library and runtime snapshot.
- `/api/models/load` starts the selected model using the manager.
- `/api/models/unload` stops only the active Workspace-owned model.
- Chat and Model Lab use the OpenAI-compatible adapter against Workspace's own server URL.
- The UI exposes **Install runtime**, **Choose GGUF file**, **Load model**, **Unload model**, and **Remove model**.
- MCP tool orchestration remains inside Workspace and uses current approval policy. MCP servers remain independent.

## Exact-head verification

CI run [49920351078](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/49920351078) completed successfully on the source code head `d6ec66b3d713de486cffea947fad0ee84c538fa1`.

The exact-head workflow has now completed successfully. All three jobs passed:
- Windows backend compile and unit tests.
- Windows managed-runtime test: download and verify llama.cpp, import test GGUF, start Workspace-owned server, model inventory, streamed inference, shutdown.
- Windows frontend production build.
- Ubuntu backend compile and unit tests.
- Ubuntu managed-runtime test with the same full lifecycle.
- Ubuntu frontend production build.
- Windows Tauri installer build, packaged-backend startup/health/authenticated graceful-shutdown smoke test, installer verification, and artifact upload.

All three jobs in run `49920351078` concluded `success`. The exact-head Windows installer job is complete.

## Available verified Windows installer

The exact-source installer is now available from fully green CI run [49920351078](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/49920351078), built from the exact source head `d6ec66b3d713de486cffea947fad0ee84c538fa1`.

- Artifact ID: `17056736727`
- Artifact name: `local-ai-workspace-windows-installer`
- Artifact ZIP size: 20,259,123 bytes
- Artifact ZIP SHA-256: `90f4ac6707deb071e11a5d565e151b52e0c631d40e3e615a6768c5e66067fa0d`
- Extracted installer: `Local AI Workspace_0.1.0_x64-setup.exe`
- Extracted installer size: 20,272,076 bytes
- Extracted installer SHA-256: `a595cbedd3b474acfbfc104becf513ac8117537b5bcea5218a71e8dae324250d`

The artifact was downloaded and extracted in the working session; the exact executable path and hash above were verified. The previous installer from run 49919626395 is superseded.

## Program walkthrough and first-run failure isolation

### What is installed

- The Windows installer installs the Tauri desktop shell and bundled FastAPI/PyInstaller backend.
- It does **not** bundle llama.cpp or model weights.
- On first use, Workspace downloads the pinned llama.cpp Windows x64 CPU runtime into its per-user data directory.
- The user supplies an existing local GGUF file; Workspace copies it into its managed model library.
- The backend, runtime, models, logs, and SQLite database live under `%LOCALAPPDATA%\\Local AI Workspace`.
- Workspace launches its own loopback-only `llama-server` on a dynamically selected port. Chat and Model Lab send inference requests through the Workspace backend to this process.
- Workspace owns the runtime process lifecycle and should stop only the process it started.

### First-run checkpoints (do not skip ahead)

1. Installer download completes and the ZIP/executable is present.
2. Windows installer launches and completes installation.
3. Tauri window opens and the bundled backend reports ready.
4. **Install runtime** downloads, verifies, and extracts the llama.cpp package.
5. A small local GGUF imports and appears in the model list.
6. The model loads; the managed server reports healthy and the expected model.
7. A Model Lab prompt returns streamed text.
8. A Chat prompt returns streamed text and the conversation is saved.
9. Close/reopen restores the conversation; closing Workspace stops its managed server.

If a checkpoint fails, stop there and capture the exact visible error and which numbered step failed. Do not treat later symptoms as separate defects until the first failure is understood.

### What CI has and has not proved

CI run `49920351078` did prove that, on clean hosted Windows and Ubuntu runners, the backend compiles, unit tests pass, the live runtime is downloaded and verified, a test GGUF is imported, llama.cpp is launched, streamed inference succeeds, and the owned process shuts down. The Windows packaging job also built the installer and passed packaged-backend startup, health, authenticated shutdown, and installer-output checks.

CI does **not** prove that installation and first-run download will succeed on this particular Windows machine. It does not validate local network filtering/proxy behavior, antivirus interference, Windows installer prompts/permissions, the user's selected GGUF, or this machine's CPU inference performance. Those are the purpose of the next hands-on test.

### Known constraints during this test

- CPU-only inference; zero GPU layers. Do not assess GPU acceleration or expected final performance in this build.
- One model loaded at a time.
- Existing local GGUF import only; no Hugging Face catalogue/downloader.
- The installer is an unsigned CI test build, not a signed public release.
- The first runtime installation requires network access to the pinned llama.cpp release asset. The initial GGUF import is local and does not download the model.

## Current supported scope and limitations

- Runtime packages currently support Windows x64 CPU and Ubuntu/Linux x64 CPU. macOS runtime acquisition is not implemented.
- The current runtime profile is CPU-only and sets GPU layers to zero. Vulkan/CUDA package selection, device detection, GPU offload controls, and hardware profiling remain unfinished.
- Model input is local GGUF import. There is not yet a model catalogue or direct Hugging Face download workflow.
- Only one model is loaded at a time.
- The desktop installer includes Workspace and its backend, not llama.cpp or model weights. Workspace downloads its pinned runtime after installation; users import their own model files.
- No external model-server URL or LM Studio installation is required.
- MCP approval is persistent per tool, not a per-call confirmation prompt. Local MCP children are not OS-sandboxed.
- macOS/Linux desktop packaging, mobile hosts, signing, and release/update distribution are outside this Windows-first testing milestone.

## Immediate next actions

1. Begin hands-on Windows testing with the exact-head installer from run `49920351078`.
2. Use the staged acceptance sequence below. Record the first failing checkpoint before proceeding to later steps.
3. Fix demonstrated Windows defects and rerun the relevant CI plus a rebuilt installer. Do not start GPU backend work or feature expansion until this first installed-app pass is complete.

## Development guardrails

- No LM Studio or external model-server requirement. Do not restore the old native adapter as the app's local runtime.
- No optional product features, unrelated refactors, or cosmetic work.
- Keep every change tied to runtime ownership, model management, installed app startup, or a demonstrated defect.
- A mocked API response is not evidence that inference works. The live-runtime CI test must launch llama.cpp through the Workspace manager, load a GGUF from Workspace storage, run streamed inference, and stop the process.
- Keep README, PR description, and this checkpoint synchronized with the code.
- Record exact commit SHA and exact workflow result at each checkpoint.
- Do not modify `UNIFIED_MCP`, `UNIFIED_MCP_MANAGER`, or AdventureBot.
- Do not merge PR #8 without explicit instruction.
