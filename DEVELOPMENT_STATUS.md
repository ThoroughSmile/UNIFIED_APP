# AI Workspace — Development Checkpoint

**Updated:** December 16, 2026  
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

CI run [49920351078](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/49920351078) is running on the source code head `d6ec66b3d713de486cffea947fad0ee84c538fa1`.

At checkpoint creation, the following exact-head jobs/steps had passed:
- Windows backend compile and unit tests.
- Windows managed-runtime test: download and verify llama.cpp, import test GGUF, start Workspace-owned server, model inventory, streamed inference, shutdown.
- Windows frontend production build.
- Ubuntu backend compile and unit tests.
- Ubuntu managed-runtime test with the same full lifecycle.
- Ubuntu frontend production build.

The Windows Tauri installer/packaged-backend job is still running on this exact head. Do not call that workflow fully green until it completes.

## Available verified Windows installer

A complete installer is already available from fully green CI run [49919626395](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/49919626395), built from commit `2a41598d5b0fa15376dcd23e7bf2997cb592c13a`.

- Artifact ID: `17055177990`
- Artifact name: `local-ai-workspace-windows-installer`
- Installer: `Local AI Workspace_0.1.0_x64-setup.exe`
- Installer size: 20,270,684 bytes
- Installer SHA-256: `e7d8196e310e891b53c4077781f73f13c32aad7b32f1352cea690c9c941212a0`
- The run passed Windows backend/frontend tests, the full live Workspace-managed llama.cpp test on Windows and Ubuntu, Windows installer build, packaged-backend startup/health/authenticated graceful-shutdown smoke test, and artifact verification.

This artifact is suitable for beginning installed-app testing. It predates only the later executable-candidate selection hardening, test assertion correction, and documentation updates. The Windows managed-runtime test passed on both the artifact's source commit and the current source head. Prefer the exact-head installer from run 49920351078 once its job completes.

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

1. Complete the Windows desktop installer/sidecar smoke test on exact current head `d6ec66b`.
2. Start hands-on Windows testing using the verified installer already available or the newer exact-head installer once uploaded:
   - Install and launch the Tauri app.
   - Use **Install runtime**.
   - Import a small GGUF.
   - Load it and run one Model Lab prompt and one Chat prompt.
   - Confirm conversation persistence and that shutdown stops the managed `llama-server`.
   - Test MCP approval/revocation after core inference works.
3. Record actual Windows failures and fix/retest them before adding GPU backend support or expanding to other platforms.

## Development guardrails

- No LM Studio or external model-server requirement. Do not restore the old native adapter as the app's local runtime.
- No optional product features, unrelated refactors, or cosmetic work.
- Keep every change tied to runtime ownership, model management, installed app startup, or a demonstrated defect.
- A mocked API response is not evidence that inference works. The live-runtime CI test must launch llama.cpp through the Workspace manager, load a GGUF from Workspace storage, run streamed inference, and stop the process.
- Keep README, PR description, and this checkpoint synchronized with the code.
- Record exact commit SHA and exact workflow result at each checkpoint.
- Do not modify `UNIFIED_MCP`, `UNIFIED_MCP_MANAGER`, or AdventureBot.
- Do not merge PR #8 without explicit instruction.
