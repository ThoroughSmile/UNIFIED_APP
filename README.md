# Local AI Workspace

**Workspace 0.4.0** is a local-first interface for managing local models, testing them, and chatting with them. Model configuration belongs to Workspace rather than being scattered across runtime-specific screens.

## Product areas

### Models

- Discover the models exposed by the connected local runtime and inspect their names, architecture, parameter count, quantization, file size, context limit, capabilities, and loaded state when the runtime provides that metadata.
- Load and unload models from Workspace when the connected runtime exposes its native model-management API.
- Save a separate persistent profile for each model, keyed by its runtime model identifier.
- Configure model-load defaults: context length, evaluation batch size, Flash Attention, KV-cache offload, and active experts for supported mixture-of-experts models.
- Configure generation defaults: system prompt, temperature, top-p, top-k, min-p, repeat penalty, maximum response tokens, and reasoning mode.
- Save and reset model profiles. Copy the active load configuration from an already-loaded model when the runtime reports it. Import/export Workspace profile JSON, and import LM Studio preset JSON by mapping recognized system-prompt, sampling, response-limit, and legacy load fields into the selected model profile. Profiles are stored in Workspace's SQLite database; model files remain in the runtime's existing model library.
- Chat automatically applies the selected model's saved generation profile. Model Lab loads the same values as its starting defaults, while individual test runs can still override them.

Reasoning is configured using the selected model's runtime-supported mode. Automatic, Off, Low, Medium, High, and On are common values; other runtime-defined labels are preserved when supplied or imported. This does not expose a numeric reasoning-token budget unless a future runtime adapter adds that separately. The current milestone does not automatically read LM Studio's private per-model defaults or translate its named preset files; capture an active load configuration where available, or import/export the portable Workspace profile format.

### Model Lab

- Run repeatable speed, instruction-following, reasoning, coding, and summarization probes.
- Create, edit, and delete custom test prompts with optional system prompts; built-in prompts remain read-only.
- Override generation settings for a specific test without changing the saved model profile.
- See prompt-processing progress, model reasoning separately from the final answer, and performance metrics when the runtime provides them.
- Track whole-computer RAM and CPU during a test. These measurements include other running applications and are not model-process-only readings.
- Save each run with its exact prompt, model metadata, settings, response, reasoning, and metrics.
- Stop a streamed test while preserving the partial result and captured metrics.
- Add a manual quality rating and notes; compare up to four saved runs side by side.

The built-in probes are practical comparison prompts, not a standardized benchmark or an objective quality score. For a fair comparison, use the same prompt and generation settings, and run models one at a time.

### Chat

- Use the selected loaded model and its saved generation profile.
- Prefer the connected runtime's native stateful chat API, while retaining an OpenAI-compatible API fallback.
- Store conversations in a local SQLite database and reopen the most recently updated conversation at startup.
- Store native response IDs per conversation and model. Rebuild context from the local transcript if the runtime loses its stored thread or the selected model changes.
- Search, rename, delete, and export conversations.
- Keep model reasoning separate from the visible answer.
- Use MCP servers already registered in LM Studio when its native API exposes them; show tool activity, arguments, results, and failures separately from the assistant's response.
- Show token counts, prompt-processing time, time to first token, generation speed, and total duration when the runtime provides them.
- Copy individual messages and the composer draft, and paste clipboard text at the current cursor or selection.

## Runtime support and migration boundary

LM Studio is the initial runtime. The backend prefers its native `/api/v1/*` API because Workspace uses the native model library, load/unload operations, richer streaming events, reasoning stream, and runtime metadata. The app retains an OpenAI-compatible fallback for basic chat and prompt tests with already-loaded models.

In compatibility mode, only portable settings such as the system prompt, temperature, top-p, and maximum output tokens are sent. Native-only sampler and reasoning controls are retained in the profile but are not falsely presented as applied when the fallback cannot support them.

Workspace currently connects to a model server that is already running. It does not start or stop the LM Studio process. Start the current LM Studio server outside Workspace. Server lifecycle controls and the proposed llmster migration are Stage 2 runtime work; this 0.4.0 milestone does not install llmster, change the model runtime, or move model files.

The runtime adapter is kept separate from the product UI so a future llmster provider can reuse the Models page and persistent profiles. Runtime-specific settings will need explicit mapping and capability checks; a saved profile does not guarantee that every setting is supported by every runtime.

## Run on Windows

Requirements:
- Windows 10 or later
- Python 3.11 or newer
- Node.js 22.12 or newer
- LM Studio with its local Model Server enabled for the current runtime

1. Start the local Model Server in LM Studio.
2. Run `start.bat`. If the Python environment, backend packages, or frontend dependencies are missing, it automatically runs `setup.bat` in noninteractive mode before launching the backend and frontend.
3. Run `setup.bat` manually when repairing dependencies or when automatic setup reports a prerequisite problem.
4. Open the **Models** area, refresh the library, select a downloaded model, and configure its profile.
5. Save the model settings. Use **Load model** when the model is not already loaded.
6. Use **Chat** for normal interaction or **Model Lab** to compare repeatable tests.

The default model context is 10,240 tokens, capped in the UI when the runtime reports a lower model-specific maximum. Large models and contexts can exceed available memory. Workspace does not automatically unload or switch models to avoid unexpected memory use.

## Local data and migration

Workspace data is stored under `data/`:
- `workspace.sqlite3` stores conversations, messages, model profiles, prompt tests, test results, ratings, and notes.
- Model files stay in the model directory managed by the connected runtime.
- The data directory, SQLite database, and runtime secrets are excluded from the source package and Git.

Existing conversation databases are migrated automatically when the backend starts. Existing conversation history is retained. Model-profile storage is added as a separate table and does not overwrite conversation or Model Lab records.

The configured SQLite database directory must be a real directory. The database and SQLite sidecar paths (`-wal`, `-shm`, and `-journal`) must be regular files; symbolic links at those paths are rejected rather than followed. On POSIX, the default Workspace data directory is restricted to mode `0700`, and database files and sidecars are set to `0600`; Windows uses the inherited ACLs of the current account.

## Configuration

The backend defaults to `http://127.0.0.1:1234`. Optional environment variables:

- `MODEL_SERVER_BASE_URL` — base URL for the local model server.
- `MODEL_SERVER_API_KEY` — optional API key for servers requiring authentication.
- `WORKSPACE_DB_PATH` — optional alternate location for the SQLite database.
- `LMSTUDIO_MCP_CONFIG_PATH` — optional alternate path to LM Studio's `.lmstudio/mcp.json`. By default, Workspace reads the standard file in the current user's home folder and lists enabled MCP integrations without exposing server credentials.

The backend binds to loopback and validates request Host and browser Origin headers. Only the local Workspace UI/backend ports are accepted as an additional defense against DNS rebinding to the unauthenticated local API.

## Development and verification

- `backend/` — FastAPI service, runtime adapter, SQLite storage, and tests.
- `frontend/` — React/Vite interface.
- `tools/check_product_baseline.py` — checks the three product areas, model-profile persistence, disconnected-runtime UI protections, automatic Windows setup, and the LM Studio/llmster migration boundary.
- `frontend/src/runtimeSnapshot.test.mjs` — verifies disconnected and irregular model-server responses are normalized before rendering.
- `tools/package_source.py` — creates a clean source package, excluding runtime data, secrets, environments, and installed dependencies.
- `.github/workflows/ci.yml` — backend tests and frontend build on Windows and Ubuntu, followed by a canonical source artifact.
- `.github/workflows/release-assessment.yml` — additional cross-platform release assessment.

Run backend tests from the repository root:

```powershell
backend\\.venv\\Scripts\\python.exe -m unittest discover -s backend/tests -v
```

Build the frontend from `frontend/`:

```powershell
npm ci
npm test
npm run build
```

Embedding workflows, multimodal image/audio workflows, persistent memory integration, project workspaces, multi-model orchestration, and hardware dashboards remain separate future capabilities. They are not represented as finished features in this release.
