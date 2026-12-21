# AI Workspace

AI Workspace is a local-first Windows desktop application for chatting with local GGUF models and connecting MCP tools. Its main areas are **Chat**, **MCP**, and **Settings**.

**[Download the published AI Workspace 1.0.0 installer](https://github.com/ThoroughSmile/UNIFIED_APP/releases/download/v1.0.0/Local-AI-Workspace-Setup.exe)**

That published installer predates the current Manage Inference interface. To use the Custom Inference Engine integration, build the updated installer from the current `main` source using the Windows build launcher below. The installer is a normal Windows x64 setup executable. The published release is unsigned, so Windows may show a SmartScreen warning.

## Chat

The Chat model selector lists every model in Workspace storage. Selecting a model loads it and unloads the previously active model; the selector also provides an Unload action. Conversation history is stored locally and restored when Workspace is reopened.

Generation preferences are saved separately for each model. They include maximum response tokens, thinking mode, temperature, top-p, top-k, min-p, and repeat penalty. Context length and reasoning-token budget are load-time settings and require reloading the model to change.

## Settings

Settings keeps engine setup and model management in one place.

### AI engine

Workspace searches PATH and common installation locations for a compatible llama.cpp server. If none is found, **Set up engine** downloads and verifies the supported Windows x64 CPU build into Workspace's own data directory.

The engine starts automatically when a model is loaded.

### Models

Models are currently added by **Import from computer**, which copies a local GGUF file into Workspace model storage. Model search/catalogue and online downloads are not currently included.

Only one model can be loaded at a time. The Chat selector can switch between saved models and unload the active model. Settings lets users assign friendly display names to models; the original folder path remains the stable model identity and is shown below the selected label. Clearing a display name restores the original path. Models can be removed from Settings when they are not loaded.

## MCP

Select **Add server** and choose the folder containing a local MCP server project. Workspace looks for common Python and Node.js project layouts and prepares launch details automatically. The folder name is used as the server name; users do not enter command lines, transport settings, or environment variables.

Python server folders should contain a recognizable entry file such as `mcp_server.py`, `server.py`, or `main.py`. A local `.venv` is used when present, and Python project dependencies must already be installed. Node.js server folders should contain a `package.json` with a start script or a recognizable entry point. On the first connection, Workspace automatically installs Node.js dependencies when the project has no `node_modules` folder: it uses `npm ci` when a `package-lock.json` or `npm-shrinkwrap.json` is present, and `npm install` otherwise. Node.js and npm must be available on PATH. This setup step can download packages and run the project's normal npm lifecycle scripts; it is limited to five minutes, and installation errors are reported instead of silently failing.

The native folder picker is available in the installed desktop app and in the Tauri desktop development build. A browser-only Vite preview cannot access native folder selection.

After adding a server, Workspace can start it and discover its tools. Each discovered tool has an independent approval selector: Off, Ask each time, or Allow automatically. Off tools are withheld from the model catalog and denied at execution time; Ask tools request confirmation for every invocation. Changing a tool's approval disconnects the current local session so later calls use the updated policy. Removing a server removes its Workspace entry; it does not delete the selected project folder.

`UNIFIED_MCP` and `UNIFIED_MCP_MANAGER` remain separate projects.

## Local runtime architecture

Workspace manages the local inference lifecycle:

1. It detects a compatible `llama-server` executable or downloads the supported runtime if none is found.
2. It stores imported GGUF models in its own per-user model directory.
3. When a model is loaded, it launches its own local inference process bound to loopback and verifies that the process is ready for that model.
4. Chat sends requests through the Workspace backend to that process.
5. Workspace tracks and shuts down only the inference process it owns.

The current runtime build is CPU-only. Vulkan/CUDA detection and GPU offload are not included. The installer does not bundle llama.cpp or model weights; Workspace installs the runtime when needed and users import their own GGUF files.

The experimental Custom Inference Engine provider defaults to a 4,096-token context and currently allows up to 32,768. Qwen3.5 GGUF metadata advertises 262,144 tokens, but the custom CPU engine caps the first release lower because its float32 full-attention cache grows with the selected context length. This is a runtime memory policy, not the model's metadata limit.

## Run from source on Windows

Requirements:

- Windows 10 or later.
- Python 3.11 or newer.
- Node.js 22.16 or newer.
- Rust 1.94 or newer with the `x86_64-pc-windows-msvc` host toolchain (install through [rustup](https://rustup.rs)).
- Visual Studio 2022 or newer Build Tools with the **Desktop development with C++** workload.
- CMake 3.24 or newer for the native inference engine package.

1. Run `setup.bat` to install or update Python, the desktop sidecar builder, and frontend dependencies.
2. Ensure Rust 1.94+ is installed and available on PATH.
3. Run `start.bat`.
4. Setup builds the local backend sidecar once. Subsequent runs of `start.bat` open the Tauri desktop window directly. Re-run `setup.bat` after updating the source or its dependencies so the sidecar is rebuilt. The Tauri host starts the backend automatically; do not start a second backend separately.

## Build both Windows deliverables

The current `main` source contains the **Settings → Manage Inference** interface. The published 1.0.0 installer does not. To build an updated Workspace installer together with the matching Custom Inference Engine package:

1. Download and extract the current `main` source ZIPs for [UNIFIED_APP](https://github.com/ThoroughSmile/UNIFIED_APP/archive/refs/heads/main.zip) and [NEW_1](https://github.com/ThoroughSmile/NEW_1/archive/refs/heads/main.zip).
2. Keep the extracted folders side by side, normally named `UNIFIED_APP-main` and `NEW_1-main`.
3. Double-click `build-windows-release.bat` inside `UNIFIED_APP-main`.

The launcher initializes the Visual Studio x64 compiler environment, builds and tests the CPU inference engine, verifies the packaged Windows server with a separate daemon process, runs the complete Workspace backend tests, then loads the actual Qwen3.5 0.8B GGUF selected in a file picker and generates a real response at 10,240 context. The Tauri NSIS installer is produced only after all of those checks pass. It uses the existing local Python, Node.js, Rust, Visual Studio and CMake toolchains; Python and npm dependencies are restored automatically when needed.

**The build is resumable.** Once the engine package exists and its manifest, executable sizes and SHA-256 hashes verify, later runs reuse it and skip CMake compilation, CTest and PyInstaller packaging. This means a failure in the Workspace tests or installer stage does not send you back through the engine build. The Workspace tests now isolate their temporary app data and ignore unrelated llama.cpp installations on the developer's PATH. To deliberately rebuild the engine package, run `build-windows-release.bat -ForceEngineBuild`.

If any step fails, the launcher opens `build-windows-release.log` automatically. The complete log is also kept beside `build-windows-release.bat`, so there is no need to copy console output by hand.

Both deliverables are written to `UNIFIED_APP-main\release-output`:

- `Local-AI-Workspace-Setup.exe` — updated Workspace installer containing Manage Inference.
- `engine\package-windows-x64-0.1.0-preview.5\` — extracted runtime folder to select in the app's Import runtime package dialog.
- `engine\inference-runtime-windows-x64-0.1.0-preview.5.zip` — portable archive of the same runtime.
- `HOW-TO-USE.txt` — the exact import and model-loading steps.

This build is CPU-only. A successful build now proves the selected GGUF loaded and generated text through the packaged engine before installer creation. After installation, the remaining check is that the Workspace UI imports the generated package, selects the custom provider, and chats with the already-validated model.

## Local data

Workspace stores its database, model files, runtime, configuration, and logs in the per-user application data directory:

- Windows: `%LOCALAPPDATA%\Local AI Workspace`
- macOS: `~/Library/Application Support/Local AI Workspace`
- Linux: `$XDG_DATA_HOME/local-ai-workspace`, or `~/.local/share/local-ai-workspace` when XDG_DATA_HOME is unset or not absolute.

The current milestone packages the Windows x64 desktop application. macOS/Linux desktop installers, mobile hosts, and signed update distribution are outside this milestone.

## Development and verification

- `backend/` — FastAPI service, llama.cpp runtime/model management, MCP directory discovery and process management, SQLite persistence, and tests.
- `frontend/` — React/Vite interface and Tauri 2 desktop host.
- `setup.bat` — Python, PyInstaller sidecar-build, and frontend dependency setup.
- `start.bat` — builds the Python backend sidecar, then starts the Tauri desktop development host (which starts Vite and the backend).
- `build-windows-release.bat` — builds and tests both the inference runtime and the updated Windows Workspace installer locally.

Backend tests from the repository root:

    backend\.venv\Scripts\python.exe -m unittest discover -s backend/tests -v

Frontend production build from `frontend/`:

    npm install
    npm run build

Build the Windows installer from `frontend/`:

    npm run desktop:build


## Built-in MCP integrations

The application’s first-party tools are split into two independent local MCP servers. Add the Memory MCP and Workspace MCP project folders through **MCP Servers → Add local server folder**. Their `package.json` metadata lets the app identify each integration and provide the shared data directory/settings contract.

- **Memory MCP** — `recall` and `remember`; profile files and active-profile selection are shared with the app’s Memory screen.
- **Workspace MCP** — `read`, `search`, `edit`, and `web_search`; its settings are managed by the app’s Workspace controls.

Both use ordinary MCP stdio, so they can also be connected to other MCP-compatible clients. Third-party MCPs continue to use the standard generic integration path.
