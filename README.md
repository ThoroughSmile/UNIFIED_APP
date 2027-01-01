# AI Workspace

AI Workspace is a local-first Windows desktop application for chatting with local models and connecting MCP tools. Its main areas are **Chat**, **MCP**, and **Settings**.

**[Download the UNIFIED_APP main-branch repository ZIP](https://github.com/ThoroughSmile/UNIFIED_APP/archive/refs/heads/main.zip)**

The repository ZIP is the intended application download. It includes a prebuilt Windows x64 portable desktop in portable/, its backend sidecar, the pinned llama.cpp CPU runtime, and the full source tree. Extract the archive and double-click RUN-WORKSPACE.bat. No separate installer or development toolchain is required to run the included desktop. Model weights are not included; import your own GGUF model after starting the app.

The default inference engine is the custom engine selected in **Settings → Advanced**. On a clean installation, Custom inference is selected automatically; import a built, supported Windows x64 custom-engine package ZIP through the file manager before loading a model. Workspace verifies and installs the package, downloads its pinned native-Q4 asset on first applicable model load, and manages its process. A missing package or incompatible model fails visibly; Workspace never redirects a custom-engine load to llama.cpp CPU. The bundled llama.cpp CPU runtime remains available only as a separately and explicitly selected comparison runtime. There are no user-entered server addresses, ports, command lines, or authentication tokens.

## Chat

The Chat model selector lists models in Workspace storage. Selecting a model loads it and unloads the previously active model; the selector also provides an Unload action. Conversation history is stored locally and restored when Workspace is reopened.

Generation preferences are saved separately for each model. They include maximum response tokens, thinking mode, temperature, top-p, top-k, min-p, and repeat penalty. Context length and reasoning-token budget are load-time settings and require reloading the model to change.

## Settings

### AI engine

The custom inference engine is the default selection. **Custom inference engine…** opens the file manager and accepts a supported Windows x64 inference package ZIP. Selecting a package installs it and makes it the active engine. The package's manifest declares its executable, supported model formats, capabilities, launch arguments, API protocol, and optional pinned assets. Custom-engine loads do not fall back to llama.cpp for unsupported models or runtime errors; the load fails instead. The bundled llama.cpp CPU runtime can be chosen manually for comparison. A NEW_1 source ZIP cannot be imported until its native Windows package has been built. Switching engines requires unloading the active model first.

The Custom option is generic. It is not restricted to NEW_1 or to engines exposing OpenAI-compatible endpoints. Workspace provides the engine-neutral workspace_runtime_v1 API; OpenAI compatibility remains available as an optional bridge.

A custom inference engine must be supplied as a built, supported Windows x64 runtime ZIP containing its Workspace runtime manifest, executable, required DLLs, and file hashes. The NEW_1 main-branch repository ZIP is currently a source archive, not an importable runtime package; it must be built into a Windows engine package before importing it. A source-only or incompatible package is rejected. The app does not substitute llama.cpp CPU when custom-engine import or model loading fails.

### Models

Models are currently added by **Import from computer**, which copies a GGUF file into Workspace model storage. Model search/catalogue and online downloads are not currently included. The active custom runtime must declare support for the selected model file format.

Only one model can be loaded at a time. Settings lets users assign friendly display names to models; the original folder path remains the stable model identity and is shown below the selected label. Models can be removed from Settings when they are not loaded.

## MCP

Select **Add server** and choose the folder containing a local MCP server project. Workspace looks for common Python and Node.js project layouts and prepares launch details automatically. The folder name is used as the server name; users do not enter command lines, transport settings, or environment variables.

Python server folders should contain a recognizable entry file such as mcp_server.py, server.py, or main.py. A local .venv is used when present, and Python project dependencies must already be installed. Node.js server folders should contain a package.json with a start script or a recognizable entry point. On the first connection, Workspace automatically installs Node.js dependencies when the project has no node_modules folder: it uses npm ci when a package-lock.json or npm-shrinkwrap.json is present, and npm install otherwise. Node.js and npm must be available on PATH. This setup step can download packages and run the project's normal npm lifecycle scripts; it is limited to five minutes, and installation errors are reported instead of silently failing.

The native folder picker is available in the installed desktop app and in the Tauri desktop development build. A browser-only Vite preview cannot access native folder selection.

After adding a server, Workspace can start it and discover its tools. Each discovered tool has an independent approval selector: Off, Ask each time, or Allow automatically.

## Local runtime architecture

Workspace manages the local inference lifecycle:

1. The UNIFIED_APP repository ZIP contains the pinned llama.cpp CPU runtime under `frontend/src-tauri/resources/llama.cpp/`; setup verifies its manifest and file hashes before building the backend sidecar.
2. Models are stored in the user's Workspace model folder.
3. When a model is loaded, Workspace starts its selected runtime bound to loopback and verifies that the expected model is serving.
4. Chat and other supported tasks go through the engine-neutral Workspace Runtime API when the selected engine provides it. OpenAI-compatible adapters are used only where needed as a bridge.
5. Workspace tracks and shuts down only the inference process it owns.

The bundled llama.cpp runtime is CPU-only and is not started while the custom provider is selected. It runs only when explicitly selected as the active provider. GPU detection and offload remain engine-specific and are not configured through the generic engine picker.

## Run the downloaded repository ZIP

1. Download Code → Download ZIP from the UNIFIED_APP main branch: https://github.com/ThoroughSmile/UNIFIED_APP/archive/refs/heads/main.zip
2. Extract the ZIP to a normal writable folder.
3. Double-click RUN-WORKSPACE.bat in the extracted repository root. The script starts the prebuilt desktop executable from portable/; all bundled sidecar and inference runtime files are kept alongside it.
4. Build NEW_1 into its supported Windows x64 runtime ZIP package, then open Settings → Advanced and select that built package. The source-only NEW_1 Code ZIP is not directly importable as a runtime.
5. Import a GGUF model in Settings → Models, select the intended engine, and start a chat.

The portable/ directory is built and committed to the repository by the Windows validation workflow. Its file inventory is recorded in portable/portable-manifest.json; setup and CI verify every file's size and SHA-256. The GitHub Actions installer is only a temporary test harness and is not the user download.

## Run from source on Windows

Requirements:

- Windows 10 or later.
- Python 3.11 or newer.
- Node.js 22.16 or newer.
- Rust 1.94 or newer with the x86_64-pc-windows-msvc host toolchain.
- Visual Studio 2022 or newer Build Tools with the Desktop development with C++ workload.

1. Run setup.bat to install or update Python, the desktop sidecar builder, and frontend dependencies.
2. Ensure Rust is installed and available on PATH.
3. Run start.bat.
4. Setup builds the local backend sidecar once. Subsequent runs open the Tauri desktop window directly.

## Developer setup from source

This section is for contributors who want to rebuild the source. It is not required to run the prebuilt portable/ desktop. The pinned llama.cpp CPU runtime is committed inside the repository, and setup.bat verifies every bundled runtime file against bundle-manifest.json, installs Python and frontend dependencies, and builds the local backend sidecar. Then run start.bat to launch a Tauri development session.

The source build requires the development toolchain listed above. The CI workflow may create a temporary installer to test the application, but that installer is not the user-facing project deliverable.

## Local data

Workspace stores its database, model files, runtime, configuration, and logs in the per-user application data directory:

- Windows: %LOCALAPPDATA%\Local AI Workspace
- macOS: ~/Library/Application Support/Local AI Workspace
- Linux: $XDG_DATA_HOME/local-ai-workspace, or ~/.local/share/local-ai-workspace when XDG_DATA_HOME is unset or not absolute.

The current milestone packages the Windows x64 desktop application. macOS/Linux desktop installers, mobile hosts, and signed update distribution are outside this milestone.

## Development and verification

- backend/ — FastAPI service, llama.cpp and custom-runtime lifecycle, Workspace Runtime protocol adapters, MCP management, SQLite persistence, and tests.
- frontend/ — React/Vite interface and Tauri 2 desktop host.
- setup.bat — Python, PyInstaller sidecar-build, and frontend dependency setup.
- start.bat — builds the Python backend sidecar, then starts the Tauri desktop development host.
- backend/verify_bundled_runtime.py — verifies the repository-bundled llama.cpp CPU runtime against its pinned manifest.
- build-windows-release.bat — retained as a developer/CI acceptance harness; it is not the distribution download.

Backend tests: python -m unittest discover -s backend/tests -v

Frontend production build: cd frontend && npm install && npm run build

The workspace_runtime_v1 contract is documented in docs/WORKSPACE_RUNTIME_API.md.

## Built-in MCP integrations

The application's first-party tools are split into two independent local MCP servers. Add the Memory MCP and Workspace MCP project folders through **MCP Servers → Add local server folder**. Their package.json metadata lets the app identify each integration and provide the shared data directory/settings contract.

- **Memory MCP** — recall and remember; profile files and active-profile selection are shared with the app's Memory screen.
- **Workspace MCP** — read, search, edit, and web_search; its settings are managed by the app's Workspace controls.

Both use ordinary MCP stdio, so they can also be connected to other MCP-compatible clients. Third-party MCPs continue to use the standard generic integration path.
