# Local AI Workspace

A local-first AI workspace for model research and everyday use. The Model Lab is the primary development focus: it makes model tests repeatable, records the conditions and performance of each run, and lets you compare results. Chat remains available separately.

## Current milestone

### Model Lab
- Discover downloaded models through LM Studio's native model library API.
- See model family, architecture, parameter count, quantization, size, context limit, capabilities, and loaded state when supplied by the runtime.
- Load and unload models from the workspace instead of switching back to LM Studio for routine model management.
- Load models with a chosen context length.
- Use a small built-in prompt suite for speed, instruction following, reasoning, coding, and summarization checks.
- Create, edit, and delete custom test prompts with optional system prompts; built-in prompts remain read-only.
- Control temperature, top-p, top-k, min-p, repeat penalty, maximum output tokens, and supported reasoning mode for each run.
- See prompt-processing progress, model reasoning separately from the final answer, and performance metrics.
- Record model load time and whole-computer RAM before/after loading when a model is loaded from the workspace.
- Track whole-computer RAM and CPU during each test, including starting RAM, peak RAM, RAM increase, and average/peak CPU. These figures include other running applications and are not model-process-only measurements.
- Save each run with its exact prompt, generation settings, model metadata, response, reasoning, and metrics.
- Stopping a streamed test preserves the partial response and captured metrics in history with a `cancelled` status.
- Add a manual quality rating and notes.
- Compare up to four saved runs side by side.

The starter prompts are practical comparison probes, not a standardized benchmark or an objective quality score. For a fair comparison, use the same prompt and generation settings for each model and run models one at a time.

### Chat and workspace
- Prefer LM Studio's native stateful chat API, while retaining OpenAI-compatible chat as a fallback for other compatible runtimes.
- Save conversations in a local SQLite database and automatically reopen the most recently updated conversation at startup. Native response IDs are stored per conversation and model; the local transcript rebuilds context when the model changes or the runtime loses its stored thread.
- Search conversation titles and message text, rename or delete conversations, and export complete conversation transcripts as JSON. Deleting a conversation also removes its stored messages.
- Preserve model reasoning separately from the final answer.
- Use MCP servers already registered in LM Studio, and show tool activity, arguments, results, and failures separately from the assistant's response.
- Record native token counts, prompt-processing time, time to first token, generation speed, and total duration when the runtime provides them.
- Copy individual messages and the composer draft, and paste clipboard text at the current cursor or selection in the composer.

## Runtime support

LM Studio is the initial runtime.

The backend is bound to loopback and validates request Host and browser Origin headers. Only the local Workspace UI/backend ports are accepted; this provides an additional defense against DNS rebinding to the unauthenticated local API.

The app prefers LM Studio's native REST API (/api/v1/*). This is required for the full Model Lab experience, including the local model library, load/unload controls, detailed prompt-processing events, native reasoning stream, and richer metrics. LM Studio's native v1 API is documented for LM Studio 0.4.0 and newer.

When the native API is unavailable, the app falls back to the OpenAI-compatible API. In fallback mode, chatting and basic prompt tests remain available for already-loaded models, but stateful native threads, LM Studio MCP integrations, native prompt-processing events, and some measurements are unavailable.

The runtime connection is separated from the workspace so another inference engine can be added later without rebuilding the product around LM Studio.

Workspace now exposes local runtime lifecycle endpoints:
- GET /api/runtime/lifecycle reports whether the configured LM Studio server is running and whether this Workspace backend started it.
- POST /api/runtime/start starts the server through the installed official lms CLI, binding only to 127.0.0.1.
- POST /api/runtime/stop stops only a server started by this Workspace backend instance; a server started elsewhere is left untouched.
- Set WORKSPACE_LMSTUDIO_MODE=llmster to manage the official headless daemon instead of the desktop app. The CLI/daemon must already be installed; Workspace does not download or install model runtimes.

The first implementation controls the LM Studio server lifecycle. Automatic startup preferences, UI controls, and process managers for other inference engines remain later integration work.

## Run it on Windows

Requirements:
- Windows 10 or later
- Python 3.11 or newer
- Node.js 22.12 or newer
- LM Studio with its local Model Server enabled

1. Start the Model Server in LM Studio.
2. Update this repository to the latest main branch.
3. Run setup.bat to install or update dependencies, then run start.bat. Re-running setup.bat is safe when the requirements change.
4. Open http://127.0.0.1:5173 if it does not open automatically.
5. In Model Lab, select a downloaded model. Use Load model if it is not already loaded.
6. Choose a prompt, confirm the generation settings, and run the test.
7. Repeat the same test with another model. Select the saved runs in Test History to compare answers and metrics.

The default model load context is 10,240 tokens. It can be changed before loading a model. Loading a large model can take time and may exceed available system memory; only load one model at a time when comparing models on memory-limited hardware.

## Local data

Workspace stores its database and app-owned MCP configuration in the current user's application-data directory:
- Windows: `%LOCALAPPDATA%\Local AI Workspace`
- macOS: `~/Library/Application Support/Local AI Workspace`
- Linux: `$XDG_DATA_HOME/local-ai-workspace`, or `~/.local/share/local-ai-workspace` when `XDG_DATA_HOME` is unset or not absolute.

On first startup after this change, Workspace copies the existing repo-local `data/workspace.sqlite3` and `data/mcp_servers.json` into the new location when the corresponding destination does not already exist. The database is copied through SQLite's backup API so committed WAL data is included. Existing destination data is never overwritten, explicit `WORKSPACE_DB_PATH` and `WORKSPACE_MCP_CONFIG_PATH` overrides are respected, and the old repo-local files are left in place.

The data directory is restricted to the current user on POSIX systems. The SQLite database and sidecar files must be regular files; symbolic links at those paths are rejected. Windows uses the inherited ACLs of the current account.

## Configuration

The backend defaults to http://127.0.0.1:1234. Optional environment variables:
- MODEL_SERVER_BASE_URL — base URL for the local model server.
- MODEL_SERVER_API_KEY — optional API key for servers requiring authentication.
- WORKSPACE_DB_PATH — optional alternate location for the SQLite database.
- WORKSPACE_MCP_CONFIG_PATH — optional alternate location for Workspace's MCP server configuration.
- LMSTUDIO_MCP_CONFIG_PATH — optional alternate path to LM Studio's `.lmstudio/mcp.json` file. By default, Workspace reads the standard file in the current user's home folder and enables the MCP integrations listed there.

## Desktop package prototype

The desktop host uses Tauri 2. It embeds the existing React/Vite build and launches the FastAPI backend as a bundled PyInstaller sidecar. The desktop installer includes the Python runtime and backend dependencies, so end users do not need to install Python or Node.js. The model server (LM Studio is the initial supported runtime) remains a separate requirement.

For desktop development, install the normal project requirements plus the backend packaging dependency:

    python -m pip install -r backend/requirements-build.txt

A Rust toolchain (1.92 or newer) and the platform's Tauri build prerequisites are also required. Then, from `frontend/`:

    npm run desktop:dev
    npm run desktop:build

The current package target is a Windows NSIS installer. The Windows CI job builds and uploads this installer as a test artifact. macOS and Linux package builds, code signing, and release/update distribution are not yet complete. The ordinary `start.bat` flow remains available for web development.

## Development and verification

- backend/ — FastAPI service, runtime adapter, SQLite storage, and backend tests.
- frontend/ — React/Vite interface.
- setup.bat — first-time dependency installation.
- start.bat — launches backend and frontend.
- .github/workflows/ci.yml — backend tests and frontend production build on GitHub Actions.

Run backend tests from the repository root with:

    backend\.venv\Scripts\python.exe -m unittest discover -s backend/tests -v

Build the frontend from the frontend/ directory with:

    npm install
    npm run build

This remains an early development milestone. The Model Lab currently tests text-generation LLMs; dedicated embedding and multimodal image-input test workflows are not implemented yet. Persistent memory, project workspaces, MCP permission management, multi-model orchestration, and ongoing hardware dashboards are also still planned.
