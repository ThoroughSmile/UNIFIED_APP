# AI Workspace — Development Checkpoint

**Updated:** December 16, 2026 — simplified interface and setup iteration  
**Repository:** `ThoroughSmile/UNIFIED_APP`  
**Branch:** `architecture/normalized-runtime-events`  
**PR:** [#8 — Complete shared runtime, MCP and Windows desktop foundation](https://github.com/ThoroughSmile/UNIFIED_APP/pull/8)  
**Application source built and tested:** `48b7a97e1d1861bcedf1c1bf6fc29cb872332177`  
**Current PR head:** `10f6a73af7e2ec45e2610db94f8d8fa971021df9` (checkpoint documentation update after the tested source)  
**PR state:** Open and unmerged. Do not merge without explicit user instruction.

## Current status

The requested interface and setup changes have been implemented in the branch. Backend tests and frontend production builds have passed on Windows and Ubuntu in CI run [49929344386](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/49929344386).

**The Windows installer build is still in progress in that run.** The application is not being marked ready for another Windows installation until the Tauri installer build, packaged-backend smoke test, and artifact verification complete successfully. No installer from this iteration is approved for download yet.

## User-facing application structure

The main navigation is now limited to three areas:

- **Chat** — conversations and model interaction.
- **MCP** — add a local MCP server by selecting its folder; manage its connection and available tools.
- **Settings** — engine detection/setup and model management.

**Model Lab has been removed from the user-facing application.** It is not a navigation item or a page. Runtime and model controls previously exposed there now live in Settings.

The interface no longer shows the conflicting top-right Connected/Disconnected indicator and bottom-left runtime-ready indicator. The confusing MCP security paragraph and the setup forms for manual display name, transport, command, arguments, and environment variables have been removed from the MCP page.

## Runtime and model setup

### Existing llama.cpp installation detection

When Workspace starts or refreshes its status, the runtime manager checks for a compatible `llama-server` executable. It checks PATH, configured environment overrides, and common Windows/Linux installation locations, including common `llama.cpp` build directories.

- If found, Workspace reports that an existing installation is available and uses that executable when a model is loaded.
- If no compatible executable is found, Settings offers **Set up engine**. This downloads and verifies the pinned Workspace-managed llama.cpp runtime.
- The engine process starts automatically when the user loads a model. It does not need to be manually started as a separate action.

Detection is based on finding a compatible `llama-server` binary; it is not a recursive scan of every drive or arbitrary application folder. If an installation is in a non-standard location and not on PATH, it may not be found automatically.

### Adding models

Model import is independent of whether the inference process is running. A user can add models first and load one later.

Settings supports:

- **Import from computer** — copies a local GGUF into Workspace model storage. The original file remains untouched.
- **Download** — accepts a direct public Hugging Face link to an individual GGUF file. Workspace streams the file into its managed model directory, checks storage limits and the GGUF header, and removes partial files on download failure.

The direct-download flow currently requires an individual GGUF file link. There is not yet a searchable model catalogue or a browse-by-repository/file picker.

After a model has been added, the user selects it and chooses **Load**. Workspace starts the selected engine and routes Chat through that managed process. Only one model is loaded at a time.

## MCP folder workflow

The **Add server** button opens the native folder picker. The user selects the directory containing the MCP server project.

Workspace inspects that folder and prepares the launch details automatically:

- Node.js projects: reads `package.json`, preferring its `start` script or a recognized entry file.
- Python projects: checks for common server entry files and uses a project-local `.venv` interpreter when present, otherwise a system Python on PATH.

The selected folder name becomes the server name. The user does not enter command paths, arguments, transport types, or environment variables. After adding, Workspace attempts to start the server and discover its tools. The user can allow or turn off individual tools.

Current folder discovery supports common Python and Node.js project layouts. The project must have its required language runtime and dependencies available. It does not install arbitrary project dependencies automatically. This iteration's folder-picker UI is for local project folders; the underlying backend's existing remote-server functionality has not been removed from the core service.

## How the application works

1. The Windows installer installs the Tauri desktop application and its bundled FastAPI/Python backend.
2. Workspace checks for an existing compatible llama.cpp server executable.
3. The user imports a local GGUF or downloads one using a Hugging Face GGUF file link.
4. The user selects a model in Settings and chooses Load.
5. Workspace starts the selected `llama-server` on loopback, checks that it is healthy and serving the expected model, and connects Chat to it.
6. Workspace supervises and shuts down only the inference process it owns.

The installer does not bundle model weights or a copy of the inference runtime. Workspace reuses a detected compatible installation or obtains its pinned runtime through Settings. LM Studio and an externally configured model server are not required.

Conversations remain stored in the local SQLite database and are restored after application restart.

## Changes in this iteration

- Replaced the Model Lab-first navigation with Chat, MCP, and Settings.
- Removed Model Lab UI and its unused frontend test/run state and handlers.
- Moved runtime and model management into Settings.
- Added existing `llama-server` detection across PATH and common installation locations.
- Made model import available before any engine process is running.
- Added direct Hugging Face GGUF file downloads into Workspace-managed model storage.
- Replaced the manual MCP server configuration form with native folder selection and Python/Node.js project detection.
- Removed duplicate connection indicators and the confusing MCP technical warning.
- Added tests for engine detection, GGUF download validation, MCP directory discovery, and the corresponding API routes.
- Replaced the Tauri dialog plugin version that caused a GTK dependency conflict with dialog plugin 2.9.0, matching its JavaScript package, and pinned the desktop build to Rust 1.94.0.

## Verification

### Current application source

CI run [49929344386](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/49929344386) is running on application source head `48b7a97e1d1861bcedf1c1bf6fc29cb872332177`.

At the time of this checkpoint:

- Windows backend compilation and all backend unit tests: **passed**.
- Windows frontend production build: **passed**.
- Ubuntu backend compilation and all backend unit tests: **passed**.
- Ubuntu frontend production build: **passed**.
- Windows Tauri installer build: **in progress**.
- Packaged-backend startup/health/shutdown test: **not yet run**.
- Installer artifact verification/upload: **not yet run**.

### Current Windows installer

Built by successful workflow [49929344386](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/49929344386) from application source commit `48b7a97e1d1861bcedf1c1bf6fc29cb872332177`.

- Workflow run: `49929344386`
- Artifact ID: `17059734811`
- Artifact name: `local-ai-workspace-windows-installer`
- Artifact ZIP size: `20,356,234` bytes
- Artifact ZIP SHA-256: `e6bef22b021eb5ce588480c5549ad18ef6d36628bac1fdb7d0fbdafa08b6d0e2`
- Installer filename: `Local AI Workspace_0.1.0_x64-setup.exe`
- Installer size: `20,369,154` bytes
- Installer SHA-256: `4a54b4e89c98499a63a8a3651a48b438d034b4787ae832f186aceee4b90d4978`

The downloaded ZIP digest was checked against the GitHub artifact digest. The executable was extracted and its exact size and SHA-256 were verified. The artifact contains one Windows x64 setup executable.

## Previous failure and correction

The prior CI run [49928876063](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/49928876063) exposed Windows path-canonicalization test failures and a Tauri dialog dependency conflict. The path assertions were corrected to compare resolved paths. The dialog plugin was updated from 2.8.0 to 2.9.0 because 2.9.0 updates `rfd` to the GTK binding compatible with Tauri 2.13. The desktop build's Rust toolchain was correspondingly pinned to 1.94.0. The current CI run is verifying those corrections.

CI does not replace hands-on validation on the user's Windows machine. It cannot verify the user's actual llama installation location, local model files, local network/download behavior, antivirus interference, or inference performance on that computer.

## Known limitations

- Current llama.cpp runtime packages are CPU-only. Vulkan/CUDA selection, GPU detection, GPU offload controls, and hardware profiling are not included.
- Runtime detection requires a compatible `llama-server` executable in PATH or one of the locations currently searched. It does not discover every possible custom installation.
- Model download currently accepts direct public Hugging Face GGUF file links; no model catalogue or search browser is implemented.
- MCP folder detection supports common Python and Node.js project layouts. Required runtimes and project dependencies must already be available.
- One model is loaded at a time.
- Windows installer is an unsigned CI test build, not a signed public release.
- macOS runtime acquisition, macOS/Linux desktop packaging, mobile hosts, and signed update distribution remain outside this Windows-first iteration.

## First Windows acceptance sequence

Use the verified installer produced by run `49929344386`. The source commit tested by that workflow is the PR's application source; the later PR head only adds checkpoint documentation.

1. Install and launch Workspace. Confirm the desktop window and bundled backend start.
2. Open Settings. Confirm it reports an existing engine installation when one is detected; otherwise use **Set up engine**.
3. Add a small GGUF model using **Import from computer** or **Download**. This should work before a model is loaded.
4. Confirm the model appears in the list. Select it and choose **Load**.
5. Confirm Workspace starts the engine automatically and reports the model loaded.
6. Open Chat and send a short prompt. Confirm streamed output.
7. Close and reopen Workspace. Confirm conversations persist and the owned engine process is shut down/recovered cleanly.
8. In MCP, select a trusted local server project folder. Confirm Workspace adds it and discovers tools. Allow one harmless tool and test it from Chat.

**Failure isolation:** Stop at the first failed step. Record the step number and exact visible message. Do not continue to later steps until the first failure is understood.

The workflow proves the installer and backend sidecar package correctly, but it does not validate the frontend GUI on the user's desktop, locate a llama.cpp installation in an arbitrary custom folder, or test the user's own GGUF files. Those are the purpose of the first live test.

## Working boundaries

- Keep PR #8 open and unmerged unless the user explicitly authorizes a merge.
- Do not modify `UNIFIED_MCP`, `UNIFIED_MCP_MANAGER`, or AdventureBot.
- No unrelated features, cosmetic refactors, random version bumps, or scope expansion.
- Keep status reports in this document. Update the exact source SHA, CI run, installer artifact/hash, remaining blockers, and next step at each substantial milestone.
