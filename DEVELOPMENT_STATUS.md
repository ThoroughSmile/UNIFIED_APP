# AI Workspace — Development Checkpoint

**Updated:** December 16, 2026  
**Repository:** `ThoroughSmile/UNIFIED_APP`  
**Active branch:** `architecture/normalized-runtime-events`  
**PR:** [#8 — Complete shared runtime, MCP and Windows desktop foundation](https://github.com/ThoroughSmile/UNIFIED_APP/pull/8)  
**Current code head when written:** `25eecea170ecce7a68fbf6d53f1358a9cc2d0cc0`  
**PR status:** Open and unmerged. Do not merge without explicit user direction.

## Objective

Finish the shared Windows desktop foundation and move to real installed-app testing as soon as the managed inference path is validated.

**Non-negotiable runtime architecture:** AI Workspace itself manages local inference using llama.cpp. The application downloads and verifies the runtime, manages GGUF storage, launches/monitors/stops its own `llama-server` process, and routes Chat and Model Lab through that owned process. LM Studio is not a dependency and must not be used in the app runtime path.

No unrelated features or scope expansion during this milestone.

## Current implementation

### Workspace-managed llama.cpp
- Added `backend/llama_runtime.py` with pinned llama.cpp b13382 Windows x64 CPU and Ubuntu/Linux x64 CPU release assets and SHA-256 verification.
- Runtime download/extraction is staged and bounded. Tar symbolic links and hard links are accepted only when their targets remain inside the Workspace runtime directory.
- Runtime binaries are selected by PE/ELF signature rather than arbitrary file-size assumptions.
- Installs under the Workspace per-user data directory; does not install system-wide.
- GGUF import copies files into Workspace storage, validates the GGUF header, avoids overwriting existing models, and constrains file paths to the managed models directory.
- Starts one local `llama-server` at a dynamically selected loopback port with the selected GGUF, context length, CPU thread count, and zero GPU layers in this initial profile.
- Verifies server health and its advertised model ID before reporting ready.
- Persists a bounded process ownership record and revalidates process identity after backend restart. Stops only the process Workspace owns.
- Stops the managed process on application shutdown.

### Backend integration
- `/api/runtime/install` provisions the pinned runtime.
- `/api/runtime/lifecycle` reports installed/running/ready/ownership state.
- `/api/runtime/stop` stops the managed process.
- `/api/models/import` imports a GGUF into Workspace storage.
- `/api/models` and `/api/status` return the Workspace library and runtime snapshot.
- `/api/models/load` starts the selected model using the manager.
- `/api/models/unload` stops only the active Workspace-owned model.
- Chat and Model Lab use the OpenAI-compatible adapter against Workspace's own server URL.
- MCP tool orchestration remains inside Workspace and uses its current approval policy. MCP servers themselves remain independent.

### Frontend integration
- Model Lab exposes **Install runtime** and **Choose GGUF file**.
- Imported models appear in Workspace's local library.
- Load, unload, and remove controls operate on Workspace-owned models.
- LM Studio-specific UI prompts and configuration references have been removed from the active app UI.

## Verified tests

The previous complete runtime test run, [CI run 49919626395](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/49919626395), on commit `2a41598d5b0fa15376dcd23e7bf2997cb592c13a`, passed:
- Windows backend compile and tests.
- Windows live managed llama.cpp test: runtime download, GGUF import, process launch, model inventory, streamed inference, shutdown.
- Windows frontend production build.
- Ubuntu backend compile and tests.
- Ubuntu live managed llama.cpp test: runtime download, GGUF import, process launch, model inventory, streamed inference, shutdown.
- Ubuntu frontend production build.

At checkpoint creation, the Windows installer/packaged-backend job was still running. Do not report the full workflow as green until the installer job completes.

The current head `25eecea` adds more robust runtime executable selection and tests. Its exact-head CI result must be checked before producing the next installer artifact or declaring a release candidate.

## Current supported scope and limitations

- Runtime assets currently support Windows x64 CPU and Ubuntu/Linux x64 CPU. macOS runtime acquisition is not implemented.
- The current profile is CPU-only and sets GPU layers to zero. Vulkan/CUDA package selection, device detection, GPU offload controls, and hardware profiling remain unfinished.
- Model input is local GGUF import. There is not yet a model browser/catalogue or direct Hugging Face download workflow.
- Only one model is loaded at a time.
- The desktop installer bundles the app and FastAPI sidecar, not llama.cpp or model weights. Workspace downloads its pinned runtime after installation and users import their own model files.
- There is no external model-server connection required for local inference.
- MCP approval is persistent per tool, not a per-call confirmation dialog. Local MCP children are not OS-sandboxed.
- macOS/Linux desktop packaging, mobile hosts, signing, and release/update distribution are outside this Windows-first testing milestone.

## Immediate next actions

1. Confirm the latest CI run on the exact current PR head `25eecea`. It must pass backend tests, live managed runtime on Windows and Linux, frontend builds, and the Windows installer/packaged-backend smoke test.
2. Fix any failure in the real managed runtime or installed package before adding new functionality.
3. Once the exact-head installer is available, move to installed Windows testing:
   - Install and launch the Tauri app.
   - Use **Install runtime**.
   - Import a small GGUF.
   - Load it and run a Model Lab prompt and a Chat prompt.
   - Confirm persistence and managed process shutdown.
   - Test MCP after the inference path works.
4. Record every actual Windows issue in this checkpoint and fix/retest it. Do not claim Windows acceptance based on CI alone.

## Development guardrails

- No LM Studio or external model-server requirement. Do not restore the old native adapter as the app's local runtime.
- Do not add optional product features, unrelated refactors, or cosmetic work.
- Keep each implementation change tied to runtime ownership, model management, installed app startup, or a demonstrated defect.
- Use genuine tests. A mocked API response is not evidence that model inference works.
- A runtime test must launch llama.cpp through the Workspace manager, load a GGUF from Workspace storage, execute streamed inference, and stop the process.
- Keep README, PR description, and this checkpoint synchronized with the code.
- Record exact commit SHA and exact workflow result at each checkpoint.
- Do not modify `UNIFIED_MCP`, `UNIFIED_MCP_MANAGER`, or AdventureBot.
- Do not merge PR #8 without explicit instruction.
