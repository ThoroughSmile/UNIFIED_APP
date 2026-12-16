# AI Workspace — Development Status & Windows Test Checkpoint

**Updated:** December 16, 2026 — verified current PR head and rebuilt installer  
**Repository:** `ThoroughSmile/UNIFIED_APP`  
**Branch:** `architecture/normalized-runtime-events`  
**PR:** [#8 — Complete shared runtime, MCP and Windows desktop foundation](https://github.com/ThoroughSmile/UNIFIED_APP/pull/8)  
**Verified branch/source head:** `6627b41b62ef040ba4687d4782ebd60a463d017c`  
**PR state:** Open, unmerged. Do not merge without explicit user instruction.

## Current status

**The application is a candidate for the first installed Windows hands-on test.** The app-managed llama.cpp runtime path has implementation and live CI coverage on Windows and Ubuntu. The exact current PR head also has a successful Windows installer build and packaged-backend smoke test.

This is not the same as completed user acceptance. The installed GUI, first-run download on the user's machine, import of the user's own GGUF, local inference performance, conversation relaunch, and MCP acceptance have not yet been manually verified on the user's Windows installation.

## What the program is

AI Workspace is a local-first desktop AI application. It combines a React/Vite interface, a FastAPI backend, a Tauri 2 Windows desktop host, local conversation storage, a model testing area, and app-managed MCP coordination.

For local inference, **Workspace manages llama.cpp itself**. LM Studio is not required and is not used in the active local inference path. The user controls runtime setup, GGUF import, model loading, Chat, and Model Lab from Workspace rather than operating a separate model-management program.

### How local inference works

1. The Windows installer installs the Tauri desktop application and its bundled Python/FastAPI backend sidecar.
2. On first use, the user selects **Install runtime** in Model Lab. Workspace downloads its pinned llama.cpp b13382 Windows x64 CPU package, verifies its SHA-256 digest, safely extracts it, and stores it under the current user's Workspace data directory.
3. The user selects **Choose GGUF file**. Workspace copies the selected local `.gguf` file into its own model library and validates the GGUF header. The original file is not moved or modified.
4. The user selects the imported model, chooses a context length, and selects **Load model**.
5. The backend starts its own `llama-server` process on loopback using a dynamically selected local port. Workspace checks server health and confirms that the server advertises the model it intended to load.
6. Chat and Model Lab send requests through the Workspace backend to that private managed server. Responses stream back into the UI.
7. Workspace tracks the process it started, stops only that owned process, and shuts it down when the app closes. It also revalidates process identity when recovering state after a backend restart.

There is no external model-server URL to configure, no LM Studio process to start, and no separate inference service for the user to operate.

### What the application currently includes

**Model Lab**
- Install the managed llama.cpp runtime.
- Import, list, load, unload, and remove local GGUF models.
- One active model at a time.
- Built-in test prompts for speed, instruction following, reasoning, coding, and summarization, plus custom prompts.
- Sampling controls, output-token and context-length controls, streamed output, and cancellation.
- Saved test runs, response ratings, notes, comparisons, and available runtime/model metadata.
- CPU and RAM observations. These are whole-system observations, not per-process metrics.

**Chat and local data**
- Chat uses the same Workspace-managed model runtime as Model Lab.
- Conversations are stored in a local SQLite database and restored after app restart.
- Conversation search, rename, delete, JSON export, and message copy.
- MCP tool activity is displayed separately from assistant responses.

**MCP coordination**
- Workspace can define and manage local stdio and remote Streamable HTTP MCP servers.
- Credentials are stored through the operating-system credential store.
- Tools are discovered and individually approved or revoked.
- Approved tools can be called by the model through Workspace's tool lifecycle and bounded argument-schema validation.
- MCP servers remain independent processes/services; the separate `UNIFIED_MCP` and `UNIFIED_MCP_MANAGER` repositories are not absorbed into this project.

## First-run Windows procedure

Use the installed Tauri application, not a browser-only development session. Do not start LM Studio or another model server.

1. Download the installer and verify that Windows can open it.
2. Install and launch Local AI Workspace. Confirm the application window opens and the bundled backend becomes ready.
3. Open Model Lab and select **Install runtime**. Wait for the in-app download, checksum verification, and extraction to complete; confirm runtime status reports installed.
4. Select **Choose GGUF file** and import a small local GGUF model. Confirm it appears in the Workspace model list.
5. Select the model and context length, then select **Load model**. Confirm Workspace reports it loaded.
6. Run one short prompt in Model Lab and confirm streamed output.
7. Send one short prompt in Chat and confirm streamed output and conversation persistence.
8. Close and reopen Workspace. Confirm the conversation remains and that the runtime lifecycle is clean.
9. After core inference works, test MCP using a trusted local test server only. Approve one harmless tool, invoke it, revoke approval, and confirm the model can no longer invoke it.

**Failure isolation rule:** Stop at the first failed numbered step. Record the step number and exact visible error. Do not continue to later steps or treat downstream symptoms as independent defects until the first failure is understood.

## What CI verifies

Exact PR head `6627b41b62ef040ba4687d4782ebd60a463d017c` passed [GitHub Actions run 49922573816](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/49922573816). All three jobs completed successfully:

- **Windows backend/runtime/frontend:** backend compile and unit tests; Windows test GGUF download; Workspace-managed runtime install and verification; model import; owned llama.cpp launch; streamed inference; shutdown; frontend production build.
- **Ubuntu backend/runtime/frontend:** backend compile and unit tests; Ubuntu test GGUF download; the same Workspace-managed runtime lifecycle and inference test; frontend production build.
- **Windows desktop installer:** Tauri/NSIS installer build; packaged-backend startup, health, and authenticated graceful-shutdown smoke test; installer-output verification; artifact upload.

These automated checks prove the tested application/runtime paths on clean hosted runners. They do **not** prove installation and first-run download will work on the user's particular Windows machine, nor do they establish the performance of the user's selected model. Local network/proxy filtering, antivirus interference, installer prompts, filesystem permissions, model compatibility, and actual-machine resource limits still require hands-on testing.

## Exact current Windows installer

Built by the successful workflow above from the exact verified head `6627b41b62ef040ba4687d4782ebd60a463d017c`.

- Workflow run: [49922573816](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/49922573816)
- Artifact ID: `17055582786`
- Artifact name: `local-ai-workspace-windows-installer`
- Artifact ZIP size: 20,264,194 bytes
- Artifact ZIP SHA-256: `dbdc5504dffe68f1b3654be35f7c4b3d449c07f3e07ba83c902d21acc03ff6a9`
- Installer filename: `Local AI Workspace_0.1.0_x64-setup.exe`
- Extracted installer size: 20,277,143 bytes
- Extracted installer SHA-256: `dab40832cf75ef20599936900f6e545907404ca1d337f51b5c4e4ea70405da1f`

The artifact was downloaded, its ZIP digest checked against GitHub's artifact digest, inspected, extracted, and the executable's exact size and SHA-256 were verified in the working session.

## Known limitations — do not mistake these for completed features

- **CPU-only inference:** the current runtime launches with zero GPU layers. Vulkan/CUDA package selection, GPU detection, GPU offload controls, and hardware profiling are not implemented. Performance is not yet representative of a future accelerated build.
- **Models:** local GGUF import is supported; a model catalogue and direct Hugging Face download workflow are not implemented. The user supplies the model file.
- **Runtime:** pinned llama.cpp b13382 packages currently cover Windows x64 CPU and Ubuntu/Linux x64 CPU. macOS runtime acquisition is not implemented.
- **Concurrency:** one model can be loaded at a time.
- **Installer:** the installer contains the Workspace desktop app and backend, not llama.cpp or model weights. The runtime is installed by Workspace after setup. This is an unsigned CI test installer, not a signed public release.
- **MCP security boundary:** approval is persistent per tool, not a separate confirmation for each call. Local MCP child processes run with the user's OS permissions and are not OS-sandboxed.
- **Not in this milestone:** macOS/Linux desktop packaging, mobile hosts, signed release/update distribution, and additional product features.

## Immediate next action

Start with installer launch, then proceed through the numbered first-run steps. Do not begin GPU/runtime optimization or unrelated feature work until the first installed-app test has identified and resolved any Windows-specific blockers.

## Working boundaries

- Keep PR #8 open and unmerged unless the user explicitly authorizes a merge.
- Do not modify `UNIFIED_MCP`, `UNIFIED_MCP_MANAGER`, or AdventureBot.
- No unrelated development, cosmetic refactors, random version bumps, or scope expansion.
- Tie each code change to a defined runtime requirement or a demonstrated failure.
- Maintain small implementation/test blocks and refresh this report after each substantial milestone.
