# Local AI Workspace

A local-first AI workspace for model research and everyday use. The desktop app owns local inference, model storage, conversations, and MCP coordination.

**Local inference is provided by llama.cpp, managed by Workspace. LM Studio is not required and is not used by the application.**

## Current runtime architecture

Workspace owns the complete local inference path:

1. Workspace downloads the pinned llama.cpp release for the current supported platform and verifies its SHA-256 checksum before extraction.
2. The runtime is installed in the Workspace user-data directory. It is not installed system-wide.
3. GGUF files are imported into Workspace-managed model storage.
4. When a model is loaded, Workspace starts its own `llama-server` process bound only to loopback on a dynamically selected local port.
5. Workspace verifies that the server is healthy and advertises the exact model it launched. Chat, Model Lab, and model tool-calling use that private server.
6. Workspace monitors and shuts down only the process it owns. Application shutdown also stops the managed inference process.

There is no external model-server URL to configure, no LM Studio process to start, and no separate inference service for the user to operate.

### Supported runtime packages in this test milestone

- Windows x64 CPU build.
- Ubuntu/Linux x64 CPU build.
- Runtime release: [llama.cpp b13382](https://github.com/ggml-org/llama.cpp/releases/tag/b13382).

The current managed build is CPU-only and launches with zero GPU layers. Vulkan/CUDA backend selection, automatic hardware profiling, and user-facing GPU-offload controls are not implemented yet. macOS runtime acquisition is not included in this milestone.

## Model storage and management

Workspace stores local data under the current user's application-data directory. The model library is in the `models` subdirectory.

The Model Lab supports:
- Installing the managed llama.cpp runtime from inside the application.
- Importing an existing `.gguf` file into Workspace storage.
- Listing locally managed model files and their sizes.
- Loading one model at a time with a selected context length.
- Unloading the active model.
- Removing an imported model when it is not loaded.

Importing copies the selected file into Workspace storage; it does not move or alter the original. The initial model workflow imports local GGUF files. A model catalogue, direct Hugging Face downloads, and model conversion are not part of this milestone.

## Model Lab

Model Lab makes model tests repeatable and records the conditions and performance of each run.

- Built-in prompts for speed, instruction following, reasoning, coding, and summarization.
- Create, edit, and delete custom test prompts with optional system prompts.
- Temperature, top-p, top-k, min-p, repeat penalty, maximum output tokens, and context length.
- Streamed response output and cancellation.
- Saved runs with exact prompt, settings, response, and available model/runtime metadata.
- RAM and CPU observations during tests. These are whole-system measurements, not per-process measurements.
- Manual ratings, notes, and comparisons of saved runs.

The starter prompts are practical comparison probes, not a standardized benchmark or objective quality score. Run models one at a time when comparing them on memory-limited hardware.

## Chat and conversations

- Chat runs through the llama.cpp process managed by Workspace.
- Stream text and reasoning events when the model/runtime provides them.
- Conversations are stored in a local SQLite database and restore after application restart.
- Search, rename, delete, and JSON export for conversations.
- Copy messages and composer text.
- MCP tool activity, arguments, results, and failures are displayed separately from the assistant response.

## App-managed MCP coordination

MCP management is part of Workspace; MCP servers remain separate tools/services.

- Add, edit, enable/disable, and remove local stdio or remote Streamable HTTP server definitions.
- Store stdio environment variables and HTTP header credentials in the operating-system credential store.
- Discover tools and explicitly approve or revoke each tool.
- During chat, approved tools can be invoked by the model through the Workspace tool-call lifecycle.
- Tool arguments are checked against a bounded JSON Schema subset and authorization is rechecked before execution.
- Remote HTTP calls use request-scoped transports and recheck the current definition, inventory, credentials, and approval.

MCP approval is persistent per tool, not a per-call confirmation prompt. Local MCP processes run with the current user's OS permissions and are not sandboxed. Remote endpoints require HTTPS except loopback; private-network access requires explicit per-server opt-in.

`UNIFIED_MCP` and `UNIFIED_MCP_MANAGER` remain independent projects. Workspace does not absorb either project.

## Run from source on Windows

Requirements:
- Windows 10 or later.
- Python 3.11 or newer.
- Node.js 22.12 or newer.
- A local `.gguf` model file to import.

1. Run `setup.bat` to install or update development dependencies.
2. Run `start.bat`.
3. Open `http://127.0.0.1:5173` if it does not open automatically.
4. In Model Lab, select **Install runtime**. Workspace downloads and verifies its pinned llama.cpp runtime.
5. Select **Choose GGUF file** and import a local model.
6. Select the imported model, choose its context length, and use **Load model**.
7. Test it in Model Lab or switch to Chat.

Do not start LM Studio or another model server. Workspace starts and manages its own llama.cpp process.

## Windows desktop acceptance test

The CI installer is a test build, not a signed public release. The desktop acceptance test must use the installed Tauri application, not a browser-only development session.

1. Install and launch Local AI Workspace. Confirm the Tauri window opens and its bundled backend becomes ready.
2. In Model Lab, install the managed llama.cpp runtime. Confirm the download completes and the runtime status reports installed.
3. Import a small GGUF model first. Confirm it appears in Workspace's local model list.
4. Load the model. Confirm llama.cpp starts and the model is reported loaded.
5. Run a prompt in Model Lab and Chat. Confirm streamed output, cancellation, and metrics.
6. Create a conversation, close/reopen Workspace, and confirm it remains available.
7. Add a trusted local stdio MCP test server, discover its tools, approve one, call it from chat, revoke the approval, and confirm it can no longer be invoked.
8. Close the desktop window. Confirm Workspace shuts down its managed llama-server process, then relaunch and verify data remains available.

Record the exact failed step and error text. Do not use a production MCP server or approve tools with destructive side effects during initial testing.

## Local data

Workspace uses the following per-user data locations:

- Windows: `%LOCALAPPDATA%\Local AI Workspace`
- macOS: `~/Library/Application Support/Local AI Workspace`
- Linux: `$XDG_DATA_HOME/local-ai-workspace`, or `~/.local/share/local-ai-workspace` when `XDG_DATA_HOME` is unset or not absolute.

The directory contains the SQLite database, Workspace MCP configuration, managed llama.cpp runtime, runtime logs, and imported models. The existing SQLite and MCP configuration migration preserves legacy data and does not delete the original files.

## Configuration

The app no longer uses `MODEL_SERVER_BASE_URL`, `MODEL_SERVER_API_KEY`, or LM Studio settings. Local inference is selected and managed internally.

Optional data/configuration overrides:
- `WORKSPACE_DB_PATH` — alternate SQLite database path.
- `WORKSPACE_MCP_CONFIG_PATH` — alternate Workspace MCP configuration path.

## Desktop package

The desktop host uses Tauri 2. It embeds the React/Vite frontend and launches the FastAPI backend as a bundled PyInstaller sidecar. The installer includes the application backend, but it does not bundle llama.cpp or model weights. On first use, Workspace downloads the pinned runtime package; users import their own GGUF files.

Current desktop package target: Windows NSIS installer. macOS/Linux desktop packaging, signing, and release/update distribution are not yet complete.

## Development and verification

- `backend/` — FastAPI service, Workspace-owned llama.cpp manager, OpenAI-compatible runtime adapter, MCP management, SQLite storage, and tests.
- `frontend/` — React/Vite application and Tauri 2 desktop host.
- `setup.bat` — development dependency setup.
- `start.bat` — launches the backend and frontend for development.
- `.github/workflows/ci.yml` — Windows and Ubuntu backend/frontend validation, live Workspace-managed llama.cpp installation/import/inference/shutdown on both platforms, and Windows installer/sidecar smoke tests.

Backend tests from the repository root:

```powershell
backend\.venv\Scripts\python.exe -m unittest discover -s backend/tests -v
```

Frontend production build from `frontend/`:

```powershell
npm install
npm run build
```

## Current milestone boundaries

This milestone is intended to establish a working Windows desktop foundation with Workspace-owned llama.cpp inference. It does not yet include GPU/Vulkan runtime selection, direct model catalogue downloads, multimodal Model Lab workflows, richer memory/project workspaces, background tasks, mobile hosts, or signed release distribution.
