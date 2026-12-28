# AI Workspace

AI Workspace is a local-first Windows desktop application for chatting with local models and connecting MCP tools. Its main areas are **Chat**, **MCP**, and **Settings**.

**[Download the published AI Workspace 1.0.0 installer](https://github.com/ThoroughSmile/UNIFIED_APP/releases/download/v1.0.0/Local-AI-Workspace-Setup.exe)**

The default inference engine is the bundled llama.cpp CPU runtime. A custom engine is selected separately in **Settings → Advanced** by choosing its package ZIP in the file manager. Workspace verifies and installs the package, downloads any pinned assets it declares, and manages its process. There are no user-entered server addresses, ports, command lines, authentication tokens, or PowerShell setup steps.

The currently published Workspace 1.0.0 installer predates this simplified custom-engine picker. Build a current Workspace installer from main to use the new interface.

## Chat

The Chat model selector lists models in Workspace storage. Selecting a model loads it and unloads the previously active model; the selector also provides an Unload action. Conversation history is stored locally and restored when Workspace is reopened.

Generation preferences are saved separately for each model. They include maximum response tokens, thinking mode, temperature, top-p, top-k, min-p, and repeat penalty. Context length and reasoning-token budget are load-time settings and require reloading the model to change.

## Settings

### AI engine

The bundled llama.cpp CPU runtime remains the default and comparison baseline. A second option, **Custom inference engine…**, opens the file manager and accepts a supported Windows x64 inference package ZIP. Selecting a package installs it and makes it the active engine. The package's manifest declares its executable, supported model formats, capabilities, launch arguments, API protocol, and optional pinned assets. Switching engines requires unloading the active model first.

The Custom option is generic. It is not restricted to NEW_1 or to engines exposing OpenAI-compatible endpoints. Workspace provides the engine-neutral workspace_runtime_v1 API; OpenAI compatibility remains available as an optional bridge.

The [NEW_1 Windows x64 runtime package](https://github.com/ThoroughSmile/NEW_1/releases/tag/new1-workspace-runtime-v0.1.0-preview.11) is published as a prerelease. Download inference-runtime-windows-x64-0.1.0-preview.11.zip, then choose it using **Settings → Advanced → Custom inference engine…**. No PowerShell command is required.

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

1. The Windows installer ships with a pinned llama.cpp CPU runtime and selects it by default.
2. Models are stored in the user's Workspace model folder.
3. When a model is loaded, Workspace starts its selected runtime bound to loopback and verifies that the expected model is serving.
4. Chat and other supported tasks go through the engine-neutral Workspace Runtime API when the selected engine provides it. OpenAI-compatible adapters are used only where needed as a bridge.
5. Workspace tracks and shuts down only the inference process it owns.

The bundled llama.cpp runtime is CPU-only. GPU detection and offload remain engine-specific and are not configured through the generic engine picker.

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

## Build the Windows installer

Run setup.bat if the Python, Node.js, or Rust project dependencies are not set up. Then double-click build-windows-release.bat from the repository root. The default Workspace installer build includes llama.cpp CPU. Custom engine runtime packages are built and published separately by the NEW_1 repository's Windows package workflow; users download the ZIP and select it in Workspace.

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
- build-windows-release.bat — builds and tests the Windows Workspace installer.

Backend tests: python -m unittest discover -s backend/tests -v

Frontend production build: cd frontend && npm install && npm run build

The workspace_runtime_v1 contract is documented in docs/WORKSPACE_RUNTIME_API.md.

## Built-in MCP integrations

The application's first-party tools are split into two independent local MCP servers. Add the Memory MCP and Workspace MCP project folders through **MCP Servers → Add local server folder**. Their package.json metadata lets the app identify each integration and provide the shared data directory/settings contract.

- **Memory MCP** — recall and remember; profile files and active-profile selection are shared with the app's Memory screen.
- **Workspace MCP** — read, search, edit, and web_search; its settings are managed by the app's Workspace controls.

Both use ordinary MCP stdio, so they can also be connected to other MCP-compatible clients. Third-party MCPs continue to use the standard generic integration path.
